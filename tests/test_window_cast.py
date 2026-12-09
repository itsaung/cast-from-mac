"""Window-cast protocol checks. No TV and no screen recording required."""

import io
import socket
import struct
import unittest

from castaudio.cast_streaming import (
    AUDIO_PAYLOAD_TYPE,
    VIDEO_PAYLOAD_TYPE,
    RtpVideoSender,
    StreamParams,
    build_rtp_packets,
    window_offer,
)
from castbar.caster import device_kind
from castaudio.window import (
    CapturedFrame,
    _clean_helper_error,
    clamp_capture,
    coalesce_frames,
    encode_size,
    read_frame,
    video_bitrate,
)


def _params(ssrc: int, bitrate: int) -> StreamParams:
    return StreamParams(ssrc, b"\x11" * 16, b"\x22" * 16, 400, bitrate)


def _pack(kind: int, flags: int, unix_ns: int, payload: bytes) -> bytes:
    return struct.pack("!BBIQ", kind, flags, len(payload), unix_ns) + payload


class OfferTests(unittest.TestCase):
    def test_window_offer_shape(self):
        video = _params(11, 8_000_000)
        audio = _params(22, 128_000)
        offer = window_offer(video, audio, 1280, 720, 30)
        self.assertEqual(offer["castMode"], "mirroring")
        streams = offer["supportedStreams"]
        self.assertEqual([stream["index"] for stream in streams], [0, 1])
        self.assertEqual(streams[0]["type"], "video_source")
        self.assertEqual(streams[0]["codecName"], "h264")
        self.assertEqual(streams[0]["rtpPayloadType"], VIDEO_PAYLOAD_TYPE)
        self.assertEqual(streams[0]["resolutions"], [{"width": 1280, "height": 720}])
        self.assertEqual(streams[0]["maxFrameRate"], "30000/1000")
        self.assertEqual(streams[0]["timeBase"], "1/90000")
        self.assertEqual(len(streams[0]["aesKey"]), 32)
        self.assertEqual(len(streams[0]["aesIvMask"]), 32)
        self.assertEqual(streams[1]["type"], "audio_source")
        self.assertEqual(streams[1]["codecName"], "opus")
        self.assertEqual(streams[1]["rtpPayloadType"], AUDIO_PAYLOAD_TYPE)
        self.assertEqual(streams[1]["ssrc"], 22)
        self.assertEqual(streams[0]["targetDelay"], 400)
        self.assertEqual(streams[1]["targetDelay"], 400)


class RtpTests(unittest.TestCase):
    def test_audio_header_stays_a_keyframe(self):
        packets, seq = build_rtp_packets(
            b"opus",
            payload_type=AUDIO_PAYLOAD_TYPE,
            ssrc=5,
            seq=9,
            rtp_ts=480,
            frame_id=3,
            keyframe=True,
            aes_key=b"\x11" * 16,
            aes_iv_mask=b"\x22" * 16,
        )
        self.assertEqual(len(packets), 1)
        self.assertEqual(seq, 10)
        self.assertEqual(packets[0][1] & 0x7F, 127)
        self.assertEqual(packets[0][1] & 0x80, 0x80)
        self.assertEqual(packets[0][12], 0xC0)
        self.assertEqual(packets[0][13], 3)
        self.assertEqual(packets[0][18], 3)

    def test_video_keyframe_and_delta_reference(self):
        key, _ = build_rtp_packets(
            b"idr",
            payload_type=VIDEO_PAYLOAD_TYPE,
            ssrc=7,
            seq=1,
            rtp_ts=90_000,
            frame_id=4,
            keyframe=True,
            aes_key=b"\x11" * 16,
            aes_iv_mask=b"\x22" * 16,
        )
        delta, _ = build_rtp_packets(
            b"p",
            payload_type=VIDEO_PAYLOAD_TYPE,
            ssrc=7,
            seq=2,
            rtp_ts=93_000,
            frame_id=5,
            keyframe=False,
            reference_frame_id=4,
            aes_key=b"\x11" * 16,
            aes_iv_mask=b"\x22" * 16,
        )
        self.assertEqual(key[0][1] & 0x7F, 96)
        self.assertEqual(key[0][12], 0xC0)
        self.assertEqual(key[0][13], 4)
        self.assertEqual(key[0][18], 4)
        self.assertEqual(delta[0][12], 0x40)
        self.assertEqual(delta[0][13], 5)
        self.assertEqual(delta[0][18], 4)

    def test_marker_only_on_last_packet(self):
        packets, seq = build_rtp_packets(
            b"\x00" * 3000,
            payload_type=VIDEO_PAYLOAD_TYPE,
            ssrc=1,
            seq=0,
            rtp_ts=0,
            frame_id=1,
            keyframe=True,
            aes_key=b"\x11" * 16,
            aes_iv_mask=b"\x22" * 16,
        )
        self.assertGreater(len(packets), 1)
        self.assertEqual(seq, len(packets))
        for packet in packets[:-1]:
            self.assertEqual(packet[1] & 0x80, 0)
            self.assertEqual(packet[12], 0xC0)
        self.assertEqual(packets[-1][1] & 0x80, 0x80)
        self.assertEqual(struct.unpack_from("!H", packets[0], 14)[0], 0)
        self.assertEqual(struct.unpack_from("!H", packets[0], 16)[0], len(packets) - 1)

    def test_sender_marks_keyframes(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(1)
        sender = RtpVideoSender(_params(99, 8_000_000), "127.0.0.1", sock.getsockname()[1])
        try:
            sender.send_frame(b"k" * 40, 1_000.0, keyframe=True)
            sender.send_frame(b"d" * 40, 1_000.033, keyframe=False)
            packets = []
            while len(packets) < 2:
                packet = sock.recv(2048)
                if len(packet) >= 19 and (packet[1] & 0x7F) == VIDEO_PAYLOAD_TYPE:
                    packets.append(packet)
        finally:
            sender.close()
            sock.close()
        self.assertEqual(packets[0][12], 0xC0)
        self.assertEqual(packets[0][18], packets[0][13])
        self.assertEqual(packets[1][12], 0x40)
        self.assertEqual(packets[1][18], (packets[1][13] - 1) & 0xFF)


class CaptureTests(unittest.TestCase):
    def test_encode_size_caps_and_does_not_upscale(self):
        # 1080 is not a multiple of 16, so the height rounds down rather than up.
        self.assertEqual(encode_size(1920, 1080), (1920, 1072))
        self.assertEqual(encode_size(800, 600), (800, 592))
        self.assertEqual(encode_size(3840, 2160), (1920, 1072))
        small, _ = encode_size(100, 80)
        self.assertLessEqual(small, 100)
        self.assertEqual(small % 16, 0)

    def test_bitrate_steps_at_720p(self):
        self.assertEqual(video_bitrate(1280, 720), 4_000_000)
        self.assertEqual(video_bitrate(1920, 1080), 8_000_000)

    def test_clamp_respects_receiver_limits(self):
        answer = {
            "sendIndexes": [0, 1],
            "constraints": {
                "video": {
                    "maxDimensions": {"width": 1280, "height": 720, "frameRate": "15000/1000"},
                    "maxBitRate": 2_000_000,
                }
            },
        }
        width, height, fps, bitrate, send_audio = clamp_capture(1920, 1080, 30, 8_000_000, answer)
        self.assertEqual((width, height), (1280, 720))
        self.assertEqual(fps, 15)
        self.assertEqual(bitrate, 2_000_000)
        self.assertTrue(send_audio)

    def test_clamp_rejects_a_receiver_that_skips_video(self):
        with self.assertRaisesRegex(RuntimeError, "video"):
            clamp_capture(1280, 720, 30, 4_000_000, {"sendIndexes": [1]})

    def test_frame_parser_and_coalesce(self):
        raw = _pack(1, 1, 5_000_000_000, b"\x00\x00\x00\x01") + _pack(2, 0, 5_100_000_000, b"pcm")
        stream = io.BytesIO(raw)
        video = read_frame(stream)
        audio = read_frame(stream)
        assert video is not None and audio is not None
        self.assertEqual(video.kind, "video")
        self.assertTrue(video.keyframe)
        self.assertEqual(video.payload, b"\x00\x00\x00\x01")
        self.assertEqual(video.wall_time, 5.0)
        self.assertEqual(audio.kind, "audio")
        self.assertFalse(audio.keyframe)
        self.assertIsNone(read_frame(stream))

        late = CapturedFrame("video", True, 1.0, b"old")
        delta = CapturedFrame("video", False, 1.1, b"p")
        sound = CapturedFrame("audio", False, 1.1, b"a")
        fresh = CapturedFrame("video", True, 2.0, b"new")
        kept = coalesce_frames([late, delta, sound, fresh])
        self.assertEqual([frame.payload for frame in kept], [b"a", b"new"])
        backlog = coalesce_frames(
            [
                CapturedFrame("video", False, 1.0, b"p1"),
                CapturedFrame("audio", False, 1.0, b"a"),
                CapturedFrame("video", False, 1.1, b"p2"),
            ]
        )
        self.assertEqual([frame.payload for frame in backlog], [b"a"])

    def test_permission_error_is_actionable(self):
        message = _clean_helper_error(
            "wincast: Screen Recording permission is required. (The user declined TCCs)\n",
            1,
        )
        self.assertIn("Screen & System Audio Recording", message)

    def test_truncated_frame_raises(self):
        stream = io.BytesIO(struct.pack("!BBIQ", 1, 1, 10, 0) + b"short")
        with self.assertRaises(EOFError):
            read_frame(stream)


class DeviceKindTests(unittest.TestCase):
    def test_unknown_video_port_is_a_tv(self):
        self.assertEqual(device_kind(None, 8009), "cast")

    def test_known_types_stay(self):
        self.assertEqual(device_kind("audio", 8009), "audio")
        self.assertEqual(device_kind("group", 4321), "group")

    def test_unknown_other_port_stays_blank(self):
        self.assertEqual(device_kind(None, 4000), "")


if __name__ == "__main__":
    unittest.main()

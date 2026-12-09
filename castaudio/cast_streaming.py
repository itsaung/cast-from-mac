"""Cast Streaming (the protocol behind Chrome's "Cast tab") audio sender.

Signalling: OFFER/ANSWER JSON on the webrtc namespace of a mirroring
receiver app. Media: Cast-flavoured RTP over UDP, with the frame payload
encrypted with AES-128-CTR, plus RTCP sender reports so the receiver can
schedule playout. Wire format follows Open Screen's libcast
(cast/streaming/rtp_defines.h, rtp_packetizer.cc, frame_crypto.cc).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import logging
import os
import random
import socket
import struct
import threading
import time
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from pychromecast.controllers import BaseController
from pychromecast.generated.cast_channel_pb2 import (  # pylint: disable=no-name-in-module
    CastMessage,
)

_LOGGER = logging.getLogger(__name__)

WEBRTC_NAMESPACE = "urn:x-cast:com.google.cast.webrtc"
APP_AUDIO_MIRRORING = "85CDB22F"
APP_SCREEN_MIRRORING = "0F5096E8"

SAMPLE_RATE = 48000
CHANNELS = 2
FRAME_SAMPLES = 480  # 10 ms, what Chrome uses for Cast audio
# Chrome offers audio as 127 and video as 96 ("kAudioHackForAndroidTV" /
# "kVideoHackForAndroidTV"); Android TV receivers decode those payload types.
AUDIO_PAYLOAD_TYPE = 127
VIDEO_PAYLOAD_TYPE = 96
VIDEO_CLOCK = 90000
MAX_PAYLOAD = 1400

_NTP_EPOCH_OFFSET = 2208988800
_RTCP_SR = 200
_RTCP_RR = 201
_RTCP_PSFB = 206
_RTCP_XR = 207


class WebRtcController(BaseController):
    """Launches a mirroring app and does the OFFER/ANSWER exchange."""

    def __init__(self, app_id: str) -> None:
        super().__init__(WEBRTC_NAMESPACE, app_id, app_must_match=True)
        self._answer: dict[str, Any] | None = None
        self._got_answer = threading.Event()
        self._seq = random.randint(1, 1 << 30)

    def receive_message(self, _message: CastMessage, data: dict) -> bool:
        if data.get("type") == "ANSWER":
            self._answer = data
            self._got_answer.set()
        else:
            _LOGGER.info("webrtc message: %s", json.dumps(data)[:500])
        return True

    def negotiate(self, offer: dict[str, Any], timeout: float = 15) -> dict[str, Any]:
        self._got_answer.clear()
        self._seq += 1
        msg = {"type": "OFFER", "seqNum": self._seq, "offer": offer}
        _LOGGER.debug("OFFER %s", json.dumps(msg))
        failed: list[Any] = []

        def on_sent(ok: bool, response: dict | None) -> None:
            if not ok:
                failed.append(response)
                self._got_answer.set()

        self.send_message(msg, no_add_request_id=True, callback_function=on_sent)
        if not self._got_answer.wait(timeout):
            raise TimeoutError("no ANSWER from receiver")
        if failed:
            raise RuntimeError(f"could not launch {self.supporting_app_id}: {failed}")
        assert self._answer is not None
        _LOGGER.debug("ANSWER %s", json.dumps(self._answer))
        if self._answer.get("result") != "ok":
            raise RuntimeError(f"receiver rejected OFFER: {self._answer}")
        return self._answer["answer"]


def encrypt_payload(frame_id: int, payload: bytes, key: bytes, iv_mask: bytes) -> bytes:
    """AES-128-CTR over one frame. The nonce is the IV mask XOR the frame id."""
    nonce = bytearray(8) + struct.pack("!I", frame_id & 0xFFFFFFFF) + bytearray(4)
    nonce = bytes(a ^ b for a, b in zip(nonce, iv_mask))
    enc = Cipher(algorithms.AES(key), modes.CTR(nonce)).encryptor()
    return enc.update(payload) + enc.finalize()


def build_rtp_packets(
    payload: bytes,
    *,
    payload_type: int,
    ssrc: int,
    seq: int,
    rtp_ts: int,
    frame_id: int,
    keyframe: bool,
    aes_key: bytes,
    aes_iv_mask: bytes,
    reference_frame_id: int | None = None,
) -> tuple[list[bytes], int]:
    """Packetize one encrypted frame. Returns (packets, next sequence number).

    The Cast header matches Open Screen's packetizer: key-frame bit, reference
    frame id present, 8-bit frame id, packet id, max packet id, reference id.
    The marker bit is set on the last packet of the frame.
    """
    reference = frame_id if reference_frame_id is None else reference_frame_id
    data = encrypt_payload(frame_id, payload, aes_key, aes_iv_mask)
    chunks = [data[i : i + MAX_PAYLOAD] for i in range(0, len(data), MAX_PAYLOAD)] or [b""]
    max_pid = len(chunks) - 1
    packets: list[bytes] = []
    for pid, chunk in enumerate(chunks):
        marker = 0x80 if pid == max_pid else 0
        header = struct.pack(
            "!BBHII",
            0x80,
            marker | payload_type,
            seq & 0xFFFF,
            rtp_ts & 0xFFFFFFFF,
            ssrc & 0xFFFFFFFF,
        )
        seq = (seq + 1) & 0xFFFF
        flags = 0xC0 if keyframe else 0x40
        cast_header = struct.pack(
            "!BBHHB", flags, frame_id & 0xFF, pid, max_pid, reference & 0xFF
        )
        packets.append(header + cast_header + chunk)
    return packets, seq


def window_offer(
    video: StreamParams,
    audio: StreamParams,
    width: int,
    height: int,
    fps: int,
) -> dict[str, Any]:
    """OFFER a window: H.264 at payload type 96 plus Opus at payload type 127."""
    return {
        "castMode": "mirroring",
        "receiverGetStatus": False,
        "supportedStreams": [
            {
                "index": 0,
                "type": "video_source",
                "codecName": "h264",
                "rtpProfile": "cast",
                "rtpPayloadType": VIDEO_PAYLOAD_TYPE,
                "ssrc": video.ssrc,
                "targetDelay": video.target_delay_ms,
                "aesKey": video.aes_key.hex(),
                "aesIvMask": video.aes_iv_mask.hex(),
                "timeBase": f"1/{VIDEO_CLOCK}",
                "maxFrameRate": f"{fps * 1000}/1000",
                "maxBitRate": video.bitrate,
                "profile": "baseline",
                "level": "4.0",
                "codecParameter": "avc1.42E028",
                "resolutions": [{"width": width, "height": height}],
                "receiverRtcpEventLog": False,
            },
            {
                "index": 1,
                "type": "audio_source",
                "codecName": "opus",
                "rtpProfile": "cast",
                "rtpPayloadType": AUDIO_PAYLOAD_TYPE,
                "ssrc": audio.ssrc,
                "targetDelay": audio.target_delay_ms,
                "aesKey": audio.aes_key.hex(),
                "aesIvMask": audio.aes_iv_mask.hex(),
                "timeBase": f"1/{SAMPLE_RATE}",
                "channels": CHANNELS,
                "bitRate": audio.bitrate,
                "sampleRate": SAMPLE_RATE,
                "receiverRtcpEventLog": False,
            },
        ],
    }


@dataclass
class StreamParams:
    ssrc: int
    aes_key: bytes
    aes_iv_mask: bytes
    target_delay_ms: int
    bitrate: int

    @classmethod
    def generate(cls, target_delay_ms: int, bitrate: int) -> StreamParams:
        return cls(
            ssrc=random.randint(1, 1 << 31),
            aes_key=os.urandom(16),
            aes_iv_mask=os.urandom(16),
            target_delay_ms=target_delay_ms,
            bitrate=bitrate,
        )

    def offer(self) -> dict[str, Any]:
        return {
            "castMode": "mirroring",
            "receiverGetStatus": False,
            "supportedStreams": [
                {
                    "index": 0,
                    "type": "audio_source",
                    "codecName": "opus",
                    "rtpProfile": "cast",
                    "rtpPayloadType": AUDIO_PAYLOAD_TYPE,
                    "ssrc": self.ssrc,
                    "targetDelay": self.target_delay_ms,
                    "aesKey": self.aes_key.hex(),
                    "aesIvMask": self.aes_iv_mask.hex(),
                    "timeBase": f"1/{SAMPLE_RATE}",
                    "channels": CHANNELS,
                    "bitRate": self.bitrate,
                    "sampleRate": SAMPLE_RATE,
                    "receiverRtcpEventLog": False,
                }
            ],
        }


class RtpAudioSender:
    """Packetizes, encrypts and sends encoded audio frames; answers NACKs."""

    def __init__(
        self,
        params: StreamParams,
        host: str,
        port: int,
        *,
        payload_type: int = AUDIO_PAYLOAD_TYPE,
        clock_rate: int = SAMPLE_RATE,
    ) -> None:
        self._p = params
        self._payload_type = payload_type
        self._clock_rate = clock_rate
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # DSCP EF: lands in the Wi-Fi WMM voice queue on most access points.
        self._sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
        self._sock.connect((host, port))
        self._seq = random.randint(0, 0xFFFF)
        self._frame_id = 0
        self._rtp_ts = random.randint(0, 0xFFFFFFFF)
        self._packets = 0
        self._octets = 0
        self._history: deque[tuple[int, list[bytes]]] = deque(maxlen=256)
        self._clock_offset: float | None = None  # wall seconds - rtp seconds
        self._last_sr = 0.0
        self._lock = threading.Lock()
        self._running = True
        self.stats = {"nacks": 0, "retransmits": 0, "rtcp": 0}
        self._last_rtcp = time.monotonic()
        self._rx = threading.Thread(target=self._rtcp_loop, daemon=True)
        self._rx.start()

    def silent_for(self) -> float:
        """Seconds since the receiver last sent RTCP."""
        return time.monotonic() - self._last_rtcp

    def close(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except OSError:
            pass

    # --- media -------------------------------------------------------------

    def send_frame(self, payload: bytes, capture_wall_time: float) -> None:
        """Send one encoded 10 ms frame captured at capture_wall_time."""
        with self._lock:
            frame_id = self._frame_id
            rtp_ts = self._rtp_ts
            self._frame_id += 1
            self._rtp_ts = (self._rtp_ts + FRAME_SAMPLES) & 0xFFFFFFFF
            # Every audio frame is a key and references itself.
            packets, self._seq = build_rtp_packets(
                payload,
                payload_type=self._payload_type,
                ssrc=self._p.ssrc,
                seq=self._seq,
                rtp_ts=rtp_ts,
                frame_id=frame_id,
                keyframe=True,
                aes_key=self._p.aes_key,
                aes_iv_mask=self._p.aes_iv_mask,
            )
            self._history.append((frame_id, packets))

            for pkt in packets:
                self._send(pkt)
            self._packets += len(packets)
            self._octets += len(payload)

            self._update_clock(rtp_ts, capture_wall_time)
            if capture_wall_time - self._last_sr >= 0.1:
                self._last_sr = capture_wall_time
                self._send(self._sender_report(rtp_ts))

    def _update_clock(self, rtp_ts: int, wall: float) -> None:
        # Smooth wall-vs-media clock so capture jitter doesn't become playout
        # jitter, while still following drift between the two clocks.
        measured = wall - rtp_ts / self._clock_rate
        if self._clock_offset is None or abs(measured - self._clock_offset) > 0.5:
            self._clock_offset = measured
        else:
            self._clock_offset += 0.01 * (measured - self._clock_offset)

    def _sender_report(self, rtp_ts: int) -> bytes:
        assert self._clock_offset is not None
        ref = rtp_ts / self._clock_rate + self._clock_offset + _NTP_EPOCH_OFFSET
        sec = int(ref)
        frac = int((ref - sec) * (1 << 32)) & 0xFFFFFFFF
        return struct.pack(
            "!BBHIIIIII",
            0x80,
            _RTCP_SR,
            6,
            self._p.ssrc,
            sec & 0xFFFFFFFF,
            frac,
            rtp_ts,
            self._packets & 0xFFFFFFFF,
            self._octets & 0xFFFFFFFF,
        )

    def _send(self, pkt: bytes) -> None:
        try:
            self._sock.send(pkt)
        except OSError as err:
            _LOGGER.debug("send failed: %s", err)

    # --- RTCP from the receiver ----------------------------------------------

    def _rtcp_loop(self) -> None:
        while self._running:
            try:
                data = self._sock.recv(2048)
            except OSError:
                if self._running:
                    time.sleep(0.01)
                continue
            self.stats["rtcp"] += 1
            self._last_rtcp = time.monotonic()
            self._parse_rtcp(data)

    def _parse_rtcp(self, data: bytes) -> None:
        off = 0
        while off + 4 <= len(data):
            first, pt, length = struct.unpack_from("!BBH", data, off)
            end = off + 4 * (length + 1)
            if end > len(data) or (first >> 6) != 2:
                return
            if pt == _RTCP_PSFB and (first & 0x1F) == 15:
                self._parse_cast_feedback(data[off + 12 : end])
            elif pt == _RTCP_RR and (first & 0x1F) and end - off >= 32:
                lost_frac = data[off + 12] / 256
                jitter = struct.unpack_from("!I", data, off + 20)[0]
                _LOGGER.debug(
                    "RR loss=%.1f%% jitter=%.1fms",
                    lost_frac * 100,
                    jitter / (self._clock_rate / 1000),
                )
            off = end

    def _parse_cast_feedback(self, fci: bytes) -> None:
        if len(fci) < 8 or fci[:4] != b"CAST":
            return
        ack_frame = fci[4]
        loss_count = fci[5]
        playout_ms = struct.unpack_from("!H", fci, 6)[0]
        _LOGGER.debug(
            "feedback ack=%d losses=%d delay=%dms", ack_frame, loss_count, playout_ms
        )
        for i in range(loss_count):
            o = 8 + 4 * i
            if o + 4 > len(fci):
                break
            frame8, pid, mask = struct.unpack_from("!BHB", fci, o)
            self._retransmit(frame8, pid, mask)

    def _retransmit(self, frame8: int, pid: int, mask: int) -> None:
        self.stats["nacks"] += 1
        with self._lock:
            for frame_id, packets in reversed(self._history):
                if frame_id & 0xFF != frame8:
                    continue
                if pid == 0xFFFF:
                    wanted = range(len(packets))
                else:
                    wanted = [pid] + [pid + 1 + b for b in range(8) if mask >> b & 1]
                for p in wanted:
                    if p < len(packets):
                        self._send(packets[p])
                        self.stats["retransmits"] += 1
                return


class RtpVideoSender(RtpAudioSender):
    """Sends H.264 access units on a 90 kHz clock. P-frames reference the previous one."""

    def __init__(self, params: StreamParams, host: str, port: int) -> None:
        super().__init__(
            params, host, port, payload_type=VIDEO_PAYLOAD_TYPE, clock_rate=VIDEO_CLOCK
        )
        self._last_wall: float | None = None

    def send_frame(self, payload: bytes, capture_wall_time: float, *, keyframe: bool) -> None:
        with self._lock:
            if self._last_wall is None:
                step = VIDEO_CLOCK // 30
            else:
                step = int(round((capture_wall_time - self._last_wall) * VIDEO_CLOCK))
                if step <= 0:
                    step = 1
            self._last_wall = capture_wall_time
            frame_id = self._frame_id
            rtp_ts = self._rtp_ts
            reference = frame_id if keyframe else frame_id - 1
            self._frame_id += 1
            self._rtp_ts = (self._rtp_ts + step) & 0xFFFFFFFF
            packets, self._seq = build_rtp_packets(
                payload,
                payload_type=self._payload_type,
                ssrc=self._p.ssrc,
                seq=self._seq,
                rtp_ts=rtp_ts,
                frame_id=frame_id,
                keyframe=keyframe,
                reference_frame_id=reference,
                aes_key=self._p.aes_key,
                aes_iv_mask=self._p.aes_iv_mask,
            )
            self._history.append((frame_id, packets))
            for pkt in packets:
                self._send(pkt)
            self._packets += len(packets)
            self._octets += len(payload)
            self._update_clock(rtp_ts, capture_wall_time)
            if capture_wall_time - self._last_sr >= 0.1:
                self._last_sr = capture_wall_time
                self._send(self._sender_report(rtp_ts))

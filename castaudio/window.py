"""Capture one Mac window and stream it to a Cast screen-mirroring session."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import select
import struct
import subprocess
import threading
import time
from typing import Any, BinaryIO

import pychromecast

from .cast_streaming import (
    APP_SCREEN_MIRRORING,
    CHANNELS,
    FRAME_SAMPLES,
    SAMPLE_RATE,
    RtpAudioSender,
    RtpVideoSender,
    StreamParams,
    WebRtcController,
    window_offer,
)
from .streamer import FRAME_BYTES

_LOGGER = logging.getLogger(__name__)

_HEADER = struct.Struct("!BBIQ")
TYPE_VIDEO = 1
TYPE_AUDIO = 2
FLAG_KEYFRAME = 1
TARGET_DELAY_MS = 400
AUDIO_BITRATE = 128_000
MAX_FPS = 30


def wincast_binary() -> Path:
    """The wincast helper: in CastMyMac.app's Resources, else next to the source."""
    bundled = os.environ.get("RESOURCEPATH")
    if bundled and (Path(bundled) / "wincast").exists():
        return Path(bundled) / "wincast"
    return Path(__file__).parent / "tap" / "wincast"


def encode_size(
    width: int, height: int, max_w: int = 1920, max_h: int = 1080
) -> tuple[int, int]:
    """Fit inside the cap, keep the aspect ratio, round down to a multiple of 16.

    Dimensions below 16 stay even and are never rounded up past the source.
    """
    if width < 1 or height < 1 or max_w < 2 or max_h < 2:
        raise ValueError("window has no size")
    scale = min(max_w / width, max_h / height, 1.0)
    return _snap(int(width * scale)), _snap(int(height * scale))


def _snap(raw: int) -> int:
    if raw >= 16:
        return raw // 16 * 16
    return max(2, raw // 2 * 2)


def video_bitrate(width: int, height: int) -> int:
    """8 Mbps above 720p, 4 Mbps at 720p and below."""
    if width * height > 1280 * 720:
        return 8_000_000
    return 4_000_000


def _parse_rate(value: object) -> float | None:
    if value is None:
        return None
    text = str(value)
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            den_f = float(den)
            return None if den_f == 0 else float(num) / den_f
        return float(text)
    except ValueError:
        return None


def clamp_capture(
    width: int, height: int, fps: int, bitrate: int, answer: dict[str, Any]
) -> tuple[int, int, int, int, bool]:
    """Apply the receiver's video constraints.

    Returns width, height, fps, bitrate, and whether the answer selected the
    audio stream. Raises if the receiver did not select the video stream.
    """
    indexes = answer.get("sendIndexes")
    if indexes is None:
        indexes = [0, 1]
    if 0 not in indexes:
        raise RuntimeError("This TV did not accept the video stream")
    video = ((answer.get("constraints") or {}).get("video") or {})
    dims = video.get("maxDimensions") or {}
    max_w = int(dims["width"]) if dims.get("width") else width
    max_h = int(dims["height"]) if dims.get("height") else height
    rate = _parse_rate(dims.get("frameRate"))
    max_fps = int(rate) if rate else fps
    max_br = int(video["maxBitRate"]) if video.get("maxBitRate") else bitrate
    capped_w, capped_h = encode_size(width, height, max_w=max(2, max_w), max_h=max(2, max_h))
    out_fps = max(1, min(fps, max_fps if max_fps > 0 else fps))
    pixels = video.get("maxPixelsPerSecond")
    if pixels:
        limit = float(pixels)
        while capped_w * capped_h * out_fps > limit and out_fps > 1:
            out_fps -= 1
        for _ in range(8):
            if capped_w * capped_h * out_fps <= limit or (capped_w <= 16 and capped_h <= 16):
                break
            capped_w, capped_h = encode_size(
                capped_w, capped_h, max_w=max(16, capped_w * 3 // 4), max_h=max(16, capped_h * 3 // 4)
            )
    out_br = max(300_000, min(bitrate, max_br if max_br > 0 else bitrate))
    return capped_w, capped_h, out_fps, out_br, 1 in indexes


@dataclass(frozen=True)
class CapturedFrame:
    kind: str
    keyframe: bool
    wall_time: float
    payload: bytes


def read_frame(stream: BinaryIO) -> CapturedFrame | None:
    """Read one framed message. None means the helper closed the stream cleanly."""
    header = _read_exact(stream, _HEADER.size)
    if header is None:
        return None
    kind, flags, length, unix_ns = _HEADER.unpack(header)
    if length > 8_000_000:
        raise ValueError("capture frame is too large")
    payload = _read_exact(stream, length)
    if payload is None:
        raise EOFError("truncated capture frame")
    if kind == TYPE_VIDEO:
        name = "video"
    elif kind == TYPE_AUDIO:
        name = "audio"
    else:
        raise ValueError(f"unknown capture frame type {kind}")
    return CapturedFrame(name, bool(flags & FLAG_KEYFRAME), unix_ns / 1_000_000_000, payload)


def _read_exact(stream: BinaryIO, count: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < count:
        chunk = stream.read(count - len(buf))
        if not chunk:
            if not buf:
                return None
            raise EOFError("truncated capture frame")
        buf += chunk
    return bytes(buf)


def coalesce_frames(frames: list[CapturedFrame]) -> list[CapturedFrame]:
    """Drop queued video so a hitch does not become a growing delay.

    A single frame is always kept. A backlog is replaced by its latest
    keyframe when it has one, and dropped when it does not. Audio stays.
    """
    video_indexes = [index for index, frame in enumerate(frames) if frame.kind == "video"]
    if len(video_indexes) <= 1:
        return list(frames)
    last_key = None
    for index in video_indexes:
        if frames[index].keyframe:
            last_key = index
    if last_key is None:
        # A backlog of P-frames would stretch the delay. Drop them; the next
        # keyframe, at most two seconds away, restores the picture.
        return [frame for frame in frames if frame.kind != "video"]
    return [frame for index, frame in enumerate(frames) if frame.kind == "audio" or index >= last_key]


def read_batch(stream: BinaryIO, timeout: float) -> list[CapturedFrame]:
    """Read whatever frames are already buffered, keeping only the newest GOP."""
    if not select.select([stream], [], [], timeout)[0]:
        return []
    first = read_frame(stream)
    if first is None:
        return []
    frames = [first]
    while select.select([stream], [], [], 0)[0] and len(frames) < 64:
        nxt = read_frame(stream)
        if nxt is None:
            break
        frames.append(nxt)
    return coalesce_frames(frames)


class AudioSlicer:
    """Cut a float32 stereo stream into the 10 ms frames Opus expects."""

    def __init__(self) -> None:
        self._buf = b""
        self._origin = 0.0

    def feed(self, pcm: bytes, start: float) -> list[tuple[bytes, float]]:
        if not self._buf:
            self._origin = start
        self._buf += pcm
        frames: list[tuple[bytes, float]] = []
        while len(self._buf) >= FRAME_BYTES:
            chunk = self._buf[:FRAME_BYTES]
            self._buf = self._buf[FRAME_BYTES:]
            frames.append((chunk, self._origin))
            self._origin += FRAME_SAMPLES / SAMPLE_RATE
        return frames


def list_windows() -> list[dict[str, Any]]:
    """On-screen windows from the helper: id, app, title, width, height."""
    binary = wincast_binary()
    if not binary.exists():
        raise FileNotFoundError(f"build the window helper first: {binary.parent}/build.sh")
    try:
        proc = subprocess.run([str(binary), "--list"], capture_output=True, timeout=8, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("window list timed out") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace")
        raise RuntimeError(_clean_helper_error(err, proc.returncode))
    text = proc.stdout.decode(errors="replace").strip()
    if not text:
        return []
    windows = json.loads(text)
    if not isinstance(windows, list):
        raise RuntimeError("window list was not a list")
    return windows


def _clean_helper_error(text: str, code: int | None) -> str:
    if "Screen Recording" in text:
        return (
            "Allow CastMyMac in System Settings > Privacy & Security > "
            "Screen & System Audio Recording, then try again."
        )
    for line in reversed(text.splitlines()):
        if "wincast:" in line:
            return line.split("wincast:", 1)[1].strip()
    stripped = text.strip()
    if stripped:
        return stripped
    if code:
        return f"window capture stopped ({code})"
    return "That window is no longer open"


def _drain_stderr(proc: subprocess.Popen[bytes], lines: list[str]) -> None:
    assert proc.stderr is not None
    for raw in proc.stderr:
        text = raw.decode(errors="replace").rstrip()
        lines.append(text)
        if text:
            _LOGGER.info("%s", text)


class WindowSession:
    """Streams one window to an already-connected Chromecast until stop().

    The caller owns the connection. on_state(state, detail) is called from the
    session thread with state one of "streaming", "error" or "stopped".
    """

    def __init__(
        self,
        cast: pychromecast.Chromecast,
        *,
        window_id: int,
        width: int,
        height: int,
        on_state: Callable[[str, str], None] | None = None,
    ) -> None:
        self._cast = cast
        self._window_id = window_id
        self._width = width
        self._height = height
        self._on_state = on_state or (lambda *_: None)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="window-cast", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 10) -> None:
        self._stop.set()
        if self._thread is not threading.current_thread():
            self._thread.join(timeout)

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def _run(self) -> None:
        # Imported here so a missing libopus is reported, not fatal at launch.
        from .opus import OpusEncoder  # pylint: disable=import-outside-toplevel

        ctrl = WebRtcController(APP_SCREEN_MIRRORING)
        video_sender: RtpVideoSender | None = None
        audio_sender: RtpAudioSender | None = None
        encoder: OpusEncoder | None = None
        proc: subprocess.Popen[bytes] | None = None
        state, detail = "stopped", ""
        try:
            width, height = encode_size(self._width, self._height)
            bitrate = video_bitrate(width, height)
            video = StreamParams.generate(TARGET_DELAY_MS, bitrate)
            audio = StreamParams.generate(TARGET_DELAY_MS, AUDIO_BITRATE)
            offer = window_offer(video, audio, width, height, MAX_FPS)
            self._cast.register_handler(ctrl)
            answer = ctrl.negotiate(offer)
            _LOGGER.info("ANSWER: %s", answer)
            udp_port = int(answer["udpPort"])
            width, height, fps, bitrate, send_audio = clamp_capture(
                width, height, MAX_FPS, bitrate, answer
            )
            if not send_audio:
                _LOGGER.info("receiver did not select audio")

            binary = wincast_binary()
            if not binary.exists():
                raise FileNotFoundError(f"build the window helper first: {binary.parent}/build.sh")
            proc = subprocess.Popen(
                [
                    str(binary),
                    "--window",
                    str(self._window_id),
                    "--width",
                    str(width),
                    "--height",
                    str(height),
                    "--fps",
                    str(fps),
                    "--bitrate",
                    str(bitrate),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            stderr_lines: list[str] = []
            stderr_thread = threading.Thread(
                target=_drain_stderr, args=(proc, stderr_lines), daemon=True
            )
            stderr_thread.start()
            assert proc.stdout is not None

            host = self._cast.cast_info.host
            video_sender = RtpVideoSender(video, host, udp_port)
            if send_audio:
                audio_sender = RtpAudioSender(audio, host, udp_port)
                encoder = OpusEncoder(SAMPLE_RATE, CHANNELS, AUDIO_BITRATE)
            self._on_state("streaming", self._cast.name)

            slicer = AudioSlicer()
            saw_audio = False
            audio_note = False
            started = time.monotonic()
            next_reconnect = 0.0
            last_log = started
            frames = 0
            while not self._stop.is_set():
                if proc.poll() is not None:
                    stderr_thread.join(timeout=1)
                    raise RuntimeError(_clean_helper_error("\n".join(stderr_lines), proc.returncode))
                if video_sender.silent_for() > 3 and time.monotonic() > next_reconnect and frames:
                    if video_sender.stats["rtcp"] == 0:
                        raise RuntimeError(
                            "receiver never answered over UDP; is another sender "
                            "streaming to it, or is UDP blocked?"
                        )
                    _LOGGER.warning("receiver stopped responding; reconnecting")
                    video_sender.close()
                    if audio_sender:
                        audio_sender.close()
                    answer = ctrl.negotiate(offer)
                    udp_port = int(answer["udpPort"])
                    video_sender = RtpVideoSender(video, host, udp_port)
                    if send_audio:
                        audio_sender = RtpAudioSender(audio, host, udp_port)
                    next_reconnect = time.monotonic() + 10
                for frame in read_batch(proc.stdout, 0.2):
                    if self._stop.is_set():
                        break
                    if frame.kind == "video":
                        video_sender.send_frame(frame.payload, frame.wall_time, keyframe=frame.keyframe)
                        frames += 1
                    elif audio_sender is not None and encoder is not None:
                        saw_audio = True
                        for pcm, wall in slicer.feed(frame.payload, frame.wall_time):
                            audio_sender.send_frame(encoder.encode(pcm), wall)
                if (
                    frames
                    and not saw_audio
                    and not audio_note
                    and time.monotonic() - started > 2
                ):
                    audio_note = True
                    note = "no app audio" if send_audio else "no audio"
                    self._on_state("streaming", f"{self._cast.name} ({note})")
                if time.monotonic() - last_log > 5 and frames:
                    last_log = time.monotonic()
                    _LOGGER.info("video frames=%d %s", frames, video_sender.stats)
        except Exception as exc:  # pylint: disable=broad-except
            if not self._stop.is_set():
                _LOGGER.exception("window cast failed")
                state, detail = "error", str(exc) or type(exc).__name__
        finally:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
            if video_sender:
                video_sender.close()
            if audio_sender:
                audio_sender.close()
            if encoder:
                encoder.close()
            try:
                self._cast.socket_client.unregister_handler(ctrl)
                self._cast.quit_app(timeout=5)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug("quit_app failed", exc_info=True)
            self._on_state(state, detail)

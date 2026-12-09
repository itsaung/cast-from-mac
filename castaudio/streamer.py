"""Reusable system-audio mirroring session, shared by the CLI and castbar."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import logging
import math
import os
from pathlib import Path
import select
import struct
import subprocess
import threading
import time

import pychromecast

from .cast_streaming import (
    APP_AUDIO_MIRRORING,
    APP_SCREEN_MIRRORING,
    CHANNELS,
    FRAME_SAMPLES,
    SAMPLE_RATE,
    RtpAudioSender,
    StreamParams,
    WebRtcController,
)

_LOGGER = logging.getLogger(__name__)
FRAME_BYTES = FRAME_SAMPLES * CHANNELS * 4


def tap_binary() -> Path:
    """The systap helper: in CastMyMac.app's Resources, else next to the source."""
    bundled = os.environ.get("RESOURCEPATH")
    if bundled and (Path(bundled) / "systap").exists():
        return Path(bundled) / "systap"
    return Path(__file__).parent / "tap" / "systap"


def tone_source() -> Iterator[tuple[bytes, float]]:
    """A 60 ms 1 kHz click once a second, paced in real time."""
    n = 0
    start = time.monotonic()
    wall0 = time.time()
    while True:
        samples = []
        for i in range(FRAME_SAMPLES):
            t = (n * FRAME_SAMPLES + i) / SAMPLE_RATE
            v = 0.3 * math.sin(2 * math.pi * 1000 * t) if t % 1.0 < 0.06 else 0.0
            samples += (v, v)
        due = start + n * FRAME_SAMPLES / SAMPLE_RATE
        delay = due - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        yield struct.pack(f"{len(samples)}f", *samples), wall0 + (due - start)
        n += 1


def tap_source(mute: bool) -> Iterator[tuple[bytes, float]]:
    """System audio from the Core Audio process-tap helper."""
    binary = tap_binary()
    if not binary.exists():
        raise FileNotFoundError(f"build the tap helper first: {binary.parent}/build.sh")
    cmd = [str(binary)] + ([] if mute else ["--no-mute"])
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0)
    assert proc.stdout is not None
    frame_secs = FRAME_SAMPLES / SAMPLE_RATE
    silence = bytes(FRAME_BYTES)
    try:
        while True:
            # No tap data (no permission, or the tap stalled): keep the
            # receiver's session alive with real-time silence.
            if not select.select([proc.stdout], [], [], 0.1)[0]:
                if proc.poll() is not None:
                    raise RuntimeError(f"audio tap exited with code {proc.returncode}")
                now = time.time()
                for i in range(10):
                    yield silence, now - 0.1 + i * frame_secs
                continue
            buf = b""
            while len(buf) < FRAME_BYTES:
                chunk = proc.stdout.read(FRAME_BYTES - len(buf))
                if not chunk:
                    raise RuntimeError(f"audio tap exited with code {proc.poll()}")
                buf += chunk
            # The block just completed, so its first sample is ~10 ms old.
            yield buf, time.time() - frame_secs
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


class MirrorSession:
    """Streams audio to an already-connected Chromecast until stop() is called.

    The caller owns the connection; the session registers a handler on it,
    launches the mirroring app, and quits the app when it ends.
    on_state(state, detail) is called from the session thread with state one
    of "streaming", "error" or "stopped".
    """

    def __init__(
        self,
        cast: pychromecast.Chromecast,
        *,
        source: str = "tap",
        app: str = "audio",
        delay_ms: int = 100,
        bitrate: int = 128000,
        mute: bool = True,
        on_state: Callable[[str, str], None] | None = None,
    ) -> None:
        self._cast = cast
        self._source = source
        self._app_id = APP_AUDIO_MIRRORING if app == "audio" else APP_SCREEN_MIRRORING
        self._delay_ms = delay_ms
        self._bitrate = bitrate
        self._mute = mute
        self._on_state = on_state or (lambda *_: None)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="mirror", daemon=True)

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

        ctrl = WebRtcController(self._app_id)
        sender: RtpAudioSender | None = None
        encoder: OpusEncoder | None = None
        state, detail = "stopped", ""
        try:
            self._cast.register_handler(ctrl)

            def open_session() -> RtpAudioSender:
                params = StreamParams.generate(self._delay_ms, self._bitrate)
                answer = ctrl.negotiate(params.offer())
                _LOGGER.info("ANSWER: %s", answer)
                return RtpAudioSender(params, self._cast.cast_info.host, answer["udpPort"])

            sender = open_session()
            encoder = OpusEncoder(SAMPLE_RATE, CHANNELS, self._bitrate)
            source = tone_source() if self._source == "tone" else tap_source(self._mute)
            self._on_state("streaming", self._cast.name)

            frames = 0
            next_reconnect = 0.0
            last_log = time.monotonic()
            for pcm, wall in source:
                if self._stop.is_set():
                    break
                sender.send_frame(encoder.encode(pcm), wall)
                frames += 1
                if sender.silent_for() > 3 and time.monotonic() > next_reconnect:
                    if sender.stats["rtcp"] == 0:
                        raise RuntimeError(
                            "receiver never answered over UDP; is another sender "
                            "streaming to it, or is UDP blocked?"
                        )
                    _LOGGER.warning("receiver stopped responding; reconnecting")
                    sender.close()
                    sender = open_session()
                    next_reconnect = time.monotonic() + 10
                if time.monotonic() - last_log > 5:
                    last_log = time.monotonic()
                    _LOGGER.info("frames=%d %s", frames, sender.stats)
            source.close()
        except Exception as exc:  # pylint: disable=broad-except
            if not self._stop.is_set():
                _LOGGER.exception("mirroring failed")
                state, detail = "error", str(exc) or type(exc).__name__
        finally:
            if sender:
                sender.close()
            if encoder:
                encoder.close()
            try:
                self._cast.socket_client.unregister_handler(ctrl)
                self._cast.quit_app(timeout=5)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug("quit_app failed", exc_info=True)
            self._on_state(state, detail)

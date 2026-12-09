"""Minimal ctypes binding to libopus (Homebrew), encoder only."""

from __future__ import annotations

import ctypes
import ctypes.util
import os

_BUNDLED = (  # CastMyMac.app/Contents/Resources/../Frameworks
    os.path.join(os.environ["RESOURCEPATH"], "..", "Frameworks", "libopus.0.dylib")
    if "RESOURCEPATH" in os.environ
    else ""
)
_CANDIDATES = (
    _BUNDLED,
    "/opt/homebrew/lib/libopus.dylib",
    "/usr/local/lib/libopus.dylib",
    ctypes.util.find_library("opus") or "",
)

APPLICATION_RESTRICTED_LOWDELAY = 2051
_SET_BITRATE = 4002
_SET_COMPLEXITY = 4010
_SET_SIGNAL = 4024
_SIGNAL_MUSIC = 3002


def _load() -> ctypes.CDLL:
    for path in _CANDIDATES:
        if path:
            try:
                return ctypes.CDLL(path)
            except OSError:
                continue
    raise OSError("libopus not found; brew install opus")


_lib = _load()
_lib.opus_encoder_create.restype = ctypes.c_void_p
_lib.opus_encoder_create.argtypes = [
    ctypes.c_int32,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.POINTER(ctypes.c_int),
]
_lib.opus_encode_float.restype = ctypes.c_int32
_lib.opus_encode_float.argtypes = [
    ctypes.c_void_p,
    ctypes.c_char_p,
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.c_int32,
]
# Variadic: only the fixed args are declared; ctypes passes the rest as varargs.
_lib.opus_encoder_ctl.restype = ctypes.c_int
_lib.opus_encoder_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int]
_lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]


class OpusEncoder:
    """Float32 interleaved PCM in, one Opus packet out per call."""

    def __init__(self, sample_rate: int, channels: int, bitrate: int) -> None:
        err = ctypes.c_int()
        self._st = _lib.opus_encoder_create(
            sample_rate, channels, APPLICATION_RESTRICTED_LOWDELAY, ctypes.byref(err)
        )
        if err.value != 0 or not self._st:
            raise RuntimeError(f"opus_encoder_create failed: {err.value}")
        self._channels = channels
        self._ctl(_SET_BITRATE, bitrate)
        self._ctl(_SET_COMPLEXITY, 5)
        self._ctl(_SET_SIGNAL, _SIGNAL_MUSIC)
        self._out = ctypes.create_string_buffer(4000)

    def _ctl(self, request: int, value: int) -> None:
        ret = _lib.opus_encoder_ctl(self._st, request, ctypes.c_int32(value))
        if ret != 0:
            raise RuntimeError(f"opus_encoder_ctl({request}) failed: {ret}")

    def encode(self, pcm: bytes) -> bytes:
        frame_size = len(pcm) // (4 * self._channels)
        n = _lib.opus_encode_float(self._st, pcm, frame_size, self._out, len(self._out))
        if n < 0:
            raise RuntimeError(f"opus_encode_float failed: {n}")
        return self._out.raw[:n]

    def close(self) -> None:
        if self._st:
            _lib.opus_encoder_destroy(self._st)
            self._st = None

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

PyChromecast: a Python 3.11+ library (Open Home Foundation / Home Assistant) for discovering and controlling Google Cast devices. It is a library, not an app. The only runtime dependencies are `protobuf`, `zeroconf` and `casttube`.

## Commands

```bash
pip install -r requirements.txt -r requirements-test.txt
```

CI (`.github/workflows/test.yml`) runs these checks. They are the whole quality gate:

```bash
ruff format examples pychromecast --check --diff
ruff check examples pychromecast
mypy examples pychromecast
pylint examples pychromecast
rstcheck README.rst
```

- There is **no test suite**. To verify a change, run one of the scripts in `examples/` against a real cast device on the LAN. Run them as modules from the repo root, because they use relative imports: `.venv/bin/python -m examples.get_chromecasts`. Most examples accept `--show-debug` and `--show-discovery-debug` (see `examples/common.py`).
- Local dev uses a venv at `.venv`, with the package installed by `pip install -r requirements.txt -e .`. mDNS discovery fails inside the Claude Code sandbox with zeroconf `[Errno 65] No route to host`. Run discovery and device commands outside the sandbox.
- mypy runs in strict mode (`disallow_untyped_defs` and related flags). Every new function needs full type annotations, and that includes the examples.
- Pre-commit runs ruff check/format and rstcheck on `README.rst`.
- Build the package with `python -m build`. Releases are published to PyPI by `pythonpublish.yml` when a GitHub release is published. The version lives in `pyproject.toml`.
- Regenerate the protobuf code (`pychromecast/generated/*_pb2.py/.pyi`) from `chromecast_protobuf/*.proto` with:
  ```bash
  protoc -I=chromecast_protobuf/ --python_out=pychromecast/generated/ --pyi_out=pychromecast/generated/ chromecast_protobuf/authority_keys.proto chromecast_protobuf/cast_channel.proto chromecast_protobuf/logging.proto
  ```
  Never edit the generated files by hand. Ruff excludes `*_pb2.*`.

## Architecture

**Discovery (`discovery.py`).** `CastBrowser` combines two sources. One is a `ZeroConfListener` that watches mDNS `_googlecast._tcp`. The other is a `HostBrowser` thread that polls a list of known hosts over HTTP, for networks where mDNS doesn't work. Both feed `CastInfo` records (in `models.py`) into `browser.devices`, keyed by UUID, and report changes through an `AbstractCastListener` (add/update/remove callbacks). `dial.py` handles the HTTP device-info lookups and resolves the cast type (audio, group or cast). The helpers in `__init__.py`, such as `get_chromecasts` and `get_listed_chromecasts`, wrap the browser and return `(chromecasts, browser)`. The caller has to stop the browser.

**Connection (`socket_client.py`).** `Chromecast` (in `__init__.py`) is a thin facade. It owns a `SocketClient` and forwards methods to it, such as `play_media`, `register_handler` and `set_volume`. `SocketClient` is a `threading.Thread` that keeps one TLS socket to port 8009. It handles reconnects and retries (`tries`, `retry_wait`) and frames length-prefixed `CastMessage` protobufs. `cast.wait()` starts the thread and blocks until the receiver status arrives. All incoming messages are processed on that thread, so controller callbacks and listeners also run there.

**Controllers (`controllers/`).** The Cast protocol is organised as JSON-over-namespace channels. Each `BaseController` subclass owns one namespace string. `SocketClient._route_message` sends each incoming message to every handler registered for its namespace through `receive_message(message, data)`. The handler returns `True` if it handled the message. Built-in controllers:
- `ConnectionController` is defined in `socket_client.py`. `HeartbeatController` (ping/pong) and `ReceiverController` (platform namespace: app launch and stop, volume, `CastStatus`) are registered automatically.
- `MediaController` handles the standard media namespace. Most app controllers subclass `BaseMediaPlayer`.
- `MultizoneController` handles speaker groups.
- App-specific controllers: YouTube, Plex, BBC, Yle, NRK, Supla, DashCast, Home Assistant and others. Each one sets `supporting_app_id`. If the running app doesn't support the controller's namespace, `launch()` starts that app.

Key `BaseController` flags: `target_platform=True` sends to the receiver/platform instead of the current app's transport, and `app_must_match` forces the app to launch even when another app supports the same namespace.

**Async pattern (`response_handler.py`).** Methods that send messages take an optional `callback_function: CallbackType`, called as `(msg_sent: bool, response: dict | None)`. `SocketClient` matches responses to requests by `requestId`. Blocking wrappers use `WaitResponse` and raise `RequestTimeout` or `RequestFailed` (in `error.py`). `chain_on_success` sequences steps. A typical sequence is to launch the app, then send the load command when the launch succeeds.

**Quick play (`quick_play.py`).** `quick_play(cast, app_name, data)` maps an app slug such as `"youtube"`, `"bbcsounds"` or `"default_media_receiver"` to its `QuickPlayController`, registers it, and calls `quick_play(**data)`. Home Assistant uses this entry point. A new app controller has to be added to this mapping before it can be used through quick play.

**Adding a namespace.** Subclass `BaseController` with the namespace (and `supporting_app_id` if the namespace belongs to an app), implement `receive_message`, and send with `self.send_message(...)`. Then register it with `cast.register_handler(...)`. The README describes how to capture an existing app's messages with `chrome://net-export` and netlog-viewer.

## castbar (macOS menu bar app)

`castbar/` is a PyObjC menu bar app built on the library. It is not part of the published package, and CI doesn't lint it. Run it with `.venv/bin/python -m castbar` outside the sandbox. It needs `pip install -r castbar/requirements.txt`.
- `media.py` classifies input. YouTube links become a `YouTubeItem`. On a TV with SmartTube linked (menu: Link SmartTube…), `smarttube.py` sends the video id over the YouTube lounge API (casttube plus pause/play/stopVideo commands), and SmartTube streams it at full quality without ads. `PlayerState` long-polls the lounge for position/state (seek bar, Play/Pause) on a session with its own device id: SmartTube only reports to the latest bind per id, so sharing casttube's fixed id silences it. Stop only pauses in SmartTube. Pairings (cast uuid → permanent lounge screen id) live in `~/Library/Application Support/Castbar/smarttube.json`. Without SmartTube, TVs get yt-dlp's HLS or 360p stream on the Default Media Receiver, and speakers get the audio stream. Other URLs become a `UrlItem`; the content type is guessed from the extension or from a HEAD request. Local paths become a `FileItem`.
- `fileserver.py` serves local files over HTTP with Range support, using a random token URL on the LAN IP that routes to the device.
- `caster.py` owns the `CastBrowser` and caches `Chromecast` connections. It runs all blocking pychromecast calls on a thread pool.
- Build the standalone app with `cd packaging && ../.venv/bin/python setup.py py2app` (py2app). The output is `packaging/dist/Castbar.app`, which you install with `ditto` into `/Applications`. `packaging/setup.py` has to list the `@rpath` dylibs from the miniforge Python (libffi, libssl, ...) under `frameworks`. Keep the packaging files outside `castbar/`, or py2app recursively bundles its own `dist/`. `packaging/make_icon.py` regenerates `Castbar.icns`.
- `app.py` holds the UI. Drag and drop works because the status button's window is registered for dragged types and its delegate is set to `AppDelegate`. Helper methods on `NSObject` subclasses must be marked `@objc.python_method`. Background results reach the main thread through `AppHelper.callAfter`.

## Networking caveats

Discovery needs multicast UDP 5353 inbound and outbound, on the same subnet as the devices. When that isn't possible, pass known hosts to the discovery functions. `pychromecast.IGNORE_CEC` is a list of fnmatch patterns matched against friendly names. For matching devices, `is_active_input` is ignored when deciding whether the device is idle.

## castaudio (system audio → Cast, low latency)

The standalone `castaudio/` CLI streams Mac system audio to a cast device over Cast Streaming, the RTP protocol behind Chrome's "Cast tab". It does not use the HTTP media receiver. Like castbar, it is outside the package and CI. Setup: `pip install -r castaudio/requirements.txt`, `brew install opus`, `castaudio/tap/build.sh`. Run: `.venv/bin/python -m castaudio --device <name> --source tap|tone [--delay ms]`, outside the sandbox.
- `cast_streaming.py`: `WebRtcController` launches a mirroring app (audio `85CDB22F` or screen `0F5096E8`) and does the OFFER/ANSWER on `urn:x-cast:com.google.cast.webrtc`. `RtpAudioSender` sends 10 ms Opus frames as Cast RTP: the standard header plus a Cast header, with the payload encrypted using AES-128-CTR (the nonce is the IV mask XOR the frame id at bytes 8–11). It also sends RTCP sender reports every 100 ms and resends frames when Cast feedback reports losses. The wire format follows Open Screen libcast.
- `tap/systap.swift` creates a global Core Audio process tap. The tap is muted locally unless `--no-mute` is passed. The helper writes 48 kHz float32 stereo to stdout.
- Android TV receivers (the onn. box) have no audio-only mirroring app (`LAUNCH_ERROR NOT_FOUND`). Use `--app screen` on them, which takes over the TV.

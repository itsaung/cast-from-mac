# Cast from Mac

The Git root is this `cast-from-mac/` directory, one level below the workspace directory. Run the commands below from the Git root unless specified otherwise.

## Project layout

- `pychromecast/` is the Python 3.11+ Google Cast library. Discovery lives in `discovery.py`, the Cast transport in `socket_client.py`, and receiver-specific behavior in `controllers/`.
- `castbar/` is CastMyMac, the PyObjC macOS menu bar app. Start with `app.py` for UI, `caster.py` for dispatch, `media.py` for input classification, `fileserver.py` for LAN file serving, and `tv.py` for the Castbar TV client. Use `AppHelper.callAfter` to return background results to the UI thread.
- `castaudio/` contains audio and window mirroring. Native macOS helpers live in `castaudio/tap/` and are built by `castaudio/tap/build.sh`.
- `castbar-tv/` is the Kotlin/Media3 Android TV receiver. See its README for pairing, protocol v1, build requirements, and hardware checks. Pairing, load, control, and status changes may require updates on both sides.
- `packaging/setup.py` builds the standalone CastMyMac macOS app with py2app. Change source or packaging inputs instead of editing built apps, bundled Python files, or APKs.

## Run and verify

- In a Python 3.11+ virtual environment, install the local library with `python -m pip install -e .`. On macOS, install `castbar/requirements.txt` and launch with `python -m castbar`. For audio work, also see `castaudio/requirements.txt`.
- Run app regression tests with `python -m unittest discover -s tests -v`. The TV HTTP and RTP sender tests bind local sockets, which may require running from a regular terminal.
- For library changes, install `requirements-test.txt` and use the checks in `.github/workflows/test.yml`. CI runs Ruff formatting and lint, mypy, and pylint on `examples/` and `pychromecast/`, plus rstcheck on `README.rst`. Use full type annotations in library and example code.
- For an Android TV build, use JDK 17+ and Android SDK platform 35 with build-tools 35.0.0, then run `./gradlew assembleDebug` from `castbar-tv/`.
- For Cast discovery or playback changes, check against a device on the same LAN when available. Run library examples as modules from the Git root, such as `python -m examples.get_chromecasts`. Report any device checks you could not run.
- Edit schemas in `chromecast_protobuf/` and regenerate `pychromecast/generated/` with protoc when a schema changes.

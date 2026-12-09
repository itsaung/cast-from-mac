# Castbar TV — local-network preview

Native Kotlin / Media3 Android TV receiver and CastMyMac integration. No accounts, cloud backend, indexing, or transcoding.

## Use

1. Open **Castbar TV** from the TV launcher.
2. TV **Settings → Pair Mac** shows a five-minute code.
3. Select **Castbar TV** in the Mac menu, then **Pair Castbar TV…**.
4. Send a direct URL, supported website URL, or local file using the existing CastMyMac menu/drop target.
5. Open a recent card on TV to resume, restart, or remove it.

YouTube remains on the existing SmartTube device; select that device for YouTube links. The TV receiver is a separate destination.

Remote: Select reveals controls, then activates focused controls; hidden-control Left/Right seek 10 seconds, repeated events accelerate to 30/60 seconds; Down reveals controls; media Play/Pause toggles; Back dismisses a menu/controls before returning Home. Home retains launcher behavior.

History stores at most 100 records in private SQLite storage. Disable recording or clear it in Settings. Removing a record also prevents the current session from immediately adding it back. Authentication headers are session-only and excluded from SQLite; original webpage URLs are retained for refresh. A Mac source registry allows **Send again from Mac** to re-serve files after a Mac restart. The original file must still exist. Website re-extraction depends on the site's support in yt-dlp.

## Build

Requires JDK 17+ (tested with 21), Android SDK platform 35 and build-tools 35.0.0.

```sh
export JAVA_HOME=/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home
export ANDROID_HOME="$HOME/Library/Android/sdk"
cd castbar-tv
./gradlew assembleDebug
adb -s YOUR_DEVICE install -r app/build/outputs/apk/debug/app-debug.apk
```

Mac: install `castbar/requirements.txt`, protobuf, zeroconf, casttube, requests, certifi, py2app in a Python 3.11+ environment. From `packaging`, run `python setup.py py2app --dist-dir tv-dist --bdist-base tv-build`.

Regression checks: `python -m unittest discover -s tests -v`.

## Protocol v1

mDNS `_castbar._tcp`, port 9898. `GET /hello` exposes ID/name/version. `POST /pair` takes code/name and issues a per-Mac bearer token. Five attempts per code; codes expire in five minutes and are single-use. Settings can revoke individual paired Macs.

Authenticated routes: `POST /load` (id, url, title, mime, source, originalPage, optional headers/position), `POST /control` (action, optional position/volume), `GET /status` (position/duration in milliseconds, playing, seekable, title, refresh request). Only HTTP(S) media URLs are accepted. Mac tokens/source registry are private files with mode 0600.

## Preview boundaries

- Open the TV app before sending. ADB is used only for installation/testing. Automatic launch or wake from the Mac is not implemented.
- This preview uses HTTP on the trusted home LAN, including pairing/control and local-file serving. It is not suitable for untrusted/shared networks; TLS/pinning is a future release requirement.
- APK uses the local Android debug signing key; Mac app is locally signed, not notarized. Preserve the Android key for upgrades. These are development artifacts, not store releases.
- Hardware decoding uses the box's codecs. HLS/DASH modules are included; codec, DRM, and website support are not universal.
- Embedded subtitle/audio selection is available. Subtitle preferences currently mean default on/off; external subtitle-file sending and language preferences remain future work.
- Custom physical-remote shortcuts and held-key timing need hands-on validation. Standard injected Android key events have been tested.

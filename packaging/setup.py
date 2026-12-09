"""Build CastMyMac.app:  cd packaging && ../.venv/bin/python setup.py py2app

Set CASTMYMAC_SUPPORT_URL to override the Ko-fi URL, or leave the variable empty
to disable the support menu and prompt for a build.
See SPARKLE.md for update-enabled builds.
"""

from base64 import b64decode
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
from urllib.parse import urlsplit

from py2app.build_app import py2app
from setuptools import setup

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)  # so py2app finds castbar and pychromecast in the repo

# conda/miniforge Pythons link these via @rpath, which py2app doesn't resolve itself.
_LIBDIR = os.path.join(sys.base_prefix, "lib")
_RPATH_LIBS = [
    "libffi.8.dylib", "libssl.3.dylib", "libcrypto.3.dylib", "libz.1.dylib",
    "libbz2.dylib", "liblzma.5.dylib", "libexpat.1.dylib", "libmpdec.4.dylib",
]
FRAMEWORKS = [
    os.path.join(_LIBDIR, n) for n in _RPATH_LIBS if os.path.exists(os.path.join(_LIBDIR, n))
]


def sparkle_config():
    settings = (
        "CASTMYMAC_SPARKLE_FRAMEWORK",
        "CASTMYMAC_UPDATE_FEED_URL",
        "CASTMYMAC_UPDATE_PUBLIC_KEY",
    )
    framework, feed, key = (os.environ.get(name, "").strip() for name in settings)
    if not (framework or feed or key):
        return None, {}
    if not (framework and feed and key):
        raise SystemExit("Sparkle builds require " + ", ".join(settings))

    path = Path(framework).expanduser().resolve()
    if path.name != "Sparkle.framework" or not all(
        (path / name).is_file() for name in ("Sparkle", "Autoupdate", "Updater.app/Contents/Info.plist")
    ):
        raise SystemExit("CASTMYMAC_SPARKLE_FRAMEWORK must point to a complete Sparkle 2 framework")
    try:
        info = plistlib.loads((path / "Resources/Info.plist").read_bytes())
    except (OSError, plistlib.InvalidFileException):
        raise SystemExit("Cannot read Sparkle.framework's Info.plist") from None
    version = re.match(r"^(\d+)\.(\d+)(?:\.|$)", str(info.get("CFBundleShortVersionString", "")))
    if version is None or not (2, 9) <= tuple(map(int, version.groups())) < (3, 0):
        raise SystemExit("Sparkle 2.9 or newer in the 2.x series is required for signed feeds")

    try:
        url = urlsplit(feed)
        valid_url = url.scheme == "https" and url.hostname and not (
            url.username or url.password or url.fragment
        )
        url.port  # Reject malformed ports.
    except ValueError:
        valid_url = False
    if not valid_url:
        raise SystemExit("CASTMYMAC_UPDATE_FEED_URL must be a public HTTPS URL")
    try:
        valid_key = len(b64decode(key, validate=True)) == 32
    except ValueError:
        valid_key = False
    if not valid_key:
        raise SystemExit("CASTMYMAC_UPDATE_PUBLIC_KEY must be Sparkle's base64 Ed25519 public key")
    return path, {
        "SUFeedURL": feed,
        "SUPublicEDKey": key,
        "SUVerifyUpdateBeforeExtraction": True,
        "SURequireSignedFeed": True,
    }


def embed_sparkle(framework: Path, app: Path) -> None:
    """Preserve Sparkle's helper layout and sign it from the inside out."""
    target = app / "Contents/Frameworks/Sparkle.framework"
    subprocess.run(["/usr/bin/ditto", "--noqtn", framework, target], check=True)
    components = [
        (target / "Autoupdate").resolve(),
        (target / "Updater.app").resolve(),
        *(path.resolve() for path in (target / "XPCServices").glob("*.xpc")),
        target,
        app,
    ]
    for component in components:
        subprocess.run(
            ["/usr/bin/codesign", "--force", "--sign", "-", "--preserve-metadata=entitlements", component],
            check=True,
        )
    subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", app], check=True)


SPARKLE_FRAMEWORK, SPARKLE_PLIST = sparkle_config()


class CastMyMacBuild(py2app):
    def run(self):
        if SPARKLE_FRAMEWORK is not None and self.alias:
            raise SystemExit("Build a standalone app to enable Sparkle")
        super().run()
        if SPARKLE_FRAMEWORK is not None and not self.dry_run:
            for app in self.app_files:
                # Copy after macholib runs so Sparkle keeps its own helpers and load paths.
                embed_sparkle(SPARKLE_FRAMEWORK, Path(app))


setup(
    name="CastMyMac",
    app=["run_castbar.py"],
    cmdclass={"py2app": CastMyMacBuild},
    options={
        "py2app": {
            "iconfile": "CastMyMac.icns",
            "resources": [os.path.join(ROOT, "LICENSE")],
            "frameworks": FRAMEWORKS,
            "excludes": ["tkinter", "setuptools", "pip"],
            "packages": ["castbar", "pychromecast", "zeroconf", "casttube", "requests", "certifi", "yt_dlp"],
            "plist": {
                "CFBundleName": "CastMyMac",
                "CFBundleDisplayName": "CastMyMac",
                "CFBundleIdentifier": "com.aung.castbar",
                "CFBundleShortVersionString": "0.1.6",
                "CFBundleVersion": "0.1.6",
                "CastMyMacSupportURL": os.environ.get(
                    "CASTMYMAC_SUPPORT_URL", "https://ko-fi.com/tips4aun"
                ),
                "LSUIElement": True,  # menu bar only, no Dock icon
                "LSMinimumSystemVersion": "27.2",
                "NSLocalNetworkUsageDescription": "CastMyMac finds and controls Chromecast devices on your local network.",
                "NSBonjourServices": ["_googlecast._tcp", "_castbar._tcp"],
                **SPARKLE_PLIST,
            },
        }
    },
)

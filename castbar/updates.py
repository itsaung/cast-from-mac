"""Load Sparkle from this app's Frameworks directory."""

import logging
from pathlib import Path

from Foundation import NSBundle


_LOGGER = logging.getLogger(__name__)


def start_updater():
    """Start Sparkle on the main thread in update-enabled app bundles."""
    app = NSBundle.mainBundle()
    if (
        not app.objectForInfoDictionaryKey_("SUFeedURL")
        or not app.objectForInfoDictionaryKey_("SUPublicEDKey")
    ):
        return None

    path = Path(app.bundlePath()) / "Contents/Frameworks/Sparkle.framework"
    sparkle = NSBundle.bundleWithPath_(str(path))
    if sparkle is None:
        _LOGGER.error("Missing bundled Sparkle framework: %s", path)
        return None
    loaded, error = sparkle.loadAndReturnError_(None)
    if not loaded:
        _LOGGER.error("Could not load Sparkle: %s", error)
        return None

    controller = sparkle.classNamed_("SPUStandardUpdaterController")
    if controller is None:
        _LOGGER.error("Bundled Sparkle has no standard updater controller")
        return None
    return controller.alloc().initWithStartingUpdater_updaterDelegate_userDriverDelegate_(
        True, None, None
    )

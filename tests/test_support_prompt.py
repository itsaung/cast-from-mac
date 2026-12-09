"""The Ko-fi prompt follows a successful cast and is shown only once."""

from concurrent.futures import Future
import sys
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(sys.platform == "darwin", "requires the macOS menu")
class SupportPromptTests(unittest.TestCase):
    def setUp(self):
        from castbar import app

        self.app = app
        state = {}
        defaults = Mock()
        defaults.integerForKey_.side_effect = lambda key: state.get(key, 0)
        defaults.boolForKey_.side_effect = lambda key: state.get(key, False)
        defaults.setInteger_forKey_.side_effect = lambda value, key: state.update({key: value})
        defaults.setBool_forKey_.side_effect = defaults.setInteger_forKey_.side_effect
        defaults_class = self.enterContext(patch.object(app, "NSUserDefaults"))
        defaults_class.standardUserDefaults.return_value = defaults
        self.enterContext(patch.object(app, "Caster"))
        bundle = self.enterContext(patch.object(app, "NSBundle")).mainBundle.return_value
        bundle.objectForInfoDictionaryKey_.return_value = "https://ko-fi.com/tips4aun"
        self.enterContext(patch.object(app, "_symbol", return_value=None))
        for name in ("NSView", "NSTextField", "NSButton", "NSViewController"):
            self.enterContext(patch.object(app, name))
        frame = app.NSMakeRect(0, 0, 110, 24)
        app.NSView.alloc.return_value.initWithFrame_.return_value.frame.return_value = frame
        popover_class = self.enterContext(patch.object(app, "NSPopover"))
        self.popover = popover_class.alloc.return_value.init.return_value
        self.popover.isShown.return_value = True
        self.enterContext(patch.object(app.AppHelper, "callAfter", side_effect=lambda f, *args: f(*args)))

    def delegate(self):
        delegate = self.app.AppDelegate.alloc().init()
        delegate.item = Mock()
        return delegate

    def test_fifth_success_shows_once_even_after_relaunch(self):
        successful = Future()
        successful.set_result("Example video")
        failed = Future()
        failed.set_exception(self.app.UnsupportedInput("Unsupported link"))
        delegate = self.delegate()
        for _ in range(4):
            delegate._cast_done(successful, "TV")
        delegate._cast_done(failed, "TV")
        self.popover.showRelativeToRect_ofView_preferredEdge_.assert_not_called()

        delegate = self.delegate()
        delegate.menuWillOpen_(None)
        delegate._cast_done(successful, "TV")
        self.popover.showRelativeToRect_ofView_preferredEdge_.assert_not_called()
        delegate.menuDidClose_(None)
        self.popover.showRelativeToRect_ofView_preferredEdge_.assert_called_once()
        self.app.NSTextField.wrappingLabelWithString_.assert_called_once_with(self.app.SUPPORT_MESSAGE)
        delegate.dismissSupportPrompt_(None)
        self.popover.close.assert_called_once()

        delegate = self.delegate()
        for _ in range(5):
            delegate._cast_done(successful, "TV")
        self.popover.showRelativeToRect_ofView_preferredEdge_.assert_called_once()

        workspace = self.enterContext(patch.object(self.app, "NSWorkspace"))
        delegate.openSupport_(None)
        url = workspace.sharedWorkspace.return_value.openURL_.call_args.args[0]
        self.assertEqual(url.absoluteString(), "https://ko-fi.com/tips4aun")

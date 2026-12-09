"""Google Home discovery lifecycle with controlled Bonjour and host updates."""

import sys
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from zeroconf import ServiceInfo

from castbar.caster import Caster


if sys.platform == "darwin":
    from AppKit import NSMenu, NSMenuItem

    class CastTestMenuItem(NSMenuItem):
        """Avoid loading system artwork when running without a window server."""

        @classmethod
        def separatorItem(cls):
            return cls.alloc().initWithTitle_action_keyEquivalent_("", None, "")

        def setState_(self, _value):
            pass


class GoogleHomeDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.uuid = UUID("00000000-0000-4000-8000-000000000001")
        self.kind = "_googlecast._tcp.local."
        self.service = "Google-Home-1." + self.kind
        self.host = "192.0.2.1"
        self.name = "Kitchen speaker"
        self.zconf = Mock()
        self.zconf.get_service_info.return_value = ServiceInfo(
            self.kind, self.service, parsed_addresses=[self.host], port=8009,
            properties={"id": self.uuid.hex, "md": "Google Home", "fn": self.name},
        )
        self.changed = Mock()
        with patch("castbar.caster.zeroconf.Zeroconf", return_value=self.zconf), \
             patch("castbar.caster.TVClient") as tv:
            tv.return_value.devices = {}
            self.caster = Caster(self.changed)
        self.listener = self.caster._browser.zeroconf_listener

    def announce(self):
        self.listener.add_service(self.zconf, self.kind, self.service)

    def withdraw(self):
        self.listener.remove_service(self.zconf, self.kind, self.service)

    def test_last_service_controls_visibility(self):
        self.announce()
        expected = [(self.uuid, self.name, "audio")]
        self.assertEqual(self.caster.devices(), expected)
        polling = self.caster._browser.host_browser
        device = (8009, self.name, "Google Home", self.uuid, "audio", "Google")
        polling._update_devices(self.host, [device], [self.uuid])
        self.withdraw()
        self.assertEqual(self.caster.devices(), expected)
        polling._update_devices(self.host, [], [])
        self.assertEqual(self.caster.devices(), [])
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.caster._connect(self.uuid)
        self.announce()
        self.assertEqual(self.caster.devices(), expected)

    @unittest.skipUnless(sys.platform == "darwin", "requires the macOS menu")
    def test_google_home_appears_in_open_cast_menu_and_returns(self):
        from castbar.app import AppDelegate

        self.enterContext(patch("castbar.app.NSMenuItem", CastTestMenuItem))
        self.enterContext(patch("castbar.app._symbol", return_value=None))
        with patch("castbar.app.Caster", return_value=self.caster):
            app = AppDelegate.alloc().init()
        self.changed.side_effect = app._devices_changed
        app.menu = NSMenu.alloc().init()
        app.menuNeedsUpdate_(app.menu)
        app.menuWillOpen_(app.menu)
        self.announce()
        row = app.menu.itemWithTitle_(self.name)
        self.assertIsNotNone(row)
        self.assertEqual(str(row.action()), "selectDevice:")
        self.assertEqual(row.representedObject(), str(self.uuid))
        self.assertEqual(app.selected, self.uuid)
        self.assertTrue(app.menu.itemWithTitle_("Cast File…").isEnabled())
        self.withdraw()
        self.assertIsNone(app.menu.itemWithTitle_(self.name))
        self.assertIsNone(app.selected)
        app.selectDevice_(row)
        self.assertIsNone(app.selected)
        self.assertFalse(app.menu.itemWithTitle_("Cast File…").isEnabled())
        self.announce()
        self.assertIsNotNone(app.menu.itemWithTitle_(self.name))
        self.assertEqual(app.selected, self.uuid)
        app.menuDidClose_(app.menu)


@unittest.skipUnless(sys.platform == "darwin", "requires the macOS menu")
class CastMenuTests(unittest.TestCase):
    def test_tv_menu_offers_media_casting_without_recording(self):
        from castbar import app

        self.enterContext(patch.object(app, "NSMenuItem", CastTestMenuItem))
        self.enterContext(patch.object(app, "_symbol", return_value=None))
        caster = self.enterContext(patch.object(app, "Caster")).return_value
        caster.devices.return_value = [(UUID(int=1), "Living room TV", "cast")]
        caster.playback.return_value = None
        delegate = app.AppDelegate.alloc().init()
        menu = NSMenu.alloc().init()
        delegate.menuNeedsUpdate_(menu)

        for title in ("Cast Link from Clipboard", "Cast URL…", "Cast File…", "Stop Casting"):
            self.assertTrue(menu.itemWithTitle_(title).isEnabled(), title)
        for title in ("Cast Window", "Mirror Mac Audio", "  Keep Mac Speakers On"):
            self.assertIsNone(menu.itemWithTitle_(title), title)

    def test_update_menu_tracks_sparkle_and_dispatches_manual_check(self):
        from castbar import app

        self.enterContext(patch.object(app, "NSMenuItem", CastTestMenuItem))
        self.enterContext(patch.object(app, "Caster")).return_value.devices.return_value = []
        application = self.enterContext(patch.object(app, "NSApp"))
        delegate = app.AppDelegate.alloc().init()
        menu = NSMenu.alloc().init()
        title = "Check for Updates…"
        delegate.menuNeedsUpdate_(menu)
        self.assertIsNone(menu.itemWithTitle_(title))

        controller = delegate._updater_controller = Mock()
        available = controller.updater.return_value.canCheckForUpdates
        available.return_value = False
        delegate.menuNeedsUpdate_(menu)
        self.assertFalse(menu.itemWithTitle_(title).isEnabled())
        delegate.checkForUpdates_(None)
        controller.checkForUpdates_.assert_not_called()

        available.return_value = True
        delegate.menuNeedsUpdate_(menu)
        row = menu.itemWithTitle_(title)
        self.assertTrue(row.isEnabled())
        self.assertEqual(str(row.action()), "checkForUpdates:")
        delegate.checkForUpdates_(row)
        application.activateIgnoringOtherApps_.assert_called_once_with(True)
        controller.checkForUpdates_.assert_called_once_with(row)

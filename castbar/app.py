"""macOS menu bar UI: drop files/links on the icon, or paste a link, to cast."""

from __future__ import annotations

from concurrent.futures import Future
import logging
from uuid import UUID

import objc
from AppKit import (
    NSAlert,
    NSAlertFirstButtonReturn,
    NSApp,
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSButton,
    NSEventTypeLeftMouseUp,
    NSDragOperationCopy,
    NSDragOperationNone,
    NSImage,
    NSMinYEdge,
    NSMenu,
    NSMenuItem,
    NSModalResponseOK,
    NSOpenPanel,
    NSPasteboard,
    NSPasteboardTypeFileURL,
    NSPasteboardTypeString,
    NSPasteboardTypeURL,
    NSPopover,
    NSPopoverBehaviorTransient,
    NSSlider,
    NSStatusBar,
    NSTextField,
    NSVariableStatusItemLength,
    NSView,
    NSViewController,
    NSWorkspace,
)
from Foundation import NSBundle, NSURL, NSMakeRect, NSObject, NSUserDefaults
from PyObjCTools import AppHelper

from .caster import Caster
from .media import UnsupportedInput
from .updates import start_updater

_LOGGER = logging.getLogger(__name__)
DEFAULTS_DEVICE_KEY = "selectedDevice"
DEFAULTS_SUCCESSFUL_CASTS_KEY = "successfulCasts"
DEFAULTS_SUPPORT_PROMPT_SHOWN_KEY = "supportPromptShown"
SUPPORT_PROMPT_AFTER_CASTS = 5
SUPPORT_MESSAGE = (
    "CastMyMac makes it easy to send links from your Mac to your connected devices. "
    "If it saved you a few clicks, a coffee helps me keep it free and build the next update. "
    "Thanks! — Aun"
)
SEARCHING = "Searching for devices…"
READY = "Ready — drop a file or link on the icon"


def _fmt_time(seconds: float) -> str:
    s = int(max(seconds, 0))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _symbol(name: str) -> NSImage:
    img = NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, "Cast")
    img.setTemplate_(True)
    return img


class AppDelegate(NSObject):
    def init(self):  # noqa: D401 - ObjC initializer
        self = objc.super(AppDelegate, self).init()
        if self is None:
            return None
        self.caster = Caster(self._devices_changed_bg)
        self.selected: UUID | None = None
        self._menu_open = False
        self._menu_devices: list[tuple[UUID, str, str]] = []
        self.status_text = SEARCHING
        self.busy = False
        self._seek_label: NSTextField | None = None
        self._seek_duration = 0.0
        self._support_popover: NSPopover | None = None
        self._updater_controller = None
        return self

    # --- lifecycle ----------------------------------------------------------

    def applicationDidFinishLaunching_(self, _note) -> None:
        self.item = NSStatusBar.systemStatusBar().statusItemWithLength_(
            NSVariableStatusItemLength
        )
        button = self.item.button()
        button.setImage_(_symbol("tv"))
        button.setToolTip_("CastMyMac — drop a file or link here to cast")

        self.menu = NSMenu.alloc().init()
        self.menu.setDelegate_(self)
        self.menu.setAutoenablesItems_(False)
        self.item.setMenu_(self.menu)

        # Dropping onto the status item: the button's window forwards dragging
        # destination messages to its delegate.
        window = button.window()
        window.registerForDraggedTypes_(
            [NSPasteboardTypeFileURL, NSPasteboardTypeURL, NSPasteboardTypeString]
        )
        window.setDelegate_(self)

        self._updater_controller = start_updater()
        self.caster.start()

    def applicationWillTerminate_(self, _note) -> None:
        self.caster.stop()

    # --- devices ------------------------------------------------------------

    @objc.python_method
    def _devices_changed_bg(self) -> None:
        AppHelper.callAfter(self._devices_changed)

    @objc.python_method
    def _devices_changed(self) -> None:
        devices = self.caster.devices()
        self._sync_selection(devices)
        if self._menu_open and devices != self._menu_devices:
            self.menuNeedsUpdate_(self.menu)

    @objc.python_method
    def _sync_selection(self, devices: list[tuple[UUID, str, str]]) -> None:
        if not devices:
            self.selected = None
            if self.status_text == READY:
                self.status_text = SEARCHING
            return
        saved = NSUserDefaults.standardUserDefaults().stringForKey_(DEFAULTS_DEVICE_KEY)
        preferred = next((uuid for uuid, _, _ in devices if str(uuid) == saved), None)
        if preferred:
            self.selected = preferred
        elif all(uuid != self.selected for uuid, _, _ in devices):
            video = next((uuid for uuid, _, kind in devices if kind not in ("audio", "group")), None)
            self.selected = video or devices[0][0]
        if self.status_text == SEARCHING:
            self.status_text = READY

    @objc.python_method
    def _select(self, uuid: UUID) -> None:
        self.selected = uuid
        NSUserDefaults.standardUserDefaults().setObject_forKey_(
            str(uuid), DEFAULTS_DEVICE_KEY
        )

    @objc.python_method
    def _selected_name(self) -> str:
        for uuid, name, _ in self.caster.devices():
            if uuid == self.selected:
                return name
        return "?"

    # --- menu ---------------------------------------------------------------

    def menuWillOpen_(self, menu) -> None:
        self._menu_open = True

    def menuDidClose_(self, menu) -> None:
        self._menu_open = False
        AppHelper.callAfter(self._show_support_prompt)

    def menuNeedsUpdate_(self, menu) -> None:
        menu.removeAllItems()

        def add(title, action=None, key="", enabled=True):
            mi = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                title, action, key
            )
            mi.setTarget_(self)
            mi.setEnabled_(enabled and action is not None)
            menu.addItem_(mi)
            return mi

        devices = self.caster.devices()
        self._sync_selection(devices)
        self._menu_devices = devices
        add(self.status_text)
        menu.addItem_(NSMenuItem.separatorItem())
        add("Cast to")
        if not devices:
            add("  Searching…")
        for uuid, name, ctype in devices:
            icon = {"cast": "tv", "audio": "hifispeaker", "group": "hifispeaker.2"}
            mi = add(name, "selectDevice:")
            mi.setRepresentedObject_(str(uuid))
            mi.setImage_(_symbol(icon.get(ctype, "tv")))
            mi.setState_(1 if uuid == self.selected else 0)
            mi.setIndentationLevel_(1)

        menu.addItem_(NSMenuItem.separatorItem())
        have = self.selected is not None and not self.busy
        add("Cast Link from Clipboard", "castClipboard:", "v", have)
        add("Cast URL…", "castURLPrompt:", "l", have)
        add("Cast File…", "castFilePrompt:", "o", have)

        kind = next((d[2] for d in devices if d[0] == self.selected), "")
        if kind == "castbar":
            add("  Pair Castbar TV…", "pairTV:", "", not self.busy)
        if self.selected is not None and kind not in ("audio", "group", "castbar"):
            if self.caster.has_smarttube(self.selected):
                add("  Unlink SmartTube", "unlinkSmartTube:", "", not self.busy)
            else:
                add("  Link SmartTube…", "linkSmartTube:", "", not self.busy)
        menu.addItem_(NSMenuItem.separatorItem())
        add("Play / Pause", "togglePlay:", "p", have)
        add("Stop Casting", "stopCasting:", ".", have)
        self._add_seek_bar(menu)
        vol = add("Volume", None, enabled=have)
        vol.setEnabled_(have)
        sub = NSMenu.alloc().init()
        for pct in (0, 10, 25, 50, 75, 100):
            vi = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                f"{pct}%", "setVolume:", ""
            )
            vi.setTarget_(self)
            vi.setTag_(pct)
            sub.addItem_(vi)
        vol.setSubmenu_(sub)

        menu.addItem_(NSMenuItem.separatorItem())
        if self._support_url() is not None:
            add("☕💛 Buy me a coffee…", "openSupport:")
        if self._updater_controller is not None:
            add(
                "Check for Updates…",
                "checkForUpdates:",
                enabled=self._updater_controller.updater().canCheckForUpdates(),
            )
        quit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Quit CastMyMac", "terminate:", "q"
        )
        menu.addItem_(quit_item)

    def checkForUpdates_(self, sender) -> None:
        # CastMyMac is a menu bar app, so bring Sparkle's update window forward.
        if (
            self._updater_controller is not None
            and self._updater_controller.updater().canCheckForUpdates()
        ):
            NSApp.activateIgnoringOtherApps_(True)
            self._updater_controller.checkForUpdates_(sender)

    @staticmethod
    @objc.python_method
    def _support_url() -> NSURL | None:
        checkout = NSBundle.mainBundle().objectForInfoDictionaryKey_(
            "CastMyMacSupportURL"
        )
        if not isinstance(checkout, str) or not checkout.strip():
            return None
        url = NSURL.URLWithString_(checkout.strip())
        if url is not None and url.scheme() == "https" and url.host():
            return url
        return None

    def openSupport_(self, _sender) -> None:
        self.dismissSupportPrompt_(None)
        if (url := self._support_url()) is not None:
            if not NSWorkspace.sharedWorkspace().openURL_(url):
                self._set_status("Couldn’t open the support page")

    def dismissSupportPrompt_(self, _sender) -> None:
        if self._support_popover is not None:
            self._support_popover.close()

    def popoverDidClose_(self, _note) -> None:
        self._support_popover = None

    @objc.python_method
    def _record_successful_cast(self) -> None:
        if self._support_url() is None:
            return
        defaults = NSUserDefaults.standardUserDefaults()
        if defaults.boolForKey_(DEFAULTS_SUPPORT_PROMPT_SHOWN_KEY):
            return
        count = defaults.integerForKey_(DEFAULTS_SUCCESSFUL_CASTS_KEY)
        if count < SUPPORT_PROMPT_AFTER_CASTS:
            defaults.setInteger_forKey_(count + 1, DEFAULTS_SUCCESSFUL_CASTS_KEY)
        self._show_support_prompt()

    @objc.python_method
    def _show_support_prompt(self) -> None:
        defaults = NSUserDefaults.standardUserDefaults()
        if (
            self._menu_open
            or defaults.boolForKey_(DEFAULTS_SUPPORT_PROMPT_SHOWN_KEY)
            or defaults.integerForKey_(DEFAULTS_SUCCESSFUL_CASTS_KEY) < SUPPORT_PROMPT_AFTER_CASTS
            or self._support_url() is None
        ):
            return

        anchor = self.item.button()
        view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 330, 138))
        message = NSTextField.wrappingLabelWithString_(SUPPORT_MESSAGE)
        message.setFrame_(NSMakeRect(16, 44, 298, 78))
        view.addSubview_(message)

        coffee = NSButton.buttonWithTitle_target_action_("Buy me a coffee", self, "openSupport:")
        dismiss = NSButton.buttonWithTitle_target_action_("Dismiss", self, "dismissSupportPrompt:")
        coffee.setFrame_(NSMakeRect(186, 10, 128, 28))
        dismiss.setFrame_(NSMakeRect(100, 10, 78, 28))
        view.addSubview_(dismiss)
        view.addSubview_(coffee)

        controller = NSViewController.alloc().init()
        controller.setView_(view)
        popover = NSPopover.alloc().init()
        popover.setBehavior_(NSPopoverBehaviorTransient)
        popover.setContentViewController_(controller)
        popover.setContentSize_(view.frame().size)
        popover.setDelegate_(self)
        self._support_popover = popover
        popover.showRelativeToRect_ofView_preferredEdge_(anchor.bounds(), anchor, NSMinYEdge)
        if popover.isShown():
            defaults.setBool_forKey_(True, DEFAULTS_SUPPORT_PROMPT_SHOWN_KEY)

    @objc.python_method
    def _add_seek_bar(self, menu) -> None:
        """Draggable position slider for the media being played, if any."""
        self._seek_label = None
        info = self.caster.playback(self.selected) if self.selected else None
        if info is None or not info[2]:
            return
        pos, duration, _ = info
        self._seek_duration = duration
        view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 260, 44))
        label = NSTextField.labelWithString_(
            f"{_fmt_time(pos)} / {_fmt_time(duration)}"
        )
        label.setFrame_(NSMakeRect(16, 24, 228, 16))
        slider = NSSlider.sliderWithValue_minValue_maxValue_target_action_(
            pos, 0.0, duration, self, "seekChanged:"
        )
        slider.setFrame_(NSMakeRect(14, 4, 232, 20))
        slider.setContinuous_(True)
        view.addSubview_(label)
        view.addSubview_(slider)
        self._seek_label = label
        mi = NSMenuItem.alloc().init()
        mi.setView_(view)
        menu.addItem_(mi)

    def seekChanged_(self, sender) -> None:
        pos = sender.doubleValue()
        if self._seek_label is not None:
            self._seek_label.setStringValue_(
                f"{_fmt_time(pos)} / {_fmt_time(self._seek_duration)}"
            )
        event = NSApp.currentEvent()
        if event is not None and event.type() == NSEventTypeLeftMouseUp:
            self._watch(self.caster.seek(self.selected, pos), None)

    def selectDevice_(self, sender) -> None:
        uuid = UUID(sender.representedObject())
        if any(device[0] == uuid for device in self.caster.devices()):
            self._select(uuid)

    # --- casting actions ----------------------------------------------------

    def castClipboard_(self, _sender) -> None:
        text = self._read_pasteboard(NSPasteboard.generalPasteboard())
        if text:
            self._cast(text)
        else:
            self._set_status("Clipboard has no link or file")

    def castURLPrompt_(self, _sender) -> None:
        NSApp.activateIgnoringOtherApps_(True)
        alert = NSAlert.alloc().init()
        alert.setMessageText_(f"Cast to {self._selected_name()}")
        alert.setInformativeText_("YouTube link, audio/video URL, or file path:")
        alert.addButtonWithTitle_("Cast")
        alert.addButtonWithTitle_("Cancel")
        field = NSTextField.alloc().initWithFrame_(NSMakeRect(0, 0, 360, 24))
        field.setStringValue_(
            self._read_pasteboard(NSPasteboard.generalPasteboard()) or ""
        )
        alert.setAccessoryView_(field)
        alert.window().setInitialFirstResponder_(field)
        if alert.runModal() == NSAlertFirstButtonReturn:
            self._cast(field.stringValue())

    def castFilePrompt_(self, _sender) -> None:
        NSApp.activateIgnoringOtherApps_(True)
        panel = NSOpenPanel.openPanel()
        panel.setCanChooseDirectories_(False)
        panel.setAllowsMultipleSelection_(False)
        panel.setMessage_(f"Choose a file to cast to {self._selected_name()}")
        if panel.runModal() == NSModalResponseOK:
            self._cast(panel.URL().path())

    def pairTV_(self, _sender) -> None:
        NSApp.activateIgnoringOtherApps_(True)
        alert = NSAlert.alloc().init()
        alert.setMessageText_(f"Pair Castbar TV on {self._selected_name()}")
        alert.setInformativeText_(
            "Open Castbar TV → Settings → Pair Mac and enter the six-digit code."
        )
        alert.addButtonWithTitle_("Link")
        alert.addButtonWithTitle_("Cancel")
        field = NSTextField.alloc().initWithFrame_(NSMakeRect(0, 0, 240, 24))
        alert.setAccessoryView_(field)
        alert.window().setInitialFirstResponder_(field)
        if alert.runModal() != NSAlertFirstButtonReturn:
            return
        fut = self.caster.pair_tv(self.selected, field.stringValue())
        self._set_status("Pairing Castbar TV…")

        def done(f: Future) -> None:
            if exc := f.exception():
                self._set_status(f"Link failed: {exc or type(exc).__name__}")
            else:
                self._set_status(f"Linked {f.result()}")

        fut.add_done_callback(lambda f: AppHelper.callAfter(done, f))

    def linkSmartTube_(self, _sender) -> None:
        NSApp.activateIgnoringOtherApps_(True)
        alert = NSAlert.alloc().init()
        alert.setMessageText_(f"Link SmartTube on {self._selected_name()}")
        alert.setInformativeText_(
            "In SmartTube, open Settings → Link with TV code and enter the code. "
            "YouTube links will then play in SmartTube at full quality."
        )
        alert.addButtonWithTitle_("Link")
        alert.addButtonWithTitle_("Cancel")
        field = NSTextField.alloc().initWithFrame_(NSMakeRect(0, 0, 240, 24))
        alert.setAccessoryView_(field)
        alert.window().setInitialFirstResponder_(field)
        if alert.runModal() != NSAlertFirstButtonReturn:
            return
        fut = self.caster.link_smarttube(self.selected, field.stringValue())
        self._set_status("Linking SmartTube…")

        def done(f: Future) -> None:
            if exc := f.exception():
                self._set_status(f"Link failed: {exc or type(exc).__name__}")
            else:
                self._set_status(f"Linked {f.result()}")

        fut.add_done_callback(lambda f: AppHelper.callAfter(done, f))

    def unlinkSmartTube_(self, _sender) -> None:
        self.caster.unlink_smarttube(self.selected)
        self._set_status("SmartTube unlinked")

    def togglePlay_(self, _sender) -> None:
        self._watch(self.caster.control(self.selected, "toggle"), None)

    def stopCasting_(self, _sender) -> None:
        self._watch(self.caster.control(self.selected, "stop"), "Stopped")

    def setVolume_(self, sender) -> None:
        self._watch(self.caster.set_volume(self.selected, sender.tag() / 100), None)

    @objc.python_method
    def _cast(self, text: str) -> None:
        if self.selected is None:
            self._set_status("No cast device found yet")
            return
        self.busy = True
        name = self._selected_name()
        self._set_status(f"Casting to {name}…")
        self.item.button().setTitle_(" …")
        fut = self.caster.cast(self.selected, text)
        fut.add_done_callback(lambda f: AppHelper.callAfter(self._cast_done, f, name))

    @objc.python_method
    def _cast_done(self, fut: Future, name: str) -> None:
        self.busy = False
        self.item.button().setTitle_("")
        try:
            title = fut.result()
        except UnsupportedInput as exc:
            self._set_status(str(exc))
        except Exception as exc:  # pylint: disable=broad-except
            _LOGGER.exception("Cast failed")
            self._set_status(f"Failed: {exc or type(exc).__name__}")
        else:
            self._set_status(f"▶ {title} → {name}")
            self.item.button().setImage_(_symbol("tv.fill"))
            self._record_successful_cast()

    @objc.python_method
    def _watch(self, fut: Future, ok_status: str | None) -> None:
        def done(f: Future) -> None:
            if exc := f.exception():
                self._set_status(f"Failed: {exc or type(exc).__name__}")
            elif ok_status:
                self._set_status(ok_status)
                self.item.button().setImage_(_symbol("tv"))

        fut.add_done_callback(lambda f: AppHelper.callAfter(done, f))

    @objc.python_method
    def _set_status(self, text: str) -> None:
        self.status_text = text
        self.item.button().setToolTip_(text)

    # --- drag & drop (NSWindow delegate / NSDraggingDestination) ------------

    @staticmethod
    @objc.python_method
    def _read_pasteboard(pb) -> str | None:
        urls = pb.readObjectsForClasses_options_([NSURL], None) or []
        for url in urls:
            if url.isFileURL():
                return url.path()
            return url.absoluteString()
        text = pb.stringForType_(NSPasteboardTypeString)
        return text.strip() if text else None

    def draggingEntered_(self, sender):
        if self.selected is None or self.busy:
            return NSDragOperationNone
        self.item.button().highlight_(True)
        return NSDragOperationCopy

    def draggingUpdated_(self, sender):
        return NSDragOperationNone if self.selected is None or self.busy else NSDragOperationCopy

    def draggingExited_(self, _sender) -> None:
        self.item.button().highlight_(False)

    def prepareForDragOperation_(self, _sender) -> bool:
        return True

    def performDragOperation_(self, sender) -> bool:
        self.item.button().highlight_(False)
        text = self._read_pasteboard(sender.draggingPasteboard())
        if not text:
            return False
        self._cast(text)
        return True


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s"
    )
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    delegate = AppDelegate.alloc().init()
    app.setDelegate_(delegate)
    AppHelper.runEventLoop()

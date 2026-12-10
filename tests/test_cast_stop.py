"""Stopping Google Cast speaker playback through the app's control path."""

import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from castbar.caster import Caster
from pychromecast.config import APP_MEDIA_RECEIVER
from pychromecast.controllers.media import MediaController


class SpeakerStopTests(unittest.TestCase):
    def setUp(self):
        self.uuid = UUID(int=1)
        self.media = MediaController()
        self.media._process_media_status({
            "status": [{"mediaSessionId": 7, "playerState": "PLAYING"}],
        })
        self.cast = Mock(
            cast_type="audio",
            media_controller=self.media,
            status=SimpleNamespace(
                app_id=APP_MEDIA_RECEIVER, session_id="receiver",
                namespaces=[self.media.namespace],
            ),
        )
        with patch("castbar.caster.zeroconf.Zeroconf"), patch("castbar.caster.TVClient") as tv:
            tv.return_value.devices = {}
            self.caster = Caster(Mock())
        self.addCleanup(self.caster._pool.shutdown)
        self.enterContext(patch.object(self.caster, "_connect", return_value=self.cast))
        self.send = self.enterContext(patch.object(self.media, "send_message"))

    def test_stop_cancels_playlist_and_sends_media_stop_to_speakers(self):
        for kind in ("audio", "group"):
            with self.subTest(kind=kind):
                self.cast.cast_type = kind
                cancelled = threading.Event()
                self.caster._audio_playlists[self.uuid] = cancelled

                def confirm(command, *, callback_function, inc_session_id):
                    self.assertTrue(cancelled.is_set())
                    self.assertEqual(command, {"type": "STOP", "mediaSessionId": 7})
                    self.assertTrue(inc_session_id)
                    response = {
                        "type": "MEDIA_STATUS",
                        "status": [{"mediaSessionId": 7, "playerState": "IDLE"}],
                    }
                    self.media._process_media_status(response)
                    callback_function(True, response)

                self.send.side_effect = confirm
                self.send.reset_mock()
                self.caster.control(self.uuid, "stop").result(timeout=5)
                self.send.assert_called_once()
                self.cast.quit_app.assert_not_called()
                self.assertNotIn(self.uuid, self.caster._audio_playlists)

    def test_stop_falls_back_when_media_stop_is_rejected(self):
        self.send.side_effect = lambda command, *, callback_function, inc_session_id: (
            callback_function(True, {"type": "INVALID_REQUEST"})
        )
        self.cast.quit_app.side_effect = lambda: setattr(self.cast, "status", None)

        self.caster.control(self.uuid, "stop").result(timeout=5)

        self.cast.quit_app.assert_called_once_with()

    def test_stop_reports_when_receiver_keeps_playing(self):
        self.send.side_effect = lambda command, *, callback_function, inc_session_id: (
            callback_function(False, None)
        )

        with self.assertRaisesRegex(RuntimeError, "did not confirm"):
            self.caster.control(self.uuid, "stop").result(timeout=5)

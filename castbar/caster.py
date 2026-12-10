"""Device discovery and casting, independent of the UI."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
import logging
import json
import threading
import time
import urllib.parse
import urllib.request
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

import zeroconf

import pychromecast
from pychromecast.config import APP_MEDIA_RECEIVER
from pychromecast.discovery import CastBrowser, SimpleCastListener
from pychromecast.error import RequestFailed, RequestTimeout, UnsupportedNamespace

from .tv import TVClient
from .fileserver import FileServer
from .media import CastItem, FileItem, UrlItem, YouTubeItem, classify, youtube_audio, youtube_playlist_ids, youtube_video, UnsupportedInput, resolve_web_video
from .smarttube import PlayerState, SmartTube, load_screens, pair, save_screens

_LOGGER = logging.getLogger(__name__)

# Google Cast video devices answer on this port. Speaker groups use another.
_CAST_VIDEO_PORT = 8009


def device_kind(cast_type: str | None, port: int | None) -> str:
    """Menu type for a discovered Cast device.

    pychromecast only labels models on its list. An unknown device on the
    video port is still a TV, such as an onn. 4K Streaming Box.
    """
    if cast_type:
        return cast_type
    if port == _CAST_VIDEO_PORT:
        return "cast"
    return ""


class Caster:
    """Keeps a list of cast devices and plays things on them.

    on_devices_changed is called from a background thread whenever the device
    list changes; the UI must hop to the main thread itself.
    """

    def __init__(self, on_devices_changed: Callable[[], None]) -> None:
        self._on_devices_changed = on_devices_changed
        self._zconf = zeroconf.Zeroconf()
        self._browser = CastBrowser(
            SimpleCastListener(
                add_callback=lambda *_: self._on_devices_changed(),
                remove_callback=lambda *_: self._on_devices_changed(),
                update_callback=lambda *_: self._on_devices_changed(),
            ),
            self._zconf,
        )
        self._tv = TVClient(self._zconf, on_devices_changed)
        self._casts: dict[UUID, pychromecast.Chromecast] = {}
        self._lock = threading.Lock()
        self._playlist_lock = threading.Lock()
        self._audio_playlists: dict[UUID, threading.Event] = {}
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="cast")
        self._files: FileServer | None = None
        self._tv.refresh = lambda identity, item: self._pool.submit(self._refresh_tv, identity, item)
        self._tv_sources_path = Path.home() / "Library/Application Support/Castbar/tv-sources.json"
        try:
            self._tv_sources = json.loads(self._tv_sources_path.read_text())
        except (OSError, ValueError):
            self._tv_sources = {}
        self._screens = load_screens()  # cast uuid -> SmartTube lounge screen id
        self._lounges: dict[UUID, SmartTube] = {}
        self._on_smarttube: dict[UUID, PlayerState] = {}  # devices SmartTube is playing on

    def start(self) -> None:
        self._browser.start_discovery()

    def stop(self) -> None:
        with self._playlist_lock:
            for cancelled in self._audio_playlists.values():
                cancelled.set()
            self._audio_playlists.clear()
        self._browser.stop_discovery()
        for cast in self._casts.values():
            cast.disconnect(timeout=1)
        self._tv.close()
        self._zconf.close()

    def devices(self) -> list[tuple[UUID, str, str]]:
        """(uuid, friendly name, cast type) sorted by name."""
        out = [
            (uuid, info.friendly_name or str(uuid), device_kind(info.cast_type, info.port))
            for uuid, info in list(self._browser.devices.items())
            if info.services  # CastBrowser retains records after their last service disappears.
        ]
        out.extend((identity, "Castbar TV", "castbar") for identity in list(self._tv.devices))
        return sorted(out, key=lambda d: d[1].lower())

    def _connect(self, uuid: UUID) -> pychromecast.Chromecast:
        with self._lock:
            info = self._browser.devices.get(uuid)
            if info is None or not info.services:
                raise RuntimeError("Cast device is offline")
            cast = self._casts.get(uuid)
            if cast is None or cast.socket_client.stop.is_set():
                cast = pychromecast.get_chromecast_from_cast_info(
                    info, self._zconf, tries=2, timeout=10
                )
                self._casts[uuid] = cast
        cast.wait(timeout=15)
        return cast

    # --- public async operations -------------------------------------------

    def cast(self, uuid: UUID, text: str) -> Future[str]:
        """Classify text (link/path) and play it. Result is the title."""
        self._cancel_audio_playlist(uuid)
        return self._pool.submit(self._cast_sync, uuid, text)

    def pair_tv(self, uuid: UUID, code: str) -> Future[str]:
        return self._pool.submit(self._tv.pair, uuid, code)

    def has_smarttube(self, uuid: UUID) -> bool:
        return uuid in self._screens

    def link_smarttube(self, uuid: UUID, code: str) -> Future[str]:
        """Pair the device's SmartTube using its "Link with TV code". Result is
        the screen name."""
        return self._pool.submit(self._link_smarttube_sync, uuid, code)

    def unlink_smarttube(self, uuid: UUID) -> None:
        self._screens.pop(uuid, None)
        self._lounges.pop(uuid, None)
        save_screens(self._screens)

    def _link_smarttube_sync(self, uuid: UUID, code: str) -> str:
        screen_id, name = pair(code)
        self._screens[uuid] = screen_id
        self._lounges.pop(uuid, None)
        save_screens(self._screens)
        return name

    def control(self, uuid: UUID, action: str) -> Future[None]:
        if action == "stop":
            self._cancel_audio_playlist(uuid)
        return self._pool.submit(self._control_sync, uuid, action)

    def set_volume(self, uuid: UUID, level: float) -> Future[None]:
        if uuid in self._tv.devices:
            return self._pool.submit(self._tv.request, uuid, "control", {"action": "volume", "volume": level})
        return self._pool.submit(lambda: self._connect(uuid).set_volume(level))

    def playback(self, uuid: UUID) -> tuple[float, float, bool] | None:
        """(position, duration, can_seek) of the current media, from the cached
        status. Never blocks, so it is safe on the UI thread."""
        if uuid in self._tv.devices:
            status = self._tv.status.get(uuid, {})
            return (status.get("position", 0) / 1000, status.get("duration", 0) / 1000, status.get("seekable", False)) if status else None
        if player := self._on_smarttube.get(uuid):
            now = player.now()
            return (*now, True) if now else None
        cast = self._casts.get(uuid)
        if cast is None or uuid in self._on_smarttube:
            return None
        status = cast.media_controller.status
        if status is None or not status.duration:
            return None
        pos = status.adjusted_current_time or 0.0
        return min(pos, status.duration), status.duration, status.supports_seek

    def seek(self, uuid: UUID, position: float) -> Future[None]:
        return self._pool.submit(self._seek_sync, uuid, position)

    # --- workers ------------------------------------------------------------

    def _cast_sync(self, uuid: UUID, text: str) -> str:
        try:
            item: CastItem = classify(text)
        except UnsupportedInput:
            if uuid not in self._tv.devices:
                raise
            item = resolve_web_video(text)
        if uuid in self._tv.devices:
            if isinstance(item, YouTubeItem):
                raise RuntimeError("Select your linked SmartTube device for YouTube")
            source = text
            if isinstance(item, FileItem):
                if self._files is None:
                    self._files = FileServer()
                url = self._files.url_for(item.path, item.content_type, self._tv.devices[uuid]["host"])
                kind = "local"
            else:
                url = item.url
                kind = "online"
            identity = str(uuid5(NAMESPACE_URL, source))
            self._tv_sources[identity] = source
            self._tv_sources_path.parent.mkdir(parents=True, exist_ok=True)
            import os
            fd = os.open(self._tv_sources_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump(self._tv_sources, stream)
            self._tv.request(uuid, "load", {"id": identity, "url": url, "title": item.title, "mime": item.content_type, "source": kind, "originalPage": item.original_page if isinstance(item, UrlItem) else "", "headers": item.headers if isinstance(item, UrlItem) else {}})
            return item.title
        if isinstance(item, YouTubeItem) and item.video_id and uuid in self._screens:
            return self._play_smarttube(uuid, item)
        if player := self._on_smarttube.pop(uuid, None):
            player.stop()
        cast = self._connect(uuid)
        _LOGGER.info("Casting %s to %s", item, cast.name)

        if isinstance(item, YouTubeItem):
            if cast.cast_info.cast_type in ("audio", "group"):
                # Speakers and groups have no video, so play just the audio.
                if item.playlist_id:
                    return self._start_audio_playlist(uuid, cast, item)
                item = youtube_audio(item)
            else:
                # No SmartTube linked: play on the Default Media Receiver instead
                # of the YouTube app, which would show ads.
                if not item.video_id:
                    raise UnsupportedInput("Choose a video from the playlist to cast to this TV")
                return self._play_first_working(cast, youtube_video(item))

        if isinstance(item, FileItem):
            if self._files is None:
                self._files = FileServer()
            url = self._files.url_for(item.path, item.content_type, cast.cast_info.host)
            item = UrlItem(url, item.content_type, item.title)

        return self._play_first_working(cast, [item])

    def _cancel_audio_playlist(self, uuid: UUID) -> None:
        with self._playlist_lock:
            if cancelled := self._audio_playlists.pop(uuid, None):
                cancelled.set()

    def _start_audio_playlist(
        self, uuid: UUID, cast: pychromecast.Chromecast, item: YouTubeItem
    ) -> str:
        cancelled = threading.Event()
        with self._playlist_lock:
            self._audio_playlists[uuid] = cancelled
        try:
            ids = iter(youtube_playlist_ids(item))
            first = self._next_playlist_audio(ids, cancelled)
            if first is None:
                raise UnsupportedInput("No playable audio found in this YouTube playlist")
            if cast.app_id != APP_MEDIA_RECEIVER and not cancelled.is_set():
                cast.start_app(APP_MEDIA_RECEIVER)
            marker = self._load_playlist_audio(cast, first, cancelled)
            if marker is None:
                raise UnsupportedInput("Playlist playback was cancelled")
            threading.Thread(
                target=self._continue_audio_playlist,
                args=(uuid, cast, ids, marker, first.url, cancelled),
                name="cast-playlist",
                daemon=True,
            ).start()
            return first.title
        except Exception:
            self._forget_audio_playlist(uuid, cancelled)
            raise

    @staticmethod
    def _next_playlist_audio(
        ids: Iterator[str], cancelled: threading.Event
    ) -> UrlItem | None:
        from yt_dlp.utils import DownloadError

        for video_id in ids:
            if cancelled.is_set():
                break
            try:
                return youtube_audio(YouTubeItem(video_id))
            except DownloadError:
                _LOGGER.warning("Skipping unavailable playlist video %s", video_id)
        return None

    def _load_playlist_audio(
        self, cast: pychromecast.Chromecast, track: UrlItem, cancelled: threading.Event,
        previous_track: tuple[str, str] | None = None,
    ) -> str | None:
        with self._playlist_lock:
            mc = cast.media_controller
            if cancelled.is_set() or (
                previous_track is not None and (
                    cast.app_id != APP_MEDIA_RECEIVER
                    or (mc.status.media_custom_data or {}).get("castMyMacTrack") != previous_track[0]
                    or mc.status.content_id != previous_track[1]
                    or not mc.status.player_is_idle
                )
            ):
                return None
            marker = uuid4().hex
            mc.play_media(
                track.url, track.content_type, title=track.title, stream_type="BUFFERED",
                media_info={"customData": {"castMyMacTrack": marker}},
            )
            return marker

    def _continue_audio_playlist(
        self, uuid: UUID, cast: pychromecast.Chromecast, ids: Iterator[str],
        marker: str, url: str, cancelled: threading.Event,
    ) -> None:
        try:
            mc = cast.media_controller
            while not cancelled.is_set():
                deadline = time.monotonic() + 20
                seen = False
                while not cancelled.wait(0.25):
                    status = mc.status
                    if (
                        cast.app_id == APP_MEDIA_RECEIVER
                        and status.content_id == url
                        and (status.media_custom_data or {}).get("castMyMacTrack") == marker
                    ):
                        seen = True
                        if status.player_is_idle:
                            if status.idle_reason not in ("FINISHED", "ERROR"):
                                return
                            break
                    elif seen or time.monotonic() >= deadline:
                        return
                if next_track := self._next_playlist_audio(ids, cancelled):
                    next_marker = self._load_playlist_audio(cast, next_track, cancelled, (marker, url))
                    if next_marker is not None:
                        marker, url = next_marker, next_track.url
                        continue
                return
        except Exception:
            _LOGGER.exception("Could not continue YouTube audio playlist")
        finally:
            self._forget_audio_playlist(uuid, cancelled)

    def _forget_audio_playlist(self, uuid: UUID, cancelled: threading.Event) -> None:
        with self._playlist_lock:
            if self._audio_playlists.get(uuid) is cancelled:
                del self._audio_playlists[uuid]

    def _refresh_tv(self, uuid: UUID, item: dict) -> None:
        source = self._tv_sources.get(item.get("id")) or item.get("originalPage")
        if not source:
            return
        try:
            self._cast_sync(uuid, source)
            self._tv.request(uuid, "control", {"action": "seek", "position": item.get("position", 0)})
        except Exception:
            _LOGGER.warning("Could not resend TV video; send it again manually")

    def _play_smarttube(self, uuid: UUID, item: YouTubeItem) -> str:
        """SmartTube streams YouTube itself (full quality, no ads); just send the id."""
        lounge = self._lounges.get(uuid)
        if lounge is None:
            lounge = self._lounges[uuid] = SmartTube(self._screens[uuid])
        lounge.play_video(item.video_id, item.playlist_id or "")
        if uuid not in self._on_smarttube:
            self._on_smarttube[uuid] = PlayerState(self._screens[uuid])
        return _youtube_title(item)

    @staticmethod
    def _play_first_working(cast: pychromecast.Chromecast, items: list[UrlItem]) -> str:
        """Load each candidate until the receiver accepts one."""
        mc = cast.media_controller
        if cast.app_id != APP_MEDIA_RECEIVER:
            # Otherwise the load goes to whatever app is running (e.g. YouTube,
            # which supports the media namespace too) instead of the plain player.
            cast.start_app(APP_MEDIA_RECEIVER)
        for i, item in enumerate(items):
            mc.play_media(
                item.url,
                item.content_type,
                title=item.title,
                stream_type="BUFFERED",
            )
            mc.block_until_active(timeout=20)
            if i == len(items) - 1:
                break
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                status = mc.status
                if status.player_is_playing or status.player_is_paused:
                    return item.title
                if status.player_is_idle and status.idle_reason == "ERROR":
                    _LOGGER.warning("Receiver rejected %s, trying next", item.content_type)
                    break
                time.sleep(0.3)
            else:
                return item.title
        return items[-1].title

    def _seek_sync(self, uuid: UUID, position: float) -> None:
        if uuid in self._tv.devices:
            self._tv.request(uuid, "control", {"action": "seek", "position": int(position * 1000)})
            return
        if uuid in self._on_smarttube:
            self._lounges[uuid].command("seekTo", newTime=str(int(position)))
            return
        mc = self._connect(uuid).media_controller
        was_paused = mc.status.player_is_paused
        mc.seek(position)  # resumes playback
        if was_paused:
            mc.pause()

    def _control_sync(self, uuid: UUID, action: str) -> None:
        if uuid in self._tv.devices:
            self._tv.request(uuid, "control", {"action": action})
            return
        if uuid in self._on_smarttube:
            lounge = self._lounges[uuid]
            if action == "toggle":
                lounge.command("pause" if self._on_smarttube[uuid].playing else "play")
            elif action == "stop":
                lounge.command("stopVideo")
                self._on_smarttube.pop(uuid).stop()
            return
        cast = self._connect(uuid)
        mc = cast.media_controller
        if action == "toggle":
            if mc.status.player_is_playing:
                mc.pause()
            else:
                mc.play()
        elif action == "stop":
            if cast.cast_type in ("audio", "group"):
                self._stop_speaker(cast)
            else:
                cast.quit_app()

    @staticmethod
    def _stop_speaker(cast: pychromecast.Chromecast) -> None:
        receiver = cast.status
        if receiver is None or receiver.app_id is None:
            return

        mc = cast.media_controller
        if mc.namespace in receiver.namespaces:
            if mc.status.media_session_id is None:
                mc.block_until_active(timeout=2)
            if mc.status.media_session_id is not None:
                last_update = mc.status.last_updated
                try:
                    mc.stop(timeout=3)
                except (RequestFailed, RequestTimeout, UnsupportedNamespace):
                    _LOGGER.debug("Speaker did not confirm media stop", exc_info=True)
                else:
                    if mc.status.player_is_idle and mc.status.last_updated != last_update:
                        return

        # Fall back to closing the receiver if there is no confirmed media stop.
        session = (receiver.app_id, receiver.session_id)
        current = cast.status
        if current is None or (current.app_id, current.session_id) != session:
            return
        cast.quit_app()
        current = cast.status
        if current and (current.app_id, current.session_id) == session:
            raise RuntimeError("The speaker did not confirm that playback stopped")


def _youtube_title(item: YouTubeItem) -> str:
    """The video's title from YouTube's oEmbed endpoint, or a placeholder."""
    url = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(
        f"https://www.youtube.com/watch?v={item.video_id}"
    )
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return str(json.load(resp)["title"])
    except Exception:  # pylint: disable=broad-except
        return item.title

"""Play YouTube on SmartTube through the YouTube lounge ("Link with TV code") API.

SmartTube plays YouTube's adaptive streams itself (up to 4K, no ads), so the Mac
only sends the video id. Each pairing is a permanent lounge screen id, stored per
cast device.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from uuid import UUID

from casttube import YouTubeSession
from casttube.YouTubeSession import (
    ACTION,
    BIND_DATA,
    BIND_URL,
    COUNT,
    CVER,
    GSESSION_ID_REGEX,
    GSESSIONID,
    LOUNGE_ID_HEADER,
    RID,
    SID,
    SID_REGEX,
    VER,
)
import requests

_LOGGER = logging.getLogger(__name__)
_EVENT_ID = re.compile(r"\[(\d+),\[")
_PLAYER_EVENT = re.compile(r'"(?:nowPlaying|onStateChange)",(\{[^{}]*\})')
PLAYING, PAUSED = "1", "2"  # lounge player states (also -1 unstarted, 0 ended, 3 buffering)

PAIRING_URL = "https://www.youtube.com/api/lounge/pairing/get_screen"
STORE = os.path.expanduser("~/Library/Application Support/Castbar/smarttube.json")


def load_screens() -> dict[UUID, str]:
    """Cast device uuid -> lounge screen id."""
    try:
        with open(STORE, encoding="utf-8") as f:
            return {UUID(k): v for k, v in json.load(f).items()}
    except (OSError, ValueError):
        return {}


def save_screens(screens: dict[UUID, str]) -> None:
    os.makedirs(os.path.dirname(STORE), exist_ok=True)
    with open(STORE, "w", encoding="utf-8") as f:
        json.dump({str(k): v for k, v in screens.items()}, f, indent=2)


def pair(code: str) -> tuple[str, str]:
    """Exchange a "Link with TV code" for (screen id, screen name)."""
    code = "".join(c for c in code if c.isdigit())
    resp = requests.post(PAIRING_URL, data={"pairing_code": code}, timeout=10)
    if resp.status_code != 200:
        raise ValueError("SmartTube didn't accept that code")
    screen = resp.json()["screen"]
    return screen["screenId"], screen.get("name") or "SmartTube"


class SmartTube(YouTubeSession):  # type: ignore[misc]
    """casttube session plus the plain playback commands it lacks.

    Each remote needs its own device id: SmartTube only reports to the most
    recently bound session for an id, so a listener sharing casttube's fixed id
    goes silent as soon as a command rebinds.
    """

    def __init__(self, screen_id: str, device_id: str = BIND_DATA["id"]) -> None:
        super().__init__(screen_id)
        self._bind_data = dict(BIND_DATA, id=device_id, name="CastMyMac")

    def _bind(self) -> None:
        """casttube's _bind, with this session's device id."""
        self._rid = 0
        self._req_count = 0
        response = self._do_post(
            BIND_URL,
            data=self._bind_data,
            headers={LOUNGE_ID_HEADER: self._lounge_token},
            params={RID: self._rid, VER: 8, CVER: 1},
        )
        content = str(response.content)
        sid = re.search(SID_REGEX, content)
        gsessionid = re.search(GSESSION_ID_REGEX, content)
        if sid is None or gsessionid is None:
            raise ConnectionError("SmartTube lounge bind failed")
        self._sid = sid.group(1)
        self._gsession_id = gsessionid.group(1)

    def command(self, action: str, **args: str) -> None:
        """Send a lounge command such as "play", "pause", "stopVideo", or
        "seekTo" with newTime="<seconds>"."""
        if not self.in_session:
            self._start_session()
        else:
            self._bind()  # sessions go stale after ~30 s; casttube rebinds too
        data = self._format_session_params(
            {ACTION: action, COUNT: 1, **{f"_{k}": v for k, v in args.items()}}
        )
        params = {SID: self._sid, GSESSIONID: self._gsession_id, RID: self._rid, VER: 8, CVER: 1}
        self._do_post(
            BIND_URL,
            data=data,
            headers={LOUNGE_ID_HEADER: self._lounge_token},
            session_request=True,
            params=params,
        )


class PlayerState:
    """Follows what SmartTube reports (position, duration, play state) over the
    lounge's long-poll channel, on its own session and daemon thread, so the UI
    can read it without blocking."""

    def __init__(self, screen_id: str) -> None:
        self._session = SmartTube(screen_id, device_id="castbarstate0000000000000")
        self.position = 0.0
        self.duration = 0.0
        self.state = ""
        self._at = 0.0  # monotonic time of the last report
        self._stopped = threading.Event()
        threading.Thread(target=self._run, name="smarttube-state", daemon=True).start()

    @property
    def playing(self) -> bool:
        return self.state == PLAYING

    def now(self) -> tuple[float, float] | None:
        """(position, duration), extrapolated while playing; None before any report."""
        if not self.duration:
            return None
        pos = self.position
        if self.playing:
            pos += time.monotonic() - self._at
        return min(pos, self.duration), self.duration

    def stop(self) -> None:
        self._stopped.set()

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                self._poll()
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug("SmartTube state channel dropped", exc_info=True)
                self._stopped.wait(2)

    def _poll(self) -> None:
        sess = self._session
        sess._start_session()  # pylint: disable=protected-access
        aid = 0
        while not self._stopped.is_set():
            params = {
                "SID": sess._sid,  # pylint: disable=protected-access
                "gsessionid": sess._gsession_id,  # pylint: disable=protected-access
                "RID": "rpc", "VER": 8, "CVER": 1, "TYPE": "xmlhttp", "CI": 0, "AID": aid,
            }
            headers = {LOUNGE_ID_HEADER: sess._lounge_token}  # pylint: disable=protected-access
            with requests.get(BIND_URL, params=params, headers=headers, stream=True, timeout=(5, 60)) as resp:
                if resp.status_code != 200:
                    raise ConnectionError(f"bind {resp.status_code}")
                for chunk in resp.iter_content(chunk_size=None, decode_unicode=True):
                    if self._stopped.is_set():
                        return
                    for eid in _EVENT_ID.findall(chunk):
                        aid = max(aid, int(eid))
                    for raw in _PLAYER_EVENT.findall(chunk):
                        self._update(json.loads(raw))

    def _update(self, ev: dict[str, str]) -> None:
        if "currentTime" in ev:
            self.position = float(ev["currentTime"])
            self._at = time.monotonic()
        if ev.get("duration"):
            self.duration = float(ev["duration"])
        if "state" in ev:
            self.state = ev["state"]

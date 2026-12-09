"""Turn dropped / pasted input into something castable."""

from __future__ import annotations

from dataclasses import dataclass, field
import mimetypes
import os
from urllib.parse import parse_qs, unquote, urlencode, urlparse
import urllib.request

# Formats the Default Media Receiver can play natively.
SUPPORTED_EXTENSIONS = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/mp4",  # usually H.264 inside; plays if codecs are compatible
    ".webm": "video/webm",
    ".mkv": "video/webm",  # works only for VP8/VP9 + Opus/Vorbis content
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".m3u8": "application/x-mpegURL",
    ".mpd": "application/dash+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


@dataclass
class YouTubeItem:
    video_id: str
    playlist_id: str | None = None

    @property
    def title(self) -> str:
        return f"YouTube {self.video_id}"


@dataclass
class UrlItem:
    url: str
    content_type: str
    title: str
    original_page: str = ""
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class FileItem:
    path: str
    content_type: str

    @property
    def title(self) -> str:
        return os.path.basename(self.path)


CastItem = YouTubeItem | UrlItem | FileItem


class UnsupportedInput(Exception):
    """Raised when the input can't be cast."""


def parse_youtube(url: str) -> YouTubeItem | None:
    """Return a YouTubeItem if url is a YouTube link."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    query = parse_qs(parsed.query)
    playlist = query.get("list", [None])[0]

    if host == "youtu.be":
        video_id = parsed.path.lstrip("/").split("/")[0]
    elif host in ("youtube.com", "music.youtube.com", "youtube-nocookie.com"):
        parts = [p for p in parsed.path.split("/") if p]
        if parts[:1] == ["watch"]:
            video_id = query.get("v", [""])[0]
        elif parts == ["playlist"] and playlist:
            video_id = ""
        elif parts and parts[0] in ("shorts", "embed", "live", "v") and len(parts) > 1:
            video_id = parts[1]
        else:
            return None
    else:
        return None

    return YouTubeItem(video_id, playlist) if video_id or playlist else None


def youtube_playlist_ids(item: YouTubeItem) -> list[str]:
    """Read the playlist order without resolving its expiring media URLs."""
    import yt_dlp

    url = "https://www.youtube.com/playlist?" + urlencode({"list": item.playlist_id})
    options = {"extract_flat": True, "quiet": True, "ignoreerrors": True, "socket_timeout": 15}
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=False)
        ids = [
            entry["id"]
            for entry in (info or {}).get("entries", [])
            if entry and entry.get("id")
        ]
    if item.video_id:
        # An unlisted or unavailable playlist should still play the linked video.
        return ids[ids.index(item.video_id):] if item.video_id in ids else [item.video_id]
    if not ids:
        raise UnsupportedInput("No playable videos found in this YouTube playlist")
    return ids


def youtube_audio(item: YouTubeItem) -> UrlItem:
    """Resolve a YouTube video to a direct audio stream URL. Does network I/O."""
    import yt_dlp  # pylint: disable=import-outside-toplevel

    opts = {"format": "bestaudio[ext=m4a]/bestaudio", "quiet": True, "noplaylist": True, "socket_timeout": 15}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(
            f"https://www.youtube.com/watch?v={item.video_id}", download=False
        )
    ctype = "audio/mp4" if info.get("ext") == "m4a" else "audio/webm"
    return UrlItem(info["url"], ctype, info.get("title") or item.title)


def youtube_video(item: YouTubeItem) -> list[UrlItem]:
    """Resolve a YouTube video to direct streams the Default Media Receiver can
    play, best first, so no YouTube app (and no ads) is involved.

    The HLS manifest is adaptive up to 1080p; the muxed 360p MP4 is the fallback
    because YouTube no longer offers a higher-quality muxed file. Does network I/O.
    """
    import yt_dlp  # pylint: disable=import-outside-toplevel

    # remote_components lets yt-dlp fetch its JS challenge solver (needs deno/node)
    opts = {"quiet": True, "noplaylist": True, "remote_components": ["ejs:github"]}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(
            f"https://www.youtube.com/watch?v={item.video_id}", download=False
        )
    title = info.get("title") or item.title
    out: list[UrlItem] = []
    hls = [
        f
        for f in info["formats"]
        if f.get("manifest_url") and f.get("vcodec", "").startswith("avc1")
    ]
    if hls:
        out.append(UrlItem(hls[0]["manifest_url"], "application/x-mpegURL", title))
    mp4 = [
        f
        for f in info["formats"]
        if f.get("protocol") == "https"
        and f.get("ext") == "mp4"
        and f.get("vcodec", "none") != "none"
        and f.get("acodec", "none") != "none"
    ]
    if mp4:
        best = max(mp4, key=lambda f: f.get("height") or 0)
        out.append(UrlItem(best["url"], "video/mp4", title))
    if not out:
        raise UnsupportedInput("No playable YouTube stream found")
    return out


def _guess_type(name: str) -> str | None:
    ext = os.path.splitext(name.lower())[1]
    if ext in SUPPORTED_EXTENSIONS:
        return SUPPORTED_EXTENSIONS[ext]
    guessed, _ = mimetypes.guess_type(name)
    if guessed and guessed.split("/")[0] in ("audio", "video", "image"):
        return guessed
    return None


def _probe_content_type(url: str) -> str | None:
    """Ask the server what the URL is."""
    req = urllib.request.Request(
        url, method="HEAD", headers={"User-Agent": "Mozilla/5.0 castbar"}
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            ctype = resp.headers.get_content_type()
    except Exception:
        return None
    if ctype.split("/")[0] in ("audio", "video", "image") or ctype in (
        "application/x-mpegurl",
        "application/vnd.apple.mpegurl",
        "application/dash+xml",
    ):
        return ctype
    return None


def classify(text: str) -> CastItem:
    """Classify a pasted string, URL, or file path. May do network I/O."""
    text = text.strip()
    if not text:
        raise UnsupportedInput("Nothing to cast")

    if text.startswith("file://"):
        text = unquote(urlparse(text).path)

    if os.path.isfile(os.path.expanduser(text)):
        path = os.path.abspath(os.path.expanduser(text))
        ctype = _guess_type(path)
        if not ctype:
            raise UnsupportedInput(f"Unsupported file type: {os.path.basename(path)}")
        return FileItem(path, ctype)

    if not text.startswith(("http://", "https://")):
        raise UnsupportedInput("Not a link or file")

    if yt := parse_youtube(text):
        return yt

    path = urlparse(text).path
    ctype = _guess_type(path) or _probe_content_type(text)
    if not ctype:
        raise UnsupportedInput("Link doesn't look like audio, video or an image")
    title = unquote(os.path.basename(path)) or urlparse(text).hostname or text
    return UrlItem(text, ctype, title)


def resolve_web_video(url: str) -> UrlItem:
    """Resolve a website to a single playable stream without transcoding."""
    import yt_dlp

    if urlparse(url).scheme not in ("https", "http"):
        raise UnsupportedInput("Not a video link")
    with yt_dlp.YoutubeDL({"quiet": True, "noplaylist": True, "format": "best[vcodec!=none][acodec!=none]/best", "socket_timeout": 15}) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info or not info.get("url"):
        raise UnsupportedInput("No direct video stream found. Paste a video URL instead.")
    mime = "application/x-mpegURL" if "m3u8" in info.get("protocol", "") else "video/" + info.get("ext", "mp4")
    return UrlItem(info["url"], mime, info.get("title") or "Web video", info.get("webpage_url") or url, info.get("http_headers") or {})

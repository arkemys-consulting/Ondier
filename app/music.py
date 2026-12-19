"""Public YouTube Music catalogue. No user login data is sent to Ondier."""
import re
import threading
import unicodedata
from urllib.parse import urlsplit

from requests import Session, RequestException
from ytmusicapi import YTMusic

import podcast_streams
import podcast_videos

IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{2,160}")
SLOTS = threading.BoundedSemaphore(4)
IMAGE_SLOTS = threading.BoundedSemaphore(8)
IMAGE_LIMIT = 4_000_000
IMAGE_HOST = re.compile(r"(?:i[0-9]?\.ytimg\.com|(?:lh[0-9]+|yt[0-9]+)\.(?:googleusercontent\.com|ggpht\.com))")


def cover(url):
    # The native client can reach Ondier even when the image CDNs are unreachable.
    parts = urlsplit(url)
    if len(url) > 4096 or parts.scheme != "https" or not IMAGE_HOST.fullmatch(parts.netloc):
        return 400, b"", "text/plain"
    if not IMAGE_SLOTS.acquire(timeout=4):
        return 503, b"", "text/plain"
    try:
        with Session() as session, session.get(url, timeout=(3, 5), allow_redirects=False, stream=True) as response:
            mime = response.headers.get("Content-Type", "").partition(";")[0]
            if response.status_code == 200 and mime in ("image/jpeg", "image/png", "image/webp", "image/avif"):
                body = bytearray()
                for chunk in response.iter_content(65536):
                    body.extend(chunk)
                    if len(body) > IMAGE_LIMIT:
                        break
                if 0 < len(body) <= IMAGE_LIMIT:
                    return 200, body, mime
    except RequestException:
        pass
    finally:
        IMAGE_SLOTS.release()
    return 502, b"", "text/plain"


class CatalogueSession(Session):
    """Allow only the Music catalogue, including on redirects. No ad hosts or ad endpoints."""
    def send(self, request, **kwargs):
        url = urlsplit(request.url)
        if (url.scheme != "https" or url.netloc != "music.youtube.com"
                or url.path not in {"/", "/youtubei/v1/browse", "/youtubei/v1/search", "/youtubei/v1/next"}):
            raise RequestException("Not a YouTube Music catalogue request")
        kwargs["timeout"] = (4, 12)
        return super().send(request, **kwargs)


def artwork(row):
    for image in reversed(row.get("thumbnails") or row.get("thumbnail") or []):
        url = image.get("url") or ""
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.netloc.endswith((".ytimg.com", ".googleusercontent.com", ".ggpht.com")):
            return url


def byline(row):
    artists = ", ".join(a["name"] for a in row.get("artists") or [] if a.get("name"))
    author = row.get("author") or ""
    if isinstance(author, dict):
        author = author.get("name")
    return artists or (author if isinstance(author, str) else "") or row.get("year") or ""


def item(row):
    # Only emit catalogue items. Never pass through ad renderers, promo links or player responses.
    kind = row.get("resultType")
    if row.get("isAvailable") is False or row.get("isAd") or row.get("adId") or row.get("isSponsored"):
        return
    title = row.get("title") or row.get("artist")
    # Top artist cards carry their browse target inside artists, unlike regular rows.
    if kind == "artist" and not row.get("browseId") and not row.get("channelId"):
        credits = row.get("artists") or []
        if len(credits) == 1 and isinstance(credits[0], dict):
            title = credits[0].get("name") or title
            row = dict(row, browseId=credits[0].get("id"))
    if not title or kind not in (None, "song", "video", "album", "artist", "playlist"):
        return
    identifier = row.get("browseId") or row.get("channelId") or ""
    if row.get("videoId"):
        identifier = row["videoId"]
        if not podcast_videos.VIDEO_ID.fullmatch(identifier):
            return
        kind = "video" if kind == "video" or row.get("videoType") == "MUSIC_VIDEO_TYPE_OMV" else "song"
    elif kind == "album" or identifier.startswith("MPRE"):
        kind = "album"
    elif kind == "artist" or identifier.startswith("UC"):
        kind = "artist"
    else:
        kind = "playlist"
        identifier = row.get("playlistId") or identifier.removeprefix("VL")
    if IDENTIFIER.fullmatch(identifier):
        result = dict(id=identifier, kind=kind, title=title, subtitle=str(byline(row)),
                      image=artwork(row), duration=row.get("duration") or row.get("length") or "")
        if kind in ("song", "video"):
            artist = next((a.get("id") for a in row.get("artists") or [] if a.get("id")), None)
            album = row.get("album")
            if isinstance(artist, str) and IDENTIFIER.fullmatch(artist):
                result["artistID"] = artist
            # Each name leads to its own page. artistID alone only reaches the first one.
            credits = [dict(name=a["name"], id=a["id"]) if isinstance(a.get("id"), str) and IDENTIFIER.fullmatch(a["id"])
                       else dict(name=a["name"]) for a in row.get("artists") or [] if a.get("name")]
            if credits:
                result["artists"] = credits
            if isinstance(album, dict) and IDENTIFIER.fullmatch(album.get("id") or ""):
                result.update(albumID=album["id"], albumTitle=album.get("name") or "Album")
        return result


def shelf(title, rows, more=None):
    result = {"title": title, "items": [value for row in rows if (value := item(row))]}
    if more:
        result["more"] = more
    return result


SEARCH_SHELVES = (("song", "Songs"), ("video", "Videos"), ("album", "Albums"),
                  ("artist", "Artists"), ("playlist", "Playlists"))
SECTION_LIMIT = 200
ALBUM_PARAMS = re.compile(r"[A-Za-z0-9_%=-]{1,200}")


def plain(text):
    folded = unicodedata.normalize("NFKD", text.casefold().replace("’", "'"))
    return "".join(c for c in folded if not unicodedata.combining(c))


OTHER_PERFORMER = re.compile(
    r"\b(?:hommages?|tribute|covers?|covered|reprises?|karaoke|type beat|lyrics? reaction|reaction|reagit|tuto(?:riel)?|"
    r"tutorial|lesson|lecon|cours|plays?|joue|chante(?:nt)?|sings?|in the style of|facon|inspired by|"
    r"playlists?|instrumental|facile|easy|piano version|greatest hits|best songs|meilleure?s? (?:chansons|succes|titres))\b")


def names_artist(title, name, channel=""):
    """The upload presents the artist as its performer, whatever channel published it."""
    title, name = plain(title), plain(name).strip()
    if not name or OTHER_PERFORMER.search(title.replace(name, " ")) or OTHER_PERFORMER.search(plain(channel)):
        return False
    credit = rf"(?<!\w){re.escape(name)}(?!\w)"
    if re.search(rf"\b(?:feat|ft)\b\.?[^)\]]*{credit}", title):
        return True
    # Inside brackets, a name is usually the writer of a song performed by someone else.
    title = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title)
    parts = [part.strip() for part in re.split(r"\s[-–—]+\s?|\s?[-–—]+\s|\s*[|:\"“”«»]\s*", title) if part.strip()]
    if " " not in name:
        # An ordinary word may be a title: Bach - Air. Only trust it in first place.
        return len(parts) > 1 and re.match(rf"{credit}\s*(?:$|[,&]|et\b|and\b|x\b)", parts[0]) is not None
    if re.match(rf"\W*{credit}", title) or re.search(rf"\bpar\s+{credit}", title):
        return True
    return len(parts) > 1 and any(re.search(credit, part) for part in parts[:2])


def artist_section(group, key="", channel="", name=""):
    """Address of the whole shelf, when the artist page shows only its beginning."""
    target, params = group.get("browseId") or "", group.get("params") or ""
    if key in ("songs", "videos") and group.get("results") and IDENTIFIER.fullmatch(channel) and 1 <= len(name.strip()) <= 200:
        # YouTube's own list holds official releases only. Search knows the rest.
        listed = target[2:] if target.startswith("VL") and IDENTIFIER.fullmatch(target) else ""
        return f"artist:{key}:{channel}:{listed}:{name}"
    if target.startswith("VL") and IDENTIFIER.fullmatch(target):
        return "playlist:" + target[2:]
    if target.startswith("MPAD") and IDENTIFIER.fullmatch(target) and ALBUM_PARAMS.fullmatch(params):
        return f"albums:{target}:{params}"


def section_query(value):
    """Split an address written by shelf(). None for anything else."""
    kind, _, rest = value.partition(":")
    name, _, detail = rest.partition(":")
    if kind == "search" and name in (label.lower() for _, label in SEARCH_SHELVES) and 1 <= len(detail.strip()) <= 200:
        return kind, name, detail
    if kind == "albums" and name.startswith("MPAD") and IDENTIFIER.fullmatch(name) and ALBUM_PARAMS.fullmatch(detail):
        return kind, name, detail
    if kind == "playlist" and IDENTIFIER.fullmatch(rest):
        return kind, rest, ""
    if kind == "artist" and name in ("songs", "videos") and detail.count(":") >= 2:
        channel, listed, artist = detail.split(":", 2)
        if (IDENTIFIER.fullmatch(channel) and (not listed or IDENTIFIER.fullmatch(listed))
                and 1 <= len(artist.strip()) <= 200):
            return kind, name, (channel, listed, artist)


def section(client, value):
    kind, name, detail = section_query(value)
    more = None
    if kind == "artist":
        channel, listed, artist = detail
        if listed:
            # The quick list first. Its continuation is the slower search.
            rows = client.get_playlist(listed, limit=1000)["tracks"]
            more = f"artist:{name}:{channel}::{artist}"
        else:
            rows = [row for row in client.search(artist, filter=name, limit=SECTION_LIMIT * 2)
                    if row.get("resultType") == name[:-1]
                    and (any(a.get("id") == channel for a in row.get("artists") or [])
                         or names_artist(row.get("title") or "", artist, byline(row)))]
    elif kind == "search":
        key = next(key for key, label in SEARCH_SHELVES if label.lower() == name)
        rows = [row for row in client.search(detail, filter=name, limit=SECTION_LIMIT) if row.get("resultType") == key]
    elif kind == "albums":
        rows = client.get_artist_albums(name, detail, limit=None)
    else:
        rows = client.get_playlist(name, limit=1000)["tracks"]
    result = shelf("", rows, more)
    # Successive pages of results overlap.
    unique = {}
    for value in result["items"]:
        unique.setdefault(value["id"], value)
    result["items"] = list(unique.values())
    return result


def catalogue(client, kind, value):
    sections = []
    title, subtitle, image = "", "", None
    if kind == "home":
        sections = [shelf(group["title"], group["contents"]) for group in client.get_home(8)]
    elif kind == "artistSearch":
        rows = client.search(value, filter="artists", limit=12)
        sections = [shelf("Artists", [row for row in rows if row.get("resultType") == "artist"])]
    elif kind == "search":
        rows = client.search(value, limit=40)
        sections = [shelf(label, [row for row in rows if row.get("resultType") == key],
                          f"search:{label.lower()}:{value}") for key, label in SEARCH_SHELVES]
    elif kind == "section":
        sections = [section(client, value)]
    elif kind == "artist":
        try:
            artist = client.get_artist(value)
        except KeyError:
            # Uploaders without a YouTube Music artist profile have a user page.
            if not value.startswith("UC"):
                raise
            artist = client.get_user(value)
        title, image = artist["name"], artwork(artist)
        for key in ("songs", "albums", "singles", "videos", "related"):
            group = artist.get(key) or {}
            sections.append(shelf(key.title(), group.get("results") or [], artist_section(group, key, value, title)))
    else:
        if kind == "album":
            result = client.get_album(value)
        elif value.startswith("RD"):
            result = client.get_watch_playlist(playlistId=value, limit=100)
        else:
            result = client.get_playlist(value, limit=1000)
        title, subtitle, image = result.get("title") or "", byline(result), artwork(result)
        sections = [shelf("Songs", result["tracks"])]
    page = dict(title=title, subtitle=subtitle, image=image, sections=[s for s in sections if s["items"]])
    if kind == "playlist" and isinstance(result.get("description"), str):
        page["playlistDescription"] = result["description"]
    return page


def endpoint(query):
    kind, value = query.get("kind"), query.get("id", "").strip()
    if kind == "video" and podcast_videos.VIDEO_ID.fullmatch(value):
        return podcast_streams.open_youtube_video(value, desktop=query.get("profile") == "mpv")
    if kind == "stream" and podcast_videos.VIDEO_ID.fullmatch(value):
        return podcast_streams.open_music_stream(value, prepare=query.get("prepare") == "1")
    if not (kind == "home" or (kind in ("search", "artistSearch") and 1 <= len(value) <= 200)
            or (kind == "section" and section_query(value))
            or (kind in ("playlist", "album", "artist") and IDENTIFIER.fullmatch(value))):
        return 400, {"error": "Invalid music request."}
    if not SLOTS.acquire(timeout=3):
        return 503, {"error": "Music is busy. Try again shortly."}
    try:
        with CatalogueSession() as session:
            return 200, catalogue(YTMusic(requests_session=session), kind, value)
    except Exception:
        # Upstream exceptions may contain request metadata.
        return 502, {"error": "YouTube Music could not load this page."}
    finally:
        SLOTS.release()

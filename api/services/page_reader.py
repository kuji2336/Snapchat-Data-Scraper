"""Read the data embedded in snapchat.com profile pages (format served since December 2026).

Profiles used to carry one JSON block (``props.pageProps``). They are now Next.js App Router
pages: the data is streamed as React Server Component rows through
``self.__next_f.push([1, "..."])`` script tags, and values shared between rows are sent once
and referenced as ``"$<row>:<path>"``.

The row and reference handling is adapted from snapchat-cli
(https://github.com/AntoinePaix/snapchat-cli), MIT License, Copyright (c) Antoine Paix.
"""

import html
import json
import re

_CHUNK_RE = re.compile(r"self\.__next_f\.push\((\[.*?\])\)</script>", re.DOTALL)
# A row of the stream: "<hex id>:<payload>", one per line.
_ROW_RE = re.compile(r"(?m)^([0-9a-f]+):")
# A component import row: 'id:I[module,[chunks...],"ExportName",...]'.
_COMPONENT_RE = re.compile(r'(?m)^([0-9a-f]+):I\[\d+,\[[^\]]*\],"(\w+)"')
# A reference to another row, optionally with a path: "$1a", "$L1a", "$1a:props:items:0".
_REF_RE = re.compile(r"^\$L?([0-9a-f]+)((?::[^:]+)*)$")

_MAX_DEPTH = 40
_MISSING = object()
_decoder = json.JSONDecoder()


class ProfilePage:
    """The component props found in a profile page, with row references resolved."""

    def __init__(self, page_html: str):
        self._text = self._join_chunks(page_html)
        self._starts = {}
        for match in _ROW_RE.finditer(self._text):
            self._starts.setdefault(match.group(1), match.end())
        self._rows = {}
        self.components = {name: row_id for row_id, name in _COMPONENT_RE.findall(self._text)}

    @staticmethod
    def _join_chunks(page_html: str) -> str:
        parts = []
        for raw in _CHUNK_RE.findall(page_html):
            try:
                chunk = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if len(chunk) > 1 and chunk[0] == 1 and isinstance(chunk[1], str):
                parts.append(chunk[1])
        return "".join(parts)

    def props(self, component: str) -> list:
        """The resolved props of every element of a component, in page order."""
        row_id = self.components.get(component)
        if row_id is None:
            return []
        found = []
        needle = f'["$","$L{row_id}",'
        index = self._text.find(needle)
        while index >= 0:
            start = self._text.find("{", index + len(needle))
            try:
                value, _ = _decoder.raw_decode(self._text, start)
            except (json.JSONDecodeError, IndexError):
                value = None
            if isinstance(value, dict):
                found.append(self._resolve(value))
            index = self._text.find(needle, index + 1)
        return found

    def _row(self, row_id: str):
        if row_id not in self._rows:
            start = self._starts.get(row_id)
            value = _MISSING
            if start is not None and self._text[start:start + 1] in ("[", "{", '"'):
                try:
                    value, _ = _decoder.raw_decode(self._text, start)
                except json.JSONDecodeError:
                    pass
            self._rows[row_id] = value
        return self._rows[row_id]

    def _resolve(self, value, depth: int = 0):
        if depth > _MAX_DEPTH:
            return None
        if isinstance(value, dict):
            return {k: self._resolve(v, depth + 1) for k, v in value.items()}
        if isinstance(value, list):
            return [self._resolve(v, depth + 1) for v in value]
        if not isinstance(value, str) or not value.startswith("$"):
            return value
        if value.startswith("$$"):  # an escaped literal "$"
            return value[1:]
        if value == "$undefined":
            return None
        match = _REF_RE.match(value)
        if not match:
            return value
        target = self._row(match.group(1))
        if target is _MISSING:
            return value
        for key in match.group(2).split(":")[1:]:
            target = self._step(target, key)
            if target is None:
                return None
        return self._resolve(target, depth + 1)

    @staticmethod
    def _step(value, key: str):
        if isinstance(value, list):
            # An element is ["$", type, key, props].
            if key == "props" and len(value) > 3 and value[0] == "$":
                return value[3]
            if key.isdigit() and int(key) < len(value):
                return value[int(key)]
            return None
        if isinstance(value, dict):
            return value.get(key)
        return None


# --------------------------------------------------------------------------- old data shape

_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.DOTALL)
_DESCRIPTION_RE = re.compile(r'<meta name="description" content="(.*?)"', re.DOTALL)
_HASHTAG_RE = re.compile(r"#(\w+)")

PUBLIC_PAGE_TYPE = 18
# The page now names the badge; the rest of the service expects the old number.
_BADGE_NUMBERS = {"star": 3}
_MEDIA_TYPES = {"image": 0, "video": 1}


class PageFormatError(ValueError):
    """The page loaded but the profile data is not where we expect it."""


def to_page_props(page_html: str) -> dict:
    """Convert a profile page to the ``{"props": {"pageProps": ...}}`` shape described in config.json."""
    page = ProfilePage(page_html)
    view = next(iter(page.props("ProfileView")), None)
    if view is None:
        raise PageFormatError("no ProfileView data in the page")

    page_props = {
        "pageMetadata": {
            "pageTitle": _first_match(_TITLE_RE, page_html),
            "pageDescription": {"value": _first_match(_DESCRIPTION_RE, page_html)},
        }
    }
    profile = view.get("publicProfile")
    if not isinstance(profile, dict):
        # Snapchat only shows the username and an add-friend code. That is the page of a personal
        # account ("simplified"), but also of public accounts whose content it doesn't show.
        page_props["pageMetadata"]["contentHidden"] = view.get("variant") == "public"
        page_props["userProfile"] = {"userInfo": {"username": view.get("username")}}
        return {"props": {"pageProps": page_props}}

    page_props["pageMetadata"]["pageType"] = PUBLIC_PAGE_TYPE
    subscribers = profile.get("subscriberCount")
    page_props["userProfile"] = {
        "publicProfileInfo": {
            **profile,
            "badge": _BADGE_NUMBERS.get(profile.get("badge")),
            "subscriberCount": None if subscribers is None else str(subscribers),
        }
    }

    tabs = {panel.get("tabId"): _dicts(panel.get("items")) for panel in page.props("ProfileContentPanel")}
    page_props["story"] = {"snapList": _story_snaps(page, tabs, profile)}
    page_props["curatedHighlights"] = _highlights(tabs)
    # The "tagged" tab holds other people's videos, so only the account's own tab is read.
    spotlights = [item for item in tabs.get("spotlight", []) if _spotlight_url(item)]
    page_props["spotlightHighlights"] = [_spotlight(item) for item in spotlights]
    page_props["spotlightStoryMetadata"] = [_spotlight_metadata(item) for item in spotlights]
    page_props["lenses"] = [
        {"lensName": lens.get("name"), "lensPreviewVideoUrl": None}
        for grid in page.props("LensGrid")
        for lens in _dicts(grid.get("tiles"))
    ]
    return {"props": {"pageProps": page_props}}


def _first_match(pattern, text: str):
    match = pattern.search(text)
    return html.unescape(match.group(1)).strip() if match else None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value) -> list:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _to_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _sequence(entry) -> list:
    """The snaps that play when a story or highlight is opened."""
    return [s for s in _dicts(_dict(_dict(_dict(entry).get("playback")).get("sequence")).get("items")) if s.get("src")]


def _snap(index: int, snap: dict, posted_at_ms=None) -> dict:
    result = {
        "snapIndex": index,
        "snapMediaType": _MEDIA_TYPES.get(snap.get("kind")),
        "snapUrls": {"mediaUrl": snap["src"], "mediaPreviewUrl": {"value": snap.get("posterSrc")}},
    }
    if posted_at_ms:
        result["timestampInSec"] = {"value": _to_int(posted_at_ms) // 1000}
    return result


def _story_snaps(page: ProfilePage, tabs: dict, profile: dict) -> list:
    entry = next((p["entry"] for p in page.props("PublishProfileLiveStory") if p.get("entry")), None)
    if entry is None:
        entry = next(
            (i for i in tabs.get("stories", []) if _dict(i.get("tile")).get("contentType") == "live_story"), None
        )
    # Snapchat only publishes the time of the newest snap; the others have no date.
    active = _dict(profile.get("activeStory"))
    return [
        _snap(index, snap, active.get("postedAtMs") if snap.get("id") == active.get("lastSnapId") else None)
        for index, snap in enumerate(_sequence(entry))
    ]


def _highlights(tabs: dict) -> list:
    results = []
    for item in tabs.get("stories", []):
        tile = _dict(item.get("tile"))
        snaps = _sequence(item)
        # Some highlights are listed without any snaps because they are no longer available.
        if tile.get("contentType") == "live_story" or not snaps:
            continue
        results.append({
            "storyTitle": {"value": tile.get("title") or "Untitled"},
            "snapList": [_snap(index, snap) for index, snap in enumerate(snaps)],
        })
    return results


def _video(item: dict) -> dict:
    return _dict(_dict(item.get("playback")).get("video"))


def _spotlight_url(item: dict):
    return _video(item).get("videoUrl") or _dict(item.get("tile")).get("videoPreviewUrl")


def _spotlight(item: dict) -> dict:
    thumbnail = _dict(item.get("tile")).get("thumbnailUrl") or _video(item).get("posterUrl")
    return {
        "thumbnailUrl": {"value": thumbnail},
        "snapList": [{"snapIndex": 0, "snapUrls": {"mediaUrl": _spotlight_url(item)}}],
    }


def _spotlight_metadata(item: dict) -> dict:
    tile, video = _dict(item.get("tile")), _video(item)
    caption = video.get("caption") or ""
    return {
        "videoMetadata": {
            "name": caption.strip() or tile.get("title"),
            "uploadDateMs": video.get("uploadTimestampMs") or item.get("postedAtMs"),
        },
        # The two counters disagree at times (one of them is often 0).
        "engagementStats": {"viewCount": max(_to_int(tile.get("viewCount")), _to_int(video.get("viewCount")))},
        "hashtags": list(dict.fromkeys(_HASHTAG_RE.findall(caption))),
    }

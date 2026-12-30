"""Pure stdlib HTML parser for legacy Contrebombarde Concert Hall pages.

All CSS classes, element IDs, field labels, and URL patterns are centralized in
``PATTERNS`` at the top of this module so selectors can be verified and tuned
offline against real saved HTML snapshots using::

    python -m tools.cb_migrate parse-local \\
        --profile profile.html \\
        --uploads uploads.html \\
        --recording recording.html
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote, urljoin, urlparse

# ---------------------------------------------------------------------------
# Centralized selector & regex configuration (easy to tune against live HTML)
# ---------------------------------------------------------------------------

PATTERNS: dict[str, Any] = {
    # Navigation / logged-in user banner detection
    "user_nav_classes": (
        "user-menu",
        "user-panel",
        "logged-in-user",
        "account-bar",
        "member-nav",
        "cb-user-bar",
        "header-user",
    ),
    "user_nav_ids": (
        "user-menu",
        "user-panel",
        "account-bar",
        "member-bar",
        "my_acc_but",
    ),
    "username_classes": (
        "username",
        "user-name",
        "member-name",
        "account-name",
    ),
    "logout_href_patterns": (
        re.compile(r"/auth/logout\b", re.IGNORECASE),
        re.compile(r"/logout\b", re.IGNORECASE),
        re.compile(r"[?&]action=logout\b", re.IGNORECASE),
        re.compile(r"/signout\b", re.IGNORECASE),
        re.compile(r"/user/logout\b", re.IGNORECASE),
    ),
    "logout_text_patterns": (
        re.compile(r"^\s*(log\s*out|logout|sign\s*out)\s*$", re.IGNORECASE),
    ),
    "greeting_patterns": (
        re.compile(
            r"(?:welcome(?:\s+back)?|logged\s+in\s+as|signed\s+in\s+as)\s*[:,]?\s*([A-Za-z0-9_.\- ]{2,60})",
            re.IGNORECASE,
        ),
    ),
    # URL patterns for profiles, uploads, and recordings
    "profile_url_patterns": (
        re.compile(r"/concerthall/user/(?P<user_id>[^/?#]+)/?$", re.IGNORECASE),
        re.compile(r"/concerthall/organist/(?P<user_id>[^/?#]+)/?$", re.IGNORECASE),
        re.compile(r"/user/(?P<user_id>[^/?#]+)/?$", re.IGNORECASE),
        re.compile(r"/member/(?P<user_id>[^/?#]+)/?$", re.IGNORECASE),
        re.compile(r"/profile/(?P<user_id>[^/?#]+)/?$", re.IGNORECASE),
        re.compile(r"[?&]u=(?P<user_id>\d+)", re.IGNORECASE),
    ),
    "uploads_url_patterns": (
        re.compile(r"/concerthall/user/[^/?#]+/(?:music|uploads|recordings)", re.IGNORECASE),
        re.compile(r"/concerthall/organist/[^/?#]+/(?:music|uploads|recordings)", re.IGNORECASE),
        re.compile(r"/user/[^/?#]+/(?:music|uploads|recordings)", re.IGNORECASE),
        re.compile(r"/(?:my-)?(?:uploads|recordings|music)(?:[/?#]|$)", re.IGNORECASE),
    ),
    "playlists_url_patterns": (
        re.compile(r"/concerthall/user/[^/?#]+/playlists(?:[/?#]|$)", re.IGNORECASE),
        re.compile(r"/concerthall/organist/[^/?#]+/playlists(?:[/?#]|$)", re.IGNORECASE),
        re.compile(r"/user/[^/?#]+/playlists(?:[/?#]|$)", re.IGNORECASE),
    ),
    "playlist_url_patterns": (
        re.compile(r"/concerthall/playlist/(?:listen|view|show)/(?P<id>\d+)(?:[/?#]|$)", re.IGNORECASE),
        re.compile(r"/playlist/(?:listen|view|show)/(?P<id>\d+)(?:[/?#]|$)", re.IGNORECASE),
        re.compile(r"/playlists?/(?P<id>\d+)(?:[/?#]|$)", re.IGNORECASE),
    ),
    "uploads_link_text_patterns": (
        re.compile(r"\b(?:my\s+)?(?:concert\s+hall\s+)?(?:uploads|recordings|tracks)\b", re.IGNORECASE),
        re.compile(r"\ball\s+(?:uploads|recordings|music)\b", re.IGNORECASE),
    ),
    "recording_url_patterns": (
        re.compile(r"/concerthall/music/(?P<id>\d+)(?:[/?#]|$)", re.IGNORECASE),
        re.compile(r"/music/(?P<id>\d+)(?:[/?#]|$)", re.IGNORECASE),
        re.compile(r"/recordings?/(?P<id>\d+)(?:[/?#]|$)", re.IGNORECASE),
        re.compile(r"[?&](?:music_id|recording_id|id)=(?P<id>\d+)", re.IGNORECASE),
    ),
    # Profile page section classes / IDs
    "bio_classes": ("profile-bio", "organist-bio", "member-bio", "user-bio", "bio"),
    "bio_ids": ("profile-bio", "organist-bio", "bio"),
    "location_classes": ("profile-location", "user-location", "member-location", "location"),
    "vpo_setup_classes": (
        "vpo-setup",
        "console-setup",
        "organ-setup",
        "equipment-setup",
        "hardware-setup",
    ),
    "vpo_setup_ids": ("vpo-setup", "console-setup", "organ-setup"),
    "sample_sets_container_classes": (
        "owned-sample-sets",
        "sample-sets-table",
        "sample-sets",
        "member-organs",
        "organ-collection",
    ),
    "sample_sets_container_ids": (
        "owned-sample-sets",
        "sample-sets",
        "member-organs",
    ),
    "sample_sets_heading_pattern": re.compile(
        r"(?:owned|my|virtual)?\s*(?:sample\s*sets?|organs?)", re.IGNORECASE
    ),
    # Uploads listing page
    "upload_row_classes": (
        "recording-row",
        "upload-row",
        "music-row",
        "track-row",
        "recording-item",
        "upload-item",
        "recording-card",
    ),
    "upload_date_classes": (
        "upload-date",
        "recording-date",
        "publish-date",
        "published-date",
        "date",
    ),
    "next_page_classes": ("next", "page-next", "pagination-next", "pager-next"),
    "next_page_text_patterns": (
        re.compile(r"^\s*(?:next(?:\s+page)?|older)(?:\s*[»›>→]+)?\s*$", re.IGNORECASE),
        re.compile(r"^\s*[»›→]+\s*$"),
    ),
    # Recording detail page classes / IDs
    "recording_title_classes": (
        "recording-title",
        "music-title",
        "track-title",
        "piece-title",
    ),
    "registration_classes": (
        "registration-notes",
        "registration",
        "stops-notes",
        "organ-registration",
    ),
    "registration_ids": ("registration-notes", "registration"),
    "description_classes": (
        "recording-description",
        "music-description",
        "performer-notes",
        "recording-notes",
        "description",
    ),
    "description_ids": ("recording-description", "description", "performer-notes"),
    "tags_container_classes": ("recording-tags", "music-tags", "tags", "tag-list"),
    "uploader_classes": ("recording-uploader", "uploader", "performer", "organist-link"),
    "audio_link_classes": ("audio-download", "mp3-download", "download-audio", "download-mp3"),
    "audio_link_ids": ("download_piece",),
    "midi_link_classes": ("midi-download", "download-midi", "midi-attachment"),
    "excluded_sidebar_classes": ("similar_pieces", "same_piece", "same_organ"),
    # Metadata label aliases (normalized lowercase without trailing punctuation)
    "profile_field_labels": {
        "bio": ("bio", "about", "biography", "about me", "organist bio", "profile"),
        "location": ("location", "country", "city", "city / country", "from", "residence"),
        "vpo_setup": (
            "vpo setup",
            "console",
            "console setup",
            "organ setup",
            "hauptwerk setup",
            "virtual organ setup",
            "equipment",
            "hardware",
            "setup",
        ),
        "website_url": ("website", "homepage", "home page", "web", "personal site", "url"),
        "youtube_url": ("youtube", "youtube channel", "video channel"),
    },
    "recording_field_labels": {
        "composer_name": ("composer", "author", "composer / arranger"),
        "catalogue_number": (
            "catalogue",
            "catalog",
            "catalogue number",
            "catalog number",
            "opus",
            "work number",
            "bwv / op.",
            "bwv / opus",
        ),
        "sample_producer": (
            "sample producer",
            "producer",
            "sample set producer",
            "organ maker",
        ),
        "sample_sets": (
            "sample set",
            "sample sets",
            "organ",
            "virtual organ",
            "instrument",
            "organs used",
        ),
        "vpo_software_name": (
            "vpo software",
            "software",
            "sampler",
            "vpo",
            "engine",
            "player",
            "virtual organ software",
        ),
        "period_genre_name": (
            "genre",
            "period",
            "period / genre",
            "period/genre",
            "style",
            "era",
        ),
        "acoustics": (
            "acoustics",
            "acoustic",
            "reverb",
            "recording acoustics",
            "acoustics / reverb",
            "recorded in",
        ),
        "is_live_performance": (
            "live performance",
            "live",
            "live recording",
            "performance",
            "performance type",
            "recording type",
        ),
        "registration_notes": (
            "registration",
            "registration notes",
            "stops",
            "stops used",
        ),
        "description": (
            "description",
            "notes",
            "performer notes",
            "comments",
            "about this recording",
            "program notes",
        ),
        "tags": ("tags", "keywords", "categories"),
        "score_url": ("score", "score url", "sheet music", "imslp", "imslp link", "sheet music link"),
        "youtube_url": ("youtube", "youtube link", "video", "youtube video"),
        "original_published_at": (
            "uploaded",
            "upload date",
            "published",
            "published on",
            "date",
            "posted",
            "recorded / uploaded",
        ),
        "uploader_username": (
            "organist",
            "performer",
            "uploaded by",
            "artist",
            "member",
            "played by",
        ),
    },
    # File / link classification regexes
    "audio_extensions": (".mp3", ".flac", ".wav", ".ogg", ".oga", ".m4a", ".aac", ".opus"),
    "midi_extensions": (".mid", ".midi"),
    "score_domains": (
        "imslp.org",
        "cpdl.org",
        "mutopiaproject.org",
        "sheetmusicplus.com",
        "musopen.org",
        "musescore.com",
    ),
    "youtube_domains": (
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
        "www.youtu.be",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    ),
    "catalogue_number_regex": re.compile(
        r"\b((?:BWV|BuxWV|SWV|TWV|HWV|RV|Op\.?|WoO|Hob\.?|KV|K\.|Wq\.?|S\.|D\.|L\.|M\.|FWV|ZWV)\s*"
        r"[0-9IVX]+(?:[a-z])?(?:\s*(?:No\.?|Nr\.?|#)\s*\d+)?(?:/\d+)?)\b",
        re.IGNORECASE,
    ),
}

_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "br",
        "li",
        "tr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "blockquote",
        "pre",
        "dt",
        "dd",
        "section",
        "article",
        "header",
        "footer",
    }
)
_SKIP_TEXT_TAGS = frozenset({"script", "style", "noscript", "template"})


# ---------------------------------------------------------------------------
# Lightweight stdlib DOM tree built on html.parser.HTMLParser
# ---------------------------------------------------------------------------


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[_Node | str] = field(default_factory=list)
    parent: _Node | None = field(default=None, repr=False)

    @property
    def classes(self) -> frozenset[str]:
        raw = self.attrs.get("class", "")
        if not raw:
            return frozenset()
        return frozenset(c.strip().lower() for c in raw.split() if c.strip())

    @property
    def element_id(self) -> str:
        return self.attrs.get("id", "").strip().lower()

    def attr(self, name: str, default: str = "") -> str:
        return self.attrs.get(name.lower(), default)

    def has_any_class(self, candidates: Iterable[str]) -> bool:
        cls = self.classes
        return any(c.lower() in cls for c in candidates)

    def walk(self) -> Iterable[_Node]:
        yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.walk()

    def find_all(
        self,
        *,
        tags: Iterable[str] | None = None,
        classes: Iterable[str] | None = None,
        ids: Iterable[str] | None = None,
    ) -> list[_Node]:
        tag_set = frozenset(t.lower() for t in tags) if tags else None
        class_set = frozenset(c.lower() for c in classes) if classes else None
        id_set = frozenset(i.lower() for i in ids) if ids else None
        results: list[_Node] = []
        for node in self.walk():
            if node.tag == "#document":
                continue
            if tag_set is not None and node.tag not in tag_set:
                continue
            if class_set is not None and not (node.classes & class_set):
                continue
            if id_set is not None and node.element_id not in id_set:
                continue
            results.append(node)
        return results

    def find_first(
        self,
        *,
        tags: Iterable[str] | None = None,
        classes: Iterable[str] | None = None,
        ids: Iterable[str] | None = None,
    ) -> _Node | None:
        matches = self.find_all(tags=tags, classes=classes, ids=ids)
        return matches[0] if matches else None

    def text(self, *, preserve_newlines: bool = False) -> str:
        parts: list[str] = []

        def _collect(node: _Node) -> None:
            if node.tag in _SKIP_TEXT_TAGS:
                return
            for child in node.children:
                if isinstance(child, str):
                    parts.append(child)
                else:
                    if preserve_newlines and child.tag == "br":
                        parts.append("\n")
                    elif preserve_newlines and child.tag in _BLOCK_TAGS:
                        parts.append("\n")
                        _collect(child)
                        parts.append("\n")
                    else:
                        if child.tag in _BLOCK_TAGS:
                            parts.append(" ")
                        _collect(child)
                        if child.tag in _BLOCK_TAGS:
                            parts.append(" ")

        _collect(self)
        raw = "".join(parts)
        if preserve_newlines:
            lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in raw.splitlines()]
            cleaned_lines: list[str] = []
            prev_blank = False
            for line in lines:
                if not line:
                    if cleaned_lines and not prev_blank:
                        cleaned_lines.append("")
                    prev_blank = True
                else:
                    cleaned_lines.append(line)
                    prev_blank = False
            while cleaned_lines and not cleaned_lines[-1]:
                cleaned_lines.pop()
            return "\n".join(cleaned_lines)
        return re.sub(r"\s+", " ", raw).strip()


class _DOMBuilder(HTMLParser):
    """Builds a forgiving ``_Node`` tree using the standard library HTMLParser."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node(tag="#document")
        self._stack: list[_Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_dict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        node = _Node(tag=tag_l, attrs=attr_dict, parent=self._stack[-1])
        self._stack[-1].children.append(node)
        if tag_l not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_dict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        node = _Node(tag=tag_l, attrs=attr_dict, parent=self._stack[-1])
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _VOID_TAGS:
            return
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == tag_l:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if data:
            self._stack[-1].children.append(data)


def _parse_dom(html: str) -> _Node:
    builder = _DOMBuilder()
    builder.feed(html or "")
    builder.close()
    return builder.root


# ---------------------------------------------------------------------------
# Date normalization helper
# ---------------------------------------------------------------------------

_DATE_PREFIX_RE = re.compile(
    r"^(?:uploaded|published|posted|added|recorded|date|on)(?:\s+on)?\s*[:\-]?\s*",
    re.IGNORECASE,
)
_ORDINAL_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(
    r"(?P<y>\d{4})-(?P<m>\d{1,2})-(?P<d>\d{1,2})"
    r"(?:[T\s]+(?P<H>\d{1,2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?(?:Z|[+-]\d{2}:?\d{2})?)?"
)
_NUMERIC_DMY_RE = re.compile(
    r"\b(?P<a1>\d{1,2})[/.\-](?P<a2>\d{1,2})[/.\-](?P<y>\d{4})"
    r"(?:\s+(?:at\s+)?(?P<H>\d{1,2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?)?\b"
)
_NUMERIC_MDY_SHORT_RE = re.compile(
    r"(?<!\d)(?P<a1>\d{1,2})[/.\-](?P<a2>\d{1,2})[/.\-](?P<y>\d{2})(?!\d)"
    r"(?:\s+(?:at\s+)?(?P<H>\d{1,2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?)?"
)

_NAMED_DATE_FORMATS = (
    "%B %d, %Y",
    "%b %d, %Y",
    "%B %d %Y",
    "%b %d %Y",
    "%d %B %Y",
    "%d %b %Y",
    "%d %B, %Y",
    "%d %b, %Y",
    "%B %d, %Y %H:%M:%S",
    "%B %d, %Y %H:%M",
    "%b %d, %Y %H:%M:%S",
    "%b %d, %Y %H:%M",
    "%d %B %Y %H:%M:%S",
    "%d %B %Y %H:%M",
    "%d %b %Y %H:%M:%S",
    "%d %b %Y %H:%M",
    "%B %d, %Y %I:%M %p",
    "%b %d, %Y %I:%M %p",
    "%d %B %Y %I:%M %p",
    "%d %b %Y %I:%M %p",
)


def normalize_legacy_date(raw: str | None) -> str | None:
    """Normalize legacy Concert Hall date strings into UTC ISO-8601 format.

    Supports ``YYYY-MM-DD``, ``YYYY-MM-DDTHH:MM:SSZ``, ``DD/MM/YYYY``,
    ``DD.MM.YYYY``, ``Month DD, YYYY``, ``DD Month YYYY``, and common variants.
    Returns ``None`` if the input cannot be parsed as a valid date.
    """
    if not raw or not isinstance(raw, str):
        return None
    cleaned = re.sub(r"\s+", " ", raw).strip()
    if not cleaned:
        return None

    cleaned = _DATE_PREFIX_RE.sub("", cleaned).strip()
    cleaned = _ORDINAL_RE.sub(r"\1", cleaned)
    # Remove weekday prefixes like "Monday, " or "Mon, "
    cleaned = re.sub(
        r"^(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*,?\s+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+at\s+", " ", cleaned, flags=re.IGNORECASE)

    # 1. ISO-8601 YYYY-MM-DD[THH:MM:SS]
    m_iso = _ISO_DATE_RE.search(cleaned)
    if m_iso:
        try:
            dt = datetime(
                int(m_iso.group("y")),
                int(m_iso.group("m")),
                int(m_iso.group("d")),
                int(m_iso.group("H") or 0),
                int(m_iso.group("M") or 0),
                int(m_iso.group("S") or 0),
                tzinfo=timezone.utc,
            )
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass

    # 2. Numeric DD/MM/YYYY or DD.MM.YYYY or DD-MM-YYYY (falls back to MM/DD/YYYY if a2 > 12)
    m_num = _NUMERIC_DMY_RE.search(cleaned)
    if m_num:
        a1 = int(m_num.group("a1"))
        a2 = int(m_num.group("a2"))
        y = int(m_num.group("y"))
        hour = int(m_num.group("H") or 0)
        minute = int(m_num.group("M") or 0)
        sec = int(m_num.group("S") or 0)
        if a2 > 12 and 1 <= a1 <= 12:
            month, day = a1, a2
        else:
            day, month = a1, a2
        try:
            dt = datetime(y, month, day, hour, minute, sec, tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass

    # 2b. Numeric US MM/DD/YY (2-digit year 00..99 -> 2000 + yy; falls back to DD/MM/YY if a1 > 12)
    m_short = _NUMERIC_MDY_SHORT_RE.search(cleaned)
    if m_short:
        a1 = int(m_short.group("a1"))
        a2 = int(m_short.group("a2"))
        y = 2000 + int(m_short.group("y"))
        hour = int(m_short.group("H") or 0)
        minute = int(m_short.group("M") or 0)
        sec = int(m_short.group("S") or 0)
        if a1 > 12 and 1 <= a2 <= 12:
            day, month = a1, a2
        else:
            month, day = a1, a2
        try:
            dt = datetime(y, month, day, hour, minute, sec, tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass

    # 3. Named month strings ("March 15, 2021", "15 Mar 2021", etc.)
    # Normalize "Sept." / "Mar." abbreviations
    named_candidate = re.sub(r"\b([A-Za-z]{3,4})\.", r"\1", cleaned)
    named_candidate = re.sub(r"\bSept\b", "Sep", named_candidate, flags=re.IGNORECASE)
    for fmt in _NAMED_DATE_FORMATS:
        try:
            dt = datetime.strptime(named_candidate, fmt).replace(tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue

    # 4. Try extracting a named-month substring embedded inside longer text
    m_sub = re.search(
        r"(?:[A-Z][a-z]{2,8}\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+[A-Z][a-z]{2,8},?\s+\d{4})",
        named_candidate,
    )
    if m_sub:
        sub = m_sub.group(0)
        for fmt in ("%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y"):
            try:
                dt = datetime.strptime(sub, fmt).replace(tzinfo=timezone.utc)
                return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                continue

    return None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _normalize_label(raw: str) -> str:
    text = re.sub(r"\s+", " ", raw or "").strip().lower()
    return text.rstrip(":-–—").strip()


def _abs_url(base_url: str, href: str | None) -> str:
    if not href:
        return ""
    href = href.strip()
    if not href or href.startswith(("#", "javascript:", "mailto:")):
        return ""
    return urljoin(base_url, href)


def _match_profile_url(url: str) -> str | None:
    for pattern in PATTERNS["profile_url_patterns"]:
        m = pattern.search(url)
        if m:
            return m.group("user_id")
    return None


def _match_recording_id(url: str) -> str | None:
    for pattern in PATTERNS["recording_url_patterns"]:
        m = pattern.search(url)
        if m:
            return m.group("id")
    return None


def _match_playlist_id(url: str) -> str | None:
    for pattern in PATTERNS["playlist_url_patterns"]:
        m = pattern.search(url)
        if m:
            return m.group("id")
    return None


def _is_ignored_audio_url(url: str) -> bool:
    """Ignore non-recording UI sound effects such as CometChat notification beeps."""
    return "/cometchat/" in (url or "").lower()


def _is_youtube_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in PATTERNS["youtube_domains"]


def _normalize_youtube_url(url: str) -> str:
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except ValueError:
        return url
    host = (parsed.hostname or "").lower()
    if host not in PATTERNS["youtube_domains"]:
        return url
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0] in ("embed", "v"):
        return f"https://www.youtube.com/watch?v={parts[1]}"
    return url


def _is_score_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if any(host == d or host.endswith("." + d) for d in PATTERNS["score_domains"]):
        return True
    if parsed.path.lower().endswith(".pdf") and "score" in parsed.path.lower():
        return True
    return False


def _filename_from_url(url: str, download_attr: str = "", fallback: str = "") -> str:
    if download_attr:
        cleaned = download_attr.strip().split("/")[-1].split("\\")[-1]
        if cleaned:
            return cleaned
    try:
        parsed = urlparse(url)
    except ValueError:
        return fallback
    qs = parse_qs(parsed.query)
    for key in ("filename", "file", "name"):
        if qs.get(key):
            cand = unquote(qs[key][0]).strip().split("/")[-1].split("\\")[-1]
            if cand:
                return cand
    path_name = unquote(parsed.path.rstrip("/").split("/")[-1]).strip()
    if path_name and "." in path_name:
        return path_name
    return fallback


def _normalize_acoustics(raw: str) -> str:
    val = re.sub(r"\s+", " ", (raw or "")).strip().lower()
    if not val:
        return ""
    if "surround" in val or "4-channel" in val or "multi-channel" in val or "multichannel" in val:
        return "surround"
    if "semi-dry" in val or "semi dry" in val or "semidry" in val or "semi_dry" in val:
        return "semi_dry"
    if "dry" in val:
        return "dry"
    if "wet" in val or "natural reverb" in val:
        return "wet"
    return ""


_JS_LOGGED_USER_ID_RE = re.compile(
    r"""\bvar\s+logged_user_id\s*=\s*['"]?(\d+)['"]?\b""", re.IGNORECASE
)
_JS_FK_USER_ID_RE = re.compile(
    r"""\bvar\s+fk_user_id\s*=\s*['"]?(\d+)['"]?\b""", re.IGNORECASE
)
_JS_FK_MUSIC_ID_RE = re.compile(
    r"""\bvar\s+fk_music_id\s*=\s*['"]?(\d+)['"]?\b""", re.IGNORECASE
)
_JS_PLAYLIST_ID_RE = re.compile(
    r"""\bvar\s+playlist_id\s*=\s*['"]?(\d+)['"]?""", re.IGNORECASE
)
_JS_SITE_URL_RE = re.compile(
    r"""\bvar\s+site_url\s*=\s*['"]([^'"]+)['"]""", re.IGNORECASE
)
_JS_KV_STRING_RE = re.compile(
    r"""(?:^|[{,])\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?:"((?:\\.|[^"\\])*)"|'((?:\\.|[^'\\])*)')"""
)
_CSS_BG_URL_RE = re.compile(r"""url\(\s*['"]?([^'")]+?)['"]?\s*\)""", re.IGNORECASE)
_VPO_VERSION_SPLIT_RE = re.compile(
    r"^(?P<name>.+?)\s+"
    r"(?P<version>(?:[vV]\.?\s*)?\d+(?:\.\d+)*(?:[A-Za-z])?|"
    r"(?:X{1,2}(?:IX|IV|V?I{0,3})|IX|IV|V?I{1,3}|V))$"
)
_GENERIC_PROFILE_LINK_TEXTS = frozenset(
    {"profile", "my profile", "account", "my account", "view user", "view profile", "user profile"}
)


def _split_vpo_software(raw: str) -> tuple[str, str]:
    """Split a VPO software string like ``'Hauptwerk VIII'`` into ``('Hauptwerk', 'VIII')``."""
    cleaned = re.sub(r"\s+", " ", (raw or "")).strip()
    if not cleaned:
        return "", ""
    m = _VPO_VERSION_SPLIT_RE.match(cleaned)
    if m:
        return m.group("name").strip(), m.group("version").strip()
    return cleaned, ""


def _find_meta_content(dom: _Node, prop_or_name: str) -> str:
    target = prop_or_name.lower()
    for meta in dom.find_all(tags=("meta",)):
        prop = meta.attr("property").strip().lower()
        name = meta.attr("name").strip().lower()
        if prop == target or name == target:
            content = meta.attr("content").strip()
            if content:
                return content
    return ""


def _has_ancestor_with_class(node: _Node, excluded: Iterable[str]) -> bool:
    excluded_set = frozenset(c.lower() for c in excluded)
    cur: _Node | None = node
    while cur is not None:
        if cur.classes & excluded_set:
            return True
        cur = cur.parent
    return False


def _has_ancestor_with_id(node: _Node, ids: Iterable[str]) -> bool:
    id_set = frozenset(i.lower() for i in ids)
    cur: _Node | None = node
    while cur is not None:
        if cur.element_id in id_set:
            return True
        cur = cur.parent
    return False


def _unescape_js_string(raw: str) -> str:
    return (
        raw.replace(r"\\", "\x00")
        .replace(r"\"", '"')
        .replace(r"\'", "'")
        .replace(r"\/", "/")
        .replace("\x00", "\\")
    )


def _extract_zaudio_track_objects(html: str) -> list[dict[str, str]]:
    """Extract ordered track dicts from ``new zAudio({...}, [ {...}, ... ])``."""
    m = re.search(r"\bnew\s+zAudio\s*\(", html or "", re.IGNORECASE)
    if not m:
        return []

    s = html
    n = len(s)
    i = m.end()
    brace_depth = 0
    in_str: str | None = None
    escaped = False

    # Advance to the '[' that opens the tracks array (ignoring strings and nested {...})
    array_start = -1
    while i < n:
        ch = s[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
        else:
            if ch in ("'", '"'):
                in_str = ch
            elif ch == "{":
                brace_depth += 1
            elif ch == "}":
                if brace_depth > 0:
                    brace_depth -= 1
            elif ch == "[" and brace_depth == 0:
                array_start = i
                break
            elif ch == ")" and brace_depth == 0:
                return []
        i += 1

    if array_start < 0:
        return []

    # Extract each top-level {...} inside the [...] array
    objects: list[dict[str, str]] = []
    i = array_start + 1
    in_str = None
    escaped = False
    obj_depth = 0
    obj_start = -1

    while i < n:
        ch = s[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
        else:
            if ch in ("'", '"'):
                in_str = ch
            elif ch == "{":
                if obj_depth == 0:
                    obj_start = i
                obj_depth += 1
            elif ch == "}":
                if obj_depth > 0:
                    obj_depth -= 1
                    if obj_depth == 0 and obj_start >= 0:
                        obj_slice = s[obj_start : i + 1]
                        fields: dict[str, str] = {}
                        for kv_m in _JS_KV_STRING_RE.finditer(obj_slice):
                            key = kv_m.group(1)
                            val = kv_m.group(2) if kv_m.group(2) is not None else kv_m.group(3)
                            fields[key] = _unescape_js_string(val or "")
                        if fields:
                            objects.append(fields)
                        obj_start = -1
            elif ch == "]" and obj_depth == 0:
                break
        i += 1

    return objects


def _extract_cell_text_excluding_notes(cell: _Node) -> str:
    """Return text of a table cell before any <br> or 'Ranked #...' badge span."""
    parts: list[str] = []
    for child in cell.children:
        if isinstance(child, str):
            parts.append(child)
        elif child.tag == "br":
            break
        elif child.tag == "span" and re.search(r"\branked\s*#", child.text(), re.IGNORECASE):
            break
        else:
            parts.append(child.text())
    cleaned = re.sub(r"\s+", " ", "".join(parts)).strip()
    if not cleaned:
        cleaned = re.sub(r"\s*Ranked\s*#.*$", "", cell.text(), flags=re.IGNORECASE).strip()
    return cleaned


def _find_details_container(dom: _Node) -> _Node | None:
    """Locate ``div.side_containers.details`` on legacy Concert Hall music pages."""
    for node in dom.walk():
        if node.tag == "div" and {"side_containers", "details"}.issubset(node.classes):
            return node
    return None


def _parse_bool_live(raw: str) -> bool:
    val = re.sub(r"\s+", " ", (raw or "")).strip().lower()
    if not val:
        return False
    if val in (
        "no",
        "false",
        "0",
        "studio",
        "home",
        "non-live",
        "not live",
        "midi",
        "sequenced",
        "sequencer",
    ):
        return False
    if "not live" in val or "non-live" in val:
        return False
    if "midi" in val or "sequenced" in val or "sequencer" in val:
        return False
    if val in ("yes", "true", "1", "live"):
        return True
    if "live" in val:
        return True
    return False


def _extract_kv_nodes(root: _Node) -> dict[str, _Node]:
    """Extract label -> value ``_Node`` pairs from ``<dl>``, ``<table>``, and metadata rows."""
    kv: dict[str, _Node] = {}
    excluded_sidebar = PATTERNS["excluded_sidebar_classes"]

    # 1. Definition lists (<dt> / <dd>)
    for dl in root.find_all(tags=("dl",)):
        if _has_ancestor_with_class(dl, excluded_sidebar):
            continue
        current_label: str | None = None
        for child in dl.children:
            if not isinstance(child, _Node):
                continue
            if child.tag == "dt":
                current_label = _normalize_label(child.text())
            elif child.tag == "dd" and current_label:
                kv.setdefault(current_label, child)
                current_label = None

    # 2. Key-value tables (<tr> with <th><td> or 2 <td>s, excluding multi-column sample-set tables)
    for table in root.find_all(tags=("table",)):
        if _has_ancestor_with_class(table, excluded_sidebar):
            continue
        if table.has_any_class(PATTERNS["sample_sets_container_classes"]):
            continue
        if table.element_id in PATTERNS["sample_sets_container_ids"]:
            continue
        for tr in table.find_all(tags=("tr",)):
            cells = [c for c in tr.children if isinstance(c, _Node) and c.tag in ("th", "td")]
            if len(cells) == 2:
                label = _normalize_label(cells[0].text())
                if label and len(label) <= 45:
                    kv.setdefault(label, cells[1])

    # 3. Generic label/value wrappers (e.g., <div class="meta-row"><span class="label">...</span><span class="value">...</span></div>)
    for node in root.find_all(tags=("div", "li", "p")):
        if _has_ancestor_with_class(node, excluded_sidebar):
            continue
        label_el = node.find_first(classes=("label", "meta-label", "field-label"))
        value_el = node.find_first(classes=("value", "meta-value", "field-value"))
        if label_el and value_el:
            label = _normalize_label(label_el.text())
            if label:
                kv.setdefault(label, value_el)

    return kv


def _lookup_kv_node(kv: dict[str, _Node], aliases: Iterable[str]) -> _Node | None:
    for alias in aliases:
        norm = _normalize_label(alias)
        if norm in kv:
            return kv[norm]
    return None


def _section_body_text(node: _Node | None) -> str:
    """Return preserved-newline text of a section, stripping any leading h2-h4 heading."""
    if node is None:
        return ""
    body_children: list[_Node | str] = []
    skipped_heading = False
    for child in node.children:
        if not skipped_heading:
            if isinstance(child, str) and not child.strip():
                continue
            if isinstance(child, _Node) and child.tag in ("h2", "h3", "h4"):
                skipped_heading = True
                continue
            skipped_heading = True
        body_children.append(child)
    wrapper = _Node(tag="div", children=body_children)
    return wrapper.text(preserve_newlines=True)


# ---------------------------------------------------------------------------
# Main parser class
# ---------------------------------------------------------------------------


class ContrebombardeParser:
    """Stateless HTML parser for legacy ``contrebombarde.com`` Concert Hall pages."""

    PATTERNS = PATTERNS

    @staticmethod
    def normalize_legacy_date(raw: str | None) -> str | None:
        return normalize_legacy_date(raw)

    @classmethod
    def detect_recording_id(cls, html: str, dom: _Node | None = None) -> str | None:
        """Detect the Concert Hall recording ID from inline JS, hidden input, or canonical URL."""
        m_js = _JS_FK_MUSIC_ID_RE.search(html or "")
        if m_js and m_js.group(1) != "0":
            return m_js.group(1)

        parsed_dom = dom if dom is not None else _parse_dom(html)
        music_path_el = parsed_dom.find_first(ids=("music_path",))
        if music_path_el:
            val = music_path_el.attr("value").strip()
            m_digits = re.search(r"(\d+)", val)
            if m_digits and m_digits.group(1) != "0":
                return m_digits.group(1)

        for link in parsed_dom.find_all(tags=("link",)):
            rel = {r.lower() for r in link.attr("rel").split()}
            if "canonical" in rel:
                rid = _match_recording_id(link.attr("href"))
                if rid:
                    return rid

        return _match_recording_id(html or "")

    @classmethod
    def detect_playlist_id(cls, html: str, dom: _Node | None = None) -> str | None:
        """Detect the Concert Hall playlist ID from inline JS or canonical/listen URL."""
        m_js = _JS_PLAYLIST_ID_RE.search(html or "")
        if m_js and m_js.group(1) != "0":
            return m_js.group(1)

        parsed_dom = dom if dom is not None else _parse_dom(html)
        for link in parsed_dom.find_all(tags=("link",)):
            rel = {r.lower() for r in link.attr("rel").split()}
            if "canonical" in rel:
                pid = _match_playlist_id(link.attr("href"))
                if pid:
                    return pid

        return _match_playlist_id(html or "")

    @classmethod
    def parse_logged_in_user(cls, html: str, base_url: str) -> dict[str, Any]:
        """Detect whether a legacy HTML page shows an authenticated user session.

        Returns ``{logged_in, username, user_id, profile_url, feed_url}``.
        """
        dom = _parse_dom(html)
        has_logout = False
        username: str | None = None
        user_id: str | None = None
        profile_url: str | None = None

        # Inline JS variable: var logged_user_id = 5714
        js_logged_user_id: str | None = None
        m_js_uid = _JS_LOGGED_USER_ID_RE.search(html or "")
        if m_js_uid and m_js_uid.group(1) != "0":
            js_logged_user_id = m_js_uid.group(1)

        # Check logout links anywhere in the document
        for a in dom.find_all(tags=("a",)):
            href = a.attr("href")
            text = a.text()
            if any(p.search(href) for p in cls.PATTERNS["logout_href_patterns"]) or any(
                p.search(text) for p in cls.PATTERNS["logout_text_patterns"]
            ):
                has_logout = True
                break

        # Narrow search to user-nav / header regions first
        nav_nodes = dom.find_all(
            classes=cls.PATTERNS["user_nav_classes"],
        ) + dom.find_all(ids=cls.PATTERNS["user_nav_ids"])
        if not nav_nodes:
            nav_nodes = dom.find_all(tags=("header", "nav"))

        for region in nav_nodes:
            # Explicit data attributes
            if not user_id and region.attr("data-user-id"):
                user_id = region.attr("data-user-id").strip()
            if not username and region.attr("data-username"):
                username = region.attr("data-username").strip()

            # Explicit username element
            uname_el = region.find_first(classes=cls.PATTERNS["username_classes"])
            if uname_el and not username:
                cand = uname_el.text()
                if cand:
                    username = cand

            # Profile links inside nav
            for a in region.find_all(tags=("a",)):
                href = a.attr("href")
                abs_href = _abs_url(base_url, href)
                if not abs_href:
                    continue
                if any(p.search(href) for p in cls.PATTERNS["logout_href_patterns"]):
                    has_logout = True
                    continue
                uid = _match_profile_url(abs_href)
                if uid:
                    profile_url = profile_url or abs_href
                    user_id = user_id or uid
                    if not username:
                        link_text = a.text()
                        if link_text and link_text.lower() not in _GENERIC_PROFILE_LINK_TEXTS:
                            username = link_text

            # Greeting text fallback ("Welcome, JohannOrganist")
            if not username:
                region_text = region.text()
                for gp in cls.PATTERNS["greeting_patterns"]:
                    m = gp.search(region_text)
                    if m:
                        cand = m.group(1).strip(" .,!|:-")
                        if cand:
                            username = cand
                            break

        if not user_id and js_logged_user_id:
            user_id = js_logged_user_id

        logged_in = bool(
            has_logout or js_logged_user_id or (nav_nodes and (username or profile_url))
        )
        if not logged_in:
            return {
                "logged_in": False,
                "username": None,
                "user_id": None,
                "profile_url": None,
                "feed_url": None,
            }

        if user_id and not profile_url:
            profile_url = _abs_url(base_url, f"/concerthall/user/{user_id}")
        feed_url = (
            _abs_url(profile_url or base_url, f"/concerthall/feed/search/user/{user_id}")
            if user_id
            else None
        )

        return {
            "logged_in": True,
            "username": username,
            "user_id": user_id,
            "profile_url": profile_url,
            "feed_url": feed_url,
        }

    @classmethod
    def parse_profile_and_sample_sets(cls, html: str, base_url: str) -> dict[str, Any]:
        """Parse an organist's legacy profile page and owned sample sets list.

        Returns ``{profile_username, profile_user_id, bio, location, vpo_setup,
        website_url, youtube_url, avatar_url, owned_sample_sets, uploads_url,
        playlists_url}``.
        """
        dom = _parse_dom(html)
        kv = _extract_kv_nodes(dom)
        labels = cls.PATTERNS["profile_field_labels"]
        con_user_info = dom.find_first(ids=("con_user_info",))

        # Profile username (e.g. <div class="section_title"><h1>User: WAF80</h1></div>)
        profile_username = ""
        section_title = dom.find_first(classes=("section_title", "section-title"))
        if section_title is not None:
            h = section_title.find_first(tags=("h1", "h2")) or section_title
            cand = h.text()
            if cand:
                profile_username = re.sub(r"^user\s*:\s*", "", cand, flags=re.IGNORECASE).strip()
        if not profile_username:
            for h1 in dom.find_all(tags=("h1",)):
                if _has_ancestor_with_id(h1, ("subsribers", "subscribers")):
                    continue
                cand = h1.text()
                if cand and not re.match(r"^\(?\s*subscribers\b", cand, re.IGNORECASE):
                    profile_username = re.sub(
                        r"^user\s*:\s*", "", cand, flags=re.IGNORECASE
                    ).strip()
                    break

        # Bio
        bio_node = (
            dom.find_first(classes=cls.PATTERNS["bio_classes"])
            or dom.find_first(ids=cls.PATTERNS["bio_ids"])
            or _lookup_kv_node(kv, labels["bio"])
        )
        bio = _section_body_text(bio_node)
        if not bio and con_user_info is not None:
            bio = cls._extract_legacy_profile_bio(con_user_info)

        # Location
        loc_node = dom.find_first(classes=cls.PATTERNS["location_classes"]) or _lookup_kv_node(
            kv, labels["location"]
        )
        location = loc_node.text() if loc_node else ""

        # VPO / console setup
        vpo_node = dom.find_first(classes=cls.PATTERNS["vpo_setup_classes"]) or dom.find_first(
            ids=cls.PATTERNS["vpo_setup_ids"]
        )
        vpo_setup = _section_body_text(vpo_node)
        if not vpo_setup:
            vpo_setup = cls._extract_hardware_profile_setup(con_user_info or dom)
        if not vpo_setup:
            vpo_kv = _lookup_kv_node(kv, labels["vpo_setup"])
            vpo_setup = _section_body_text(vpo_kv)

        # Website URL
        website_url = ""
        web_node = _lookup_kv_node(kv, labels["website_url"])
        if web_node:
            a = web_node.find_first(tags=("a",))
            if a and a.attr("href"):
                website_url = _abs_url(base_url, a.attr("href"))
            else:
                text = web_node.text()
                if text.startswith(("http://", "https://")):
                    website_url = text

        # YouTube URL
        youtube_url = ""
        yt_node = _lookup_kv_node(kv, labels["youtube_url"])
        if yt_node:
            a = yt_node.find_first(tags=("a",))
            if a and a.attr("href"):
                youtube_url = _abs_url(base_url, a.attr("href"))
            else:
                text = yt_node.text()
                if _is_youtube_url(text):
                    youtube_url = text
        if not youtube_url:
            for a in dom.find_all(tags=("a",)):
                href = _abs_url(base_url, a.attr("href"))
                if _is_youtube_url(href):
                    youtube_url = href
                    break

        # Avatar URL (.user_page_photo background-image)
        avatar_url = cls._extract_profile_avatar_url(dom, html, base_url)

        # Owned sample sets
        owned_sample_sets = cls._extract_owned_sample_sets(dom, base_url)

        # Uploads listing URL & Playlists listing URL (prefer links outside logged-in #my_acc_but)
        uploads_url: str | None = None
        playlists_url: str | None = None
        profile_links_scope = dom.find_first(ids=("page",)) or dom

        for a in profile_links_scope.find_all(tags=("a",)):
            if _has_ancestor_with_id(a, ("my_acc_but",)):
                continue
            abs_href = _abs_url(base_url, a.attr("href"))
            if not abs_href:
                continue
            if not uploads_url and any(
                p.search(abs_href) for p in cls.PATTERNS["uploads_url_patterns"]
            ):
                uploads_url = abs_href
            if not playlists_url and any(
                p.search(abs_href) for p in cls.PATTERNS["playlists_url_patterns"]
            ):
                playlists_url = abs_href

        if not uploads_url:
            for a in dom.find_all(tags=("a",)):
                abs_href = _abs_url(base_url, a.attr("href"))
                if not abs_href:
                    continue
                if any(p.search(abs_href) for p in cls.PATTERNS["uploads_url_patterns"]):
                    uploads_url = abs_href
                    break
        if not uploads_url:
            for a in dom.find_all(tags=("a",)):
                abs_href = _abs_url(base_url, a.attr("href"))
                if not abs_href:
                    continue
                if any(p.search(a.text()) for p in cls.PATTERNS["uploads_link_text_patterns"]):
                    uploads_url = abs_href
                    break

        # Profile user ID (from profile tabs / uploads_url / playlists_url / avatar_url / base_url)
        profile_user_id: str | None = None
        for a in profile_links_scope.find_all(tags=("a",)):
            if _has_ancestor_with_id(a, ("my_acc_but",)):
                continue
            abs_href = _abs_url(base_url, a.attr("href"))
            if not abs_href:
                continue
            uid = _match_profile_url(abs_href)
            if uid:
                profile_user_id = uid
                break
        if not profile_user_id:
            for cand_url in (uploads_url, playlists_url):
                if cand_url:
                    m_uid = re.search(
                        r"/(?:user|organist)/([^/?#]+)/(?:uploads|playlists|music|recordings)",
                        cand_url,
                        re.IGNORECASE,
                    )
                    if m_uid:
                        profile_user_id = m_uid.group(1)
                        break
        if not profile_user_id:
            profile_user_id = _match_profile_url(base_url)
        if not profile_user_id and avatar_url:
            m_av = re.search(r"/user/(\d+)/", avatar_url)
            if m_av:
                profile_user_id = m_av.group(1)

        return {
            "profile_username": profile_username,
            "profile_user_id": profile_user_id,
            "bio": bio,
            "location": location,
            "vpo_setup": vpo_setup,
            "website_url": website_url,
            "youtube_url": youtube_url,
            "avatar_url": avatar_url,
            "owned_sample_sets": owned_sample_sets,
            "uploads_url": uploads_url,
            "playlists_url": playlists_url,
        }

    @classmethod
    def _extract_profile_avatar_url(cls, dom: _Node, html: str, base_url: str) -> str:
        site_url = ""
        m_site = _JS_SITE_URL_RE.search(html or "")
        if m_site:
            site_url = m_site.group(1).strip()

        def _resolve_asset(raw: str) -> str:
            raw_clean = (raw or "").strip()
            if not raw_clean:
                return ""
            if raw_clean.startswith(("http://", "https://", "/")):
                return _abs_url(base_url, raw_clean)
            if site_url:
                return _abs_url(site_url.rstrip("/") + "/", raw_clean)
            if raw_clean.startswith("uploads_images/"):
                return _abs_url(base_url, "/concerthall/" + raw_clean)
            return _abs_url(base_url, raw_clean)

        photo_node = dom.find_first(
            classes=("user_page_photo", "user-avatar", "profile-avatar", "profile-photo")
        )
        if photo_node is not None:
            style = photo_node.attr("style")
            if style:
                m = _CSS_BG_URL_RE.search(style)
                if m:
                    url = _resolve_asset(m.group(1))
                    if url:
                        return url
            if photo_node.tag == "img" and photo_node.attr("src"):
                return _resolve_asset(photo_node.attr("src"))
            img = photo_node.find_first(tags=("img",))
            if img and img.attr("src"):
                return _resolve_asset(img.attr("src"))
        return ""

    @classmethod
    def _extract_legacy_profile_bio(cls, con_user_info: _Node) -> str:
        """Extract the organist bio div inside ``#con_user_info`` before Hardware profile."""
        # Prefer the dashed-border bio box used by legacy Contrebombarde user pages
        for div in con_user_info.find_all(tags=("div",)):
            style = div.attr("style").lower()
            if "dashed" in style and "border" in style:
                txt = div.text(preserve_newlines=True)
                if txt:
                    return txt

        # Fallback: non-empty div/p inside #con_user_info before the Hardware profile heading
        containers = [con_user_info]
        inner = con_user_info.find_first(tags=("div",), ids=("user_info",))
        if inner is not None:
            containers.insert(0, inner)
        for container in containers:
            for child in container.children:
                if not isinstance(child, _Node):
                    continue
                if child.tag in ("h2", "h3", "h4") and "hardware" in child.text().lower():
                    break
                if child.tag == "table":
                    break
                if child.tag in ("div", "p"):
                    if child.has_any_class(("user_page_photo", "user_cat")):
                        continue
                    if child.find_first(tags=("table", "h3")):
                        continue
                    txt = child.text(preserve_newlines=True)
                    if txt:
                        return txt
        return ""

    @classmethod
    def _extract_hardware_profile_setup(cls, scope: _Node) -> str:
        """Format non-empty rows of the legacy 'Hardware profile' table, excluding Sample Set(s)."""
        hw_table: _Node | None = None
        for node in scope.walk():
            if node.tag in ("div", "section"):
                seen_hw_heading = False
                for child in node.children:
                    if not isinstance(child, _Node):
                        continue
                    if child.tag in ("h2", "h3", "h4") and "hardware" in child.text().lower():
                        seen_hw_heading = True
                    elif seen_hw_heading and child.tag == "table":
                        hw_table = child
                        break
                if hw_table is not None:
                    break

        if hw_table is None:
            return ""

        lines: list[str] = []
        for tr in hw_table.find_all(tags=("tr",)):
            cells = [c for c in tr.children if isinstance(c, _Node) and c.tag in ("th", "td")]
            if len(cells) != 2:
                continue
            raw_label = re.sub(r"\s+", " ", cells[0].text()).strip().rstrip(":").strip()
            norm_label = _normalize_label(raw_label)
            if not raw_label or re.match(r"^(?:owned\s+)?sample\s*set", norm_label):
                continue
            val_lines = [
                ln.strip()
                for ln in cells[1].text(preserve_newlines=True).splitlines()
                if ln.strip()
            ]
            if not val_lines:
                continue
            val = ", ".join(val_lines)
            lines.append(f"{raw_label}: {val}")

        return "\n".join(lines)

    @classmethod
    def _extract_owned_sample_sets(cls, dom: _Node, base_url: str) -> list[dict[str, str]]:
        containers = dom.find_all(
            classes=cls.PATTERNS["sample_sets_container_classes"]
        ) + dom.find_all(ids=cls.PATTERNS["sample_sets_container_ids"])

        # Fallback: find section/table immediately following a "Sample Sets" heading
        if not containers:
            for node in dom.walk():
                if node.tag in ("section", "div"):
                    heading = node.find_first(tags=("h2", "h3", "h4"))
                    if heading and cls.PATTERNS["sample_sets_heading_pattern"].search(
                        heading.text()
                    ):
                        if node.find_first(tags=("table", "ul", "ol")):
                            containers.append(node)
                            break

        results: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def _add(name: str, producer: str = "", official_url: str = "") -> None:
            name_clean = re.sub(r"\s+", " ", name).strip()
            prod_clean = re.sub(r"\s+", " ", producer).strip()
            url_clean = official_url.strip()
            if not name_clean:
                return
            key = (name_clean.lower(), prod_clean.lower())
            if key in seen:
                return
            seen.add(key)
            results.append(
                {
                    "name": name_clean,
                    "producer": prod_clean,
                    "official_url": url_clean,
                }
            )

        for container in containers:
            tables = [container] if container.tag == "table" else container.find_all(tags=("table",))
            for table in tables:
                rows = table.find_all(tags=("tr",))
                name_idx = 0
                prod_idx = 1
                url_idx = 2
                for row_i, tr in enumerate(rows):
                    ths = [c for c in tr.children if isinstance(c, _Node) and c.tag == "th"]
                    tds = [c for c in tr.children if isinstance(c, _Node) and c.tag == "td"]
                    if row_i == 0 and ths and not tds:
                        headers = [_normalize_label(th.text()) for th in ths]
                        for idx, h in enumerate(headers):
                            if any(k in h for k in ("sample", "organ", "name", "instrument")):
                                name_idx = idx
                            elif any(k in h for k in ("producer", "maker", "vendor", "builder")):
                                prod_idx = idx
                            elif any(k in h for k in ("url", "link", "website", "official")):
                                url_idx = idx
                        continue
                    if not tds:
                        continue
                    name_cell = tds[name_idx] if name_idx < len(tds) else tds[0]
                    name = name_cell.text()
                    producer = tds[prod_idx].text() if prod_idx < len(tds) else ""
                    official_url = ""
                    if url_idx < len(tds):
                        link = tds[url_idx].find_first(tags=("a",))
                        if link and link.attr("href"):
                            official_url = _abs_url(base_url, link.attr("href"))
                        else:
                            cand = tds[url_idx].text()
                            if cand.startswith(("http://", "https://")):
                                official_url = cand
                    if not official_url:
                        link = name_cell.find_first(tags=("a",))
                        if link and link.attr("href"):
                            href = _abs_url(base_url, link.attr("href"))
                            if urlparse(href).hostname != urlparse(base_url).hostname:
                                official_url = href
                    _add(name, producer, official_url)

            if not tables:
                for li in container.find_all(tags=("li",)):
                    name_el = li.find_first(classes=("sample-set-name", "organ-name", "name"))
                    prod_el = li.find_first(classes=("sample-set-producer", "producer", "vendor"))
                    link = li.find_first(tags=("a",))
                    official_url = ""
                    if link and link.attr("href"):
                        href = _abs_url(base_url, link.attr("href"))
                        if urlparse(href).hostname != urlparse(base_url).hostname:
                            official_url = href
                    if name_el:
                        _add(name_el.text(), prod_el.text() if prod_el else "", official_url)
                    else:
                        text = li.text()
                        if "—" in text:
                            left, right = text.split("—", 1)
                            _add(left, right, official_url)
                        elif " - " in text:
                            left, right = text.split(" - ", 1)
                            _add(left, right, official_url)
                        else:
                            _add(text, "", official_url)

        # Legacy Concert Hall Hardware Profile table row: <td><strong>Sample Set(s):</strong></td><td><a href=".../organs/view_organ/...">...</a><br>...</td>
        if not results:
            for tr in dom.find_all(tags=("tr",)):
                cells = [c for c in tr.children if isinstance(c, _Node) and c.tag in ("th", "td")]
                if len(cells) != 2:
                    continue
                norm_label = _normalize_label(cells[0].text())
                if not re.match(r"^(?:owned\s+)?sample\s*set(?:\(s\)|s)?$", norm_label):
                    continue
                val_cell = cells[1]
                links = [a for a in val_cell.find_all(tags=("a",)) if a.text()]
                if links:
                    for a in links:
                        _add(a.text(), "", _abs_url(base_url, a.attr("href")))
                else:
                    for line in val_cell.text(preserve_newlines=True).splitlines():
                        if line.strip():
                            _add(line.strip(), "", "")

        return results

    @classmethod
    def parse_uploads_list(cls, html: str, base_url: str) -> dict[str, Any]:
        """Parse a paginated or 'View All' uploads/recordings list page.

        Returns ``{items: [{external_source_id, title, url, composer_name,
        organ_name, organ_url, period_genre_name, date_text,
        original_published_at}], next_page_url, view_all_url}``.
        """
        dom = _parse_dom(html)
        uploads_scope = dom.find_first(ids=("con_user_uploads",)) or dom
        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        # Detect "View All" link (#view_all_but a) on truncated Latest Uploads page
        view_all_url: str | None = None
        view_all_el = uploads_scope.find_first(ids=("view_all_but",))
        if view_all_el is not None:
            va_link = view_all_el.find_first(tags=("a",))
            if va_link and va_link.attr("href"):
                view_all_url = _abs_url(base_url, va_link.attr("href")) or None
        if not view_all_url:
            for a in uploads_scope.find_all(tags=("a",)):
                abs_href = _abs_url(base_url, a.attr("href"))
                if not abs_href:
                    continue
                if re.search(r"/uploads/view_all(?:[/?#]|$)", abs_href, re.IGNORECASE) or re.match(
                    r"^\s*view\s+all\s*$", a.text(), re.IGNORECASE
                ):
                    view_all_url = abs_href
                    break

        def _extract_date_from_container(container: _Node) -> str:
            time_el = container.find_first(tags=("time",))
            if time_el:
                return time_el.attr("datetime").strip() or time_el.text()
            date_el = container.find_first(classes=cls.PATTERNS["upload_date_classes"])
            if date_el:
                return date_el.text()
            # Look at table cells if container is <tr>
            if container.tag == "tr":
                tds = [c for c in container.children if isinstance(c, _Node) and c.tag == "td"]
                for td in reversed(tds):
                    txt = td.text()
                    if normalize_legacy_date(txt):
                        return txt
            return ""

        def _parse_table_columns(table: _Node) -> dict[str, int]:
            col_map: dict[str, int] = {}
            for tr in table.find_all(tags=("tr",)):
                ths = [c for c in tr.children if isinstance(c, _Node) and c.tag == "th"]
                if not ths:
                    continue
                for idx, th in enumerate(ths):
                    h = _normalize_label(th.text())
                    if not h:
                        continue
                    if "title" in h or "piece" in h:
                        col_map.setdefault("title", idx)
                    elif "composer" in h or "author" in h:
                        col_map.setdefault("composer", idx)
                    elif "organ" in h or "sample" in h or "instrument" in h:
                        col_map.setdefault("organ", idx)
                    elif "genre" in h or "period" in h or "style" in h:
                        col_map.setdefault("genre", idx)
                    elif any(k in h for k in ("added", "uploaded", "date", "published")):
                        col_map.setdefault("date", idx)
                break
            return col_map

        def _parse_table_rows(table: _Node) -> None:
            col_map = _parse_table_columns(table)
            for tr in table.find_all(tags=("tr",)):
                tds = [c for c in tr.children if isinstance(c, _Node) and c.tag == "td"]
                if not tds:
                    continue
                rec_link: _Node | None = None
                rec_id: str | None = None
                rec_url = ""
                for a in tr.find_all(tags=("a",)):
                    abs_href = _abs_url(base_url, a.attr("href"))
                    if not abs_href:
                        continue
                    rid = _match_recording_id(abs_href)
                    if rid:
                        rec_link = a
                        rec_id = rid
                        rec_url = abs_href
                        break
                if not rec_id or rec_id in seen_ids:
                    continue

                title = rec_link.text() if rec_link else ""
                composer_name = ""
                organ_name = ""
                organ_url = ""
                period_genre_name = ""
                date_text = ""

                comp_idx = col_map.get("composer")
                if comp_idx is not None and comp_idx < len(tds):
                    composer_name = tds[comp_idx].text()

                org_idx = col_map.get("organ")
                if org_idx is not None and org_idx < len(tds):
                    org_cell = tds[org_idx]
                    org_link = org_cell.find_first(tags=("a",))
                    if org_link and org_link.text():
                        organ_name = org_link.text()
                        organ_url = _abs_url(base_url, org_link.attr("href"))
                    else:
                        organ_name = org_cell.text()

                genre_idx = col_map.get("genre")
                if genre_idx is not None and genre_idx < len(tds):
                    period_genre_name = tds[genre_idx].text()

                date_idx = col_map.get("date")
                if date_idx is not None and date_idx < len(tds):
                    d_cell = tds[date_idx]
                    t_el = d_cell.find_first(tags=("time",))
                    date_text = (t_el.attr("datetime").strip() if t_el else "") or d_cell.text()
                if not date_text:
                    date_text = _extract_date_from_container(tr)

                seen_ids.add(rec_id)
                items.append(
                    {
                        "external_source_id": rec_id,
                        "title": title or f"Recording {rec_id}",
                        "url": rec_url,
                        "composer_name": composer_name,
                        "organ_name": organ_name,
                        "organ_url": organ_url,
                        "period_genre_name": period_genre_name,
                        "date_text": date_text,
                        "original_published_at": normalize_legacy_date(date_text),
                    }
                )

        # Primary scan: legacy table.view_table inside #con_user_uploads, or any uploads table
        view_tables = uploads_scope.find_all(tags=("table",), classes=("view_table",))
        if view_tables:
            for tbl in view_tables:
                _parse_table_rows(tbl)
        else:
            tables_with_rows = [
                tbl
                for tbl in uploads_scope.find_all(tags=("table",))
                if tbl.find_first(tags=("th",)) is not None
            ]
            for tbl in tables_with_rows:
                _parse_table_rows(tbl)

        # Secondary scan: explicit recording rows/cards/trs/lis (non-table layouts)
        if not items:
            row_candidates = (
                uploads_scope.find_all(classes=cls.PATTERNS["upload_row_classes"])
                or uploads_scope.find_all(tags=("tr", "li", "article"))
            )
            for row in row_candidates:
                rec_link = None
                rec_id = None
                rec_url = ""
                for a in row.find_all(tags=("a",)):
                    abs_href = _abs_url(base_url, a.attr("href"))
                    if not abs_href:
                        continue
                    rid = _match_recording_id(abs_href)
                    if rid:
                        rec_link = a
                        rec_id = rid
                        rec_url = abs_href
                        break
                if not rec_id or rec_id in seen_ids:
                    continue
                title = rec_link.text() if rec_link else ""
                if not title:
                    h = row.find_first(tags=("h2", "h3", "h4"))
                    if h:
                        title = h.text()
                date_text = _extract_date_from_container(row)
                seen_ids.add(rec_id)
                items.append(
                    {
                        "external_source_id": rec_id,
                        "title": title or f"Recording {rec_id}",
                        "url": rec_url,
                        "composer_name": "",
                        "organ_name": "",
                        "organ_url": "",
                        "period_genre_name": "",
                        "date_text": date_text,
                        "original_published_at": normalize_legacy_date(date_text),
                    }
                )

        # Fallback scan: any recording links not wrapped in standard row elements
        if not items:
            for a in dom.find_all(tags=("a",)):
                abs_href = _abs_url(base_url, a.attr("href"))
                if not abs_href:
                    continue
                rid = _match_recording_id(abs_href)
                if not rid or rid in seen_ids:
                    continue
                seen_ids.add(rid)
                parent_date = _extract_date_from_container(a.parent) if a.parent else ""
                items.append(
                    {
                        "external_source_id": rid,
                        "title": a.text() or f"Recording {rid}",
                        "url": abs_href,
                        "composer_name": "",
                        "organ_name": "",
                        "organ_url": "",
                        "period_genre_name": "",
                        "date_text": parent_date,
                        "original_published_at": normalize_legacy_date(parent_date),
                    }
                )

        # Pagination next link
        next_page_url: str | None = None
        for a in dom.find_all(tags=("a",)):
            rel = {r.lower() for r in a.attr("rel").split()}
            if "next" in rel:
                cand = _abs_url(base_url, a.attr("href"))
                if cand:
                    next_page_url = cand
                    break
        if not next_page_url:
            for a in dom.find_all(tags=("a",)):
                if a.has_any_class(cls.PATTERNS["next_page_classes"]):
                    cand = _abs_url(base_url, a.attr("href"))
                    if cand:
                        next_page_url = cand
                        break
        if not next_page_url:
            for a in dom.find_all(tags=("a",)):
                txt = a.text()
                if any(p.search(txt) for p in cls.PATTERNS["next_page_text_patterns"]):
                    cand = _abs_url(base_url, a.attr("href"))
                    if cand:
                        next_page_url = cand
                        break

        return {
            "items": items,
            "next_page_url": next_page_url,
            "view_all_url": view_all_url,
        }

    @classmethod
    def parse_playlists_list(cls, html: str, base_url: str) -> dict[str, Any]:
        """Parse an organist's legacy playlists listing page.

        Returns ``{playlists: [{external_source_id, title, url, piece_count}]}``.
        """
        dom = _parse_dom(html)
        scope = dom.find_first(ids=("con_user_playlists",)) or dom
        table = scope.find_first(tags=("table",), ids=("playlists",)) or scope.find_first(
            tags=("table",)
        )

        playlists: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        if table is not None:
            title_idx = 1
            pieces_idx = 2
            for tr in table.find_all(tags=("tr",)):
                ths = [c for c in tr.children if isinstance(c, _Node) and c.tag == "th"]
                if ths:
                    for idx, th in enumerate(ths):
                        h = _normalize_label(th.text())
                        if "name" in h or "title" in h or "playlist" in h:
                            title_idx = idx
                        elif "piece" in h or "track" in h or "count" in h:
                            pieces_idx = idx
                    continue

                tds = [c for c in tr.children if isinstance(c, _Node) and c.tag == "td"]
                if not tds:
                    continue

                pl_id: str | None = None
                pl_url = ""
                for a in tr.find_all(tags=("a",)):
                    abs_href = _abs_url(base_url, a.attr("href"))
                    if not abs_href:
                        continue
                    pid = _match_playlist_id(abs_href)
                    if pid:
                        pl_id = pid
                        pl_url = abs_href
                        break
                if not pl_id or pl_id in seen_ids:
                    continue

                title = (
                    _extract_cell_text_excluding_notes(tds[title_idx])
                    if title_idx < len(tds)
                    else ""
                )
                piece_count = 0
                if pieces_idx < len(tds):
                    m_cnt = re.search(r"\d+", tds[pieces_idx].text())
                    if m_cnt:
                        piece_count = int(m_cnt.group(0))

                seen_ids.add(pl_id)
                playlists.append(
                    {
                        "external_source_id": pl_id,
                        "title": title or f"Playlist {pl_id}",
                        "url": pl_url,
                        "piece_count": piece_count,
                    }
                )

        return {"playlists": playlists}

    @classmethod
    def parse_playlist_detail(
        cls, html: str, base_url: str, external_id: str | None = None
    ) -> dict[str, Any]:
        """Parse a legacy playlist listen page (``/concerthall/playlist/listen/<id>``).

        Returns ``{external_source_id, title, tracks: [{external_source_id,
        title, artist, audio_url, page_url}]}``.
        """
        dom = _parse_dom(html)
        resolved_id = (
            (str(external_id).strip() if external_id else "")
            or cls.detect_playlist_id(html, dom)
            or ""
        )

        # Title from .playlist_name b (or .playlist_name text / h1 / og:title)
        title = ""
        pl_name_el = dom.find_first(classes=("playlist_name", "playlist-name"))
        if pl_name_el is not None:
            bold = pl_name_el.find_first(tags=("b", "strong"))
            title = (bold.text() if bold else "") or pl_name_el.text()
        if not title:
            h1 = dom.find_first(tags=("h1",))
            if h1:
                title = h1.text()
        if not title:
            title = _find_meta_content(dom, "og:title")

        tracks: list[dict[str, str]] = []
        for raw_track in _extract_zaudio_track_objects(html or ""):
            page_url = _abs_url(base_url, raw_track.get("pageLink", ""))
            audio_url = _abs_url(base_url, raw_track.get("url", ""))
            record_view_url = raw_track.get("recordView", "")

            track_id = _match_recording_id(page_url) if page_url else None
            if not track_id and record_view_url:
                m_rv = re.search(r"/record_view/(\d+)", record_view_url)
                if m_rv:
                    track_id = m_rv.group(1)
            if not track_id and audio_url:
                m_up = re.search(r"/uploads/(\d+)/", audio_url)
                if m_up:
                    track_id = m_up.group(1)

            tracks.append(
                {
                    "external_source_id": track_id or "",
                    "title": raw_track.get("title", "").strip(),
                    "artist": raw_track.get("artist", "").strip(),
                    "audio_url": audio_url,
                    "page_url": page_url,
                }
            )

        return {
            "external_source_id": resolved_id,
            "title": title,
            "tracks": tracks,
        }

    @classmethod
    def parse_recording_detail(
        cls, html: str, base_url: str, external_id: str | None = None
    ) -> dict[str, Any]:
        """Parse a legacy recording detail page into Import API-ready metadata."""
        dom = _parse_dom(html)
        resolved_external_id = (
            str(external_id).strip() if external_id else ""
        ) or cls.detect_recording_id(html, dom) or ""

        # Scope metadata extraction to div.side_containers.details when present so
        # hidden .similar_pieces / .same_piece / .same_organ sidebar divs never pollute fields.
        details_scope = _find_details_container(dom)
        meta_dom = details_scope or dom
        kv = _extract_kv_nodes(meta_dom)
        labels = cls.PATTERNS["recording_field_labels"]

        # Title
        title_node = dom.find_first(classes=cls.PATTERNS["recording_title_classes"])
        if title_node is None:
            section_title = dom.find_first(classes=("section_title", "section-title"))
            if section_title is not None:
                title_node = section_title.find_first(tags=("h1", "h2")) or section_title
        if title_node is None:
            title_node = dom.find_first(tags=("h1",))
        title = title_node.text() if title_node else ""
        if not title:
            og_title = _find_meta_content(dom, "og:title")
            if og_title:
                title = re.sub(
                    r"^concert\s+hall\s+piece\s*:\s*", "", og_title, flags=re.IGNORECASE
                ).strip()
        if not title:
            t_el = dom.find_first(tags=("title",))
            if t_el:
                title = re.split(r"\s*[|\-–—]\s*Contrebombarde", t_el.text(), maxsplit=1)[0].strip()

        # Composer
        comp_node = _lookup_kv_node(kv, labels["composer_name"]) or meta_dom.find_first(
            classes=("composer", "recording-composer")
        )
        composer_name = comp_node.text() if comp_node else ""

        # Catalogue number
        cat_node = _lookup_kv_node(kv, labels["catalogue_number"]) or meta_dom.find_first(
            classes=("catalogue-number", "catalog-number", "opus")
        )
        catalogue_number = cat_node.text() if cat_node else ""
        if not catalogue_number and title:
            m_cat = cls.PATTERNS["catalogue_number_regex"].search(title)
            if m_cat:
                catalogue_number = re.sub(r"\s+", " ", m_cat.group(1)).strip()

        # Sample sets (combining Sample Producer + Sample Set + link href)
        sample_sets: list[dict[str, str]] = []
        prod_node = _lookup_kv_node(kv, labels["sample_producer"])
        sample_producer = prod_node.text() if prod_node else ""
        ss_node = _lookup_kv_node(kv, labels["sample_sets"]) or meta_dom.find_first(
            classes=("recording-sample-set", "sample-set")
        )
        if ss_node:
            links = [a for a in ss_node.find_all(tags=("a",)) if a.text()]
            if links:
                for a in links:
                    sample_sets.append(
                        {
                            "name": a.text(),
                            "producer": sample_producer,
                            "official_url": _abs_url(base_url, a.attr("href")),
                        }
                    )
            else:
                raw_ss = ss_node.text()
                for part in re.split(r"[;\n]|,\s*(?=[A-Z])", raw_ss):
                    name = part.strip()
                    if name:
                        sample_sets.append(
                            {
                                "name": name,
                                "producer": sample_producer,
                                "official_url": "",
                            }
                        )

        # VPO software & version (e.g. "Hauptwerk VIII" -> "Hauptwerk" + "VIII")
        vpo_node = _lookup_kv_node(kv, labels["vpo_software_name"]) or meta_dom.find_first(
            classes=("vpo-software", "software")
        )
        vpo_software_name, vpo_software_version = _split_vpo_software(
            vpo_node.text() if vpo_node else ""
        )

        # Period / Genre
        genre_node = _lookup_kv_node(kv, labels["period_genre_name"]) or meta_dom.find_first(
            classes=("period-genre", "genre", "recording-genre")
        )
        period_genre_name = genre_node.text() if genre_node else ""

        # Acoustics
        ac_node = _lookup_kv_node(kv, labels["acoustics"]) or meta_dom.find_first(
            classes=("acoustics", "reverb")
        )
        acoustics = _normalize_acoustics(ac_node.text() if ac_node else "")

        # Live performance flag
        live_node = _lookup_kv_node(kv, labels["is_live_performance"]) or meta_dom.find_first(
            classes=("live-performance",)
        )
        is_live_performance = _parse_bool_live(live_node.text() if live_node else "")

        # Registration notes
        reg_node = (
            meta_dom.find_first(classes=cls.PATTERNS["registration_classes"])
            or meta_dom.find_first(ids=cls.PATTERNS["registration_ids"])
            or _lookup_kv_node(kv, labels["registration_notes"])
        )
        registration_notes = _section_body_text(reg_node)

        # Description (preserves <br> as \n)
        desc_node = (
            meta_dom.find_first(classes=cls.PATTERNS["description_classes"])
            or meta_dom.find_first(ids=cls.PATTERNS["description_ids"])
            or _lookup_kv_node(kv, labels["description"])
        )
        description = _section_body_text(desc_node)

        # Tags
        tags: list[str] = []
        seen_tags: set[str] = set()
        tags_container = meta_dom.find_first(
            classes=cls.PATTERNS["tags_container_classes"]
        ) or _lookup_kv_node(kv, labels["tags"])
        if tags_container:
            tag_els = tags_container.find_all(tags=("a", "span", "li"))
            candidates = [el.text() for el in tag_els if el.text()] or [
                t.strip() for t in re.split(r"[,;]", tags_container.text()) if t.strip()
            ]
            for tag in candidates:
                clean = tag.lstrip("#").strip()
                if clean and clean.lower() not in seen_tags:
                    seen_tags.add(clean.lower())
                    tags.append(clean)

        # Score URL (IMSLP / sheet music)
        score_url = ""
        score_node = _lookup_kv_node(kv, labels["score_url"])
        if score_node:
            a = score_node.find_first(tags=("a",))
            if a and a.attr("href"):
                score_url = _abs_url(base_url, a.attr("href"))
            else:
                txt = score_node.text()
                if txt.startswith(("http://", "https://")):
                    score_url = txt
        if not score_url:
            for a in dom.find_all(tags=("a",)):
                href = _abs_url(base_url, a.attr("href"))
                if href and _is_score_url(href):
                    score_url = href
                    break

        # YouTube URL
        youtube_url = ""
        yt_node = _lookup_kv_node(kv, labels["youtube_url"])
        if yt_node:
            a = yt_node.find_first(tags=("a",))
            if a and a.attr("href"):
                youtube_url = _normalize_youtube_url(_abs_url(base_url, a.attr("href")))
            else:
                txt = yt_node.text()
                if _is_youtube_url(txt):
                    youtube_url = _normalize_youtube_url(txt)
        if not youtube_url:
            for a in dom.find_all(tags=("a",)):
                href = _abs_url(base_url, a.attr("href"))
                if href and _is_youtube_url(href):
                    youtube_url = _normalize_youtube_url(href)
                    break
        if not youtube_url:
            for iframe in dom.find_all(tags=("iframe",)):
                src = _abs_url(base_url, iframe.attr("src"))
                if src and _is_youtube_url(src):
                    youtube_url = _normalize_youtube_url(src)
                    break

        # Uploader ownership info (used by LegacySiteClient to verify user owns this track)
        uploader_user_id: str | None = None
        uploader_username: str | None = None
        uploader_profile_url: str | None = None
        uploader_node = _lookup_kv_node(kv, labels["uploader_username"]) or meta_dom.find_first(
            classes=cls.PATTERNS["uploader_classes"]
        )
        if uploader_node:
            a = uploader_node.find_first(tags=("a",))
            if a:
                uploader_username = a.text() or None
                href = _abs_url(base_url, a.attr("href"))
                if href:
                    uploader_profile_url = href
                    uploader_user_id = _match_profile_url(href)
            else:
                uploader_username = uploader_node.text() or None
        if not uploader_user_id:
            m_fk_uid = _JS_FK_USER_ID_RE.search(html or "")
            if m_fk_uid and m_fk_uid.group(1) != "0":
                uploader_user_id = m_fk_uid.group(1)
        if uploader_user_id and not uploader_profile_url:
            uploader_profile_url = _abs_url(base_url, f"/concerthall/user/{uploader_user_id}")

        # Original published date (explicit row, <time>, or parenthesized date in Uploaded by cell)
        raw_date = ""
        date_node = _lookup_kv_node(kv, labels["original_published_at"])
        if date_node:
            time_el = date_node.find_first(tags=("time",))
            raw_date = (time_el.attr("datetime").strip() if time_el else "") or date_node.text()
        if not raw_date:
            time_el = meta_dom.find_first(tags=("time",))
            if time_el:
                raw_date = time_el.attr("datetime").strip() or time_el.text()
        original_published_at = normalize_legacy_date(raw_date)
        if not original_published_at and uploader_node is not None:
            uploader_text = uploader_node.text()
            for paren_match in re.finditer(r"\(([^)]+)\)", uploader_text):
                parsed_dt = normalize_legacy_date(paren_match.group(1))
                if parsed_dt:
                    original_published_at = parsed_dt
                    break
            if not original_published_at:
                original_published_at = normalize_legacy_date(uploader_text)

        # Cover image URL (.piece_cover background-image preferred over og:image thumbnail)
        cover_url = cls._extract_cover_url(dom, base_url)

        # Audio URL & filename
        audio_url, audio_filename = cls._extract_audio_asset(
            dom, html, base_url, resolved_external_id
        )

        # MIDI URL & filename
        midi_url, midi_filename = cls._extract_midi_asset(dom, base_url, resolved_external_id)

        return {
            "external_source_id": resolved_external_id,
            "title": title,
            "composer_name": composer_name,
            "catalogue_number": catalogue_number,
            "period_genre_name": period_genre_name,
            "sample_sets": sample_sets,
            "vpo_software_name": vpo_software_name,
            "vpo_software_version": vpo_software_version,
            "acoustics": acoustics,
            "is_live_performance": is_live_performance,
            "registration_notes": registration_notes,
            "description": description,
            "tags": tags,
            "score_url": score_url,
            "youtube_url": youtube_url,
            "original_published_at": original_published_at,
            "audio_url": audio_url,
            "audio_filename": audio_filename,
            "midi_url": midi_url,
            "midi_filename": midi_filename,
            "cover_url": cover_url,
            "uploader_user_id": uploader_user_id,
            "uploader_username": uploader_username,
            "uploader_profile_url": uploader_profile_url,
        }

    @classmethod
    def _extract_cover_url(cls, dom: _Node, base_url: str) -> str:
        cover_node = dom.find_first(
            classes=("piece_cover", "piece-cover", "recording-cover", "album-art")
        )
        if cover_node is not None:
            style = cover_node.attr("style")
            if style:
                m = _CSS_BG_URL_RE.search(style)
                if m:
                    url = _abs_url(base_url, m.group(1))
                    if url:
                        return url
            if cover_node.tag == "img" and cover_node.attr("src"):
                url = _abs_url(base_url, cover_node.attr("src"))
                if url:
                    return url
            img = cover_node.find_first(tags=("img",))
            if img and img.attr("src"):
                url = _abs_url(base_url, img.attr("src"))
                if url:
                    return url

        og_image = _find_meta_content(dom, "og:image")
        if og_image:
            return _abs_url(base_url, og_image)
        return ""

    @classmethod
    def _extract_audio_asset(
        cls, dom: _Node, html: str, base_url: str, external_id: str
    ) -> tuple[str | None, str | None]:
        audio_exts = cls.PATTERNS["audio_extensions"]
        audio_ids = frozenset(i.lower() for i in cls.PATTERNS["audio_link_ids"])

        # 1. Explicit audio download links (prefer original downloadable file over stream preview)
        for a in dom.find_all(tags=("a",)):
            if a.element_id in audio_ids or a.has_any_class(cls.PATTERNS["audio_link_classes"]):
                href = _abs_url(base_url, a.attr("href"))
                if href:
                    fname = _filename_from_url(
                        href, a.attr("download"), f"recording_{external_id}.mp3"
                    )
                    return href, fname

        # 2. Any <a> pointing directly to an audio file extension
        for a in dom.find_all(tags=("a",)):
            href = _abs_url(base_url, a.attr("href"))
            if not href or _is_ignored_audio_url(href):
                continue
            path_l = urlparse(href).path.lower()
            if any(path_l.endswith(ext) for ext in audio_exts):
                fname = _filename_from_url(href, a.attr("download"), f"recording_{external_id}.mp3")
                return href, fname

        # 3. <audio> or <audio><source> elements (skipping CometChat notification sounds)
        for audio_el in dom.find_all(tags=("audio",)):
            src = _abs_url(base_url, audio_el.attr("src"))
            if src and not _is_ignored_audio_url(src):
                fname = _filename_from_url(src, "", f"recording_{external_id}.mp3")
                return src, fname
            for src_el in audio_el.find_all(tags=("source",)):
                src = _abs_url(base_url, src_el.attr("src"))
                if src and not _is_ignored_audio_url(src):
                    fname = _filename_from_url(src, "", f"recording_{external_id}.mp3")
                    return src, fname

        # 4. Inline zAudio JS player configuration fallback
        m_zaudio = re.search(
            r"""new\s+zAudio\s*\(.*?url\s*:\s*['"]([^'"]+)['"]""",
            html or "",
            re.IGNORECASE | re.DOTALL,
        )
        if m_zaudio:
            src = _abs_url(base_url, m_zaudio.group(1))
            if src and not _is_ignored_audio_url(src):
                fname = _filename_from_url(src, "", f"recording_{external_id}.mp3")
                return src, fname

        return None, None

    @classmethod
    def _extract_midi_asset(
        cls, dom: _Node, base_url: str, external_id: str
    ) -> tuple[str | None, str | None]:
        midi_exts = cls.PATTERNS["midi_extensions"]

        # 1. Explicit MIDI download class
        for a in dom.find_all(tags=("a",)):
            if a.has_any_class(cls.PATTERNS["midi_link_classes"]):
                href = _abs_url(base_url, a.attr("href"))
                if href:
                    fname = _filename_from_url(
                        href, a.attr("download"), f"recording_{external_id}.mid"
                    )
                    return href, fname

        # 2. Any <a> pointing to .mid / .midi
        for a in dom.find_all(tags=("a",)):
            href = _abs_url(base_url, a.attr("href"))
            if not href:
                continue
            path_l = urlparse(href).path.lower()
            if any(path_l.endswith(ext) for ext in midi_exts):
                fname = _filename_from_url(href, a.attr("download"), f"recording_{external_id}.mid")
                return href, fname

        return None, None

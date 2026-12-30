"""Safe Markdown rendering and TL0 external-link guard."""
from __future__ import annotations

import html
import re

import markdown
import nh3

ALLOWED_TAGS: set[str] = {
    "p",
    "br",
    "strong",
    "em",
    "u",
    "del",
    "blockquote",
    "ul",
    "ol",
    "li",
    "h2",
    "h3",
    "h4",
    "code",
    "pre",
    "a",
    "hr",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
}

ALLOWED_ATTRIBUTES: dict[str, set[str]] = {
    "a": {"href", "title"},
}

ALLOWED_URL_SCHEMES: set[str] = {"http", "https", "mailto"}

_MD_LINK_RE = re.compile(
    r"\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)",
    re.IGNORECASE,
)
_MD_REF_DEF_RE = re.compile(
    r"(?m)^\s*\[([^\]]+)\]:\s*<?([^\s>]+)>?(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*$"
)
_ANGLE_LINK_RE = re.compile(r"<([^>\s]+)>")
_HTML_ANCHOR_RE = re.compile(r"<a\b[^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_BARE_URL_RE = re.compile(r"(?:https?://|mailto:)[^\s<>()\"']+", re.IGNORECASE)
_RENDERED_ANCHOR_RE = re.compile(r"<a\b", re.IGNORECASE)


def _looks_like_link_target(target: str) -> bool:
    unescaped = html.unescape(target or "").strip().lower()
    return (
        unescaped.startswith(("http://", "https://", "mailto:", "//"))
        or "://" in unescaped
        or ("@" in unescaped and "." in unescaped.split("@", 1)[-1])
    )


def render_markdown(text: str) -> str:
    """Convert Markdown to HTML and strictly sanitize with nh3."""
    if not text:
        return ""
    raw_html = markdown.markdown(
        text,
        extensions=["fenced_code", "tables", "nl2br", "sane_lists"],
        output_format="html",
    )
    return nh3.clean(
        raw_html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        url_schemes=ALLOWED_URL_SCHEMES,
        link_rel="noopener noreferrer nofollow",
        strip_comments=True,
    )


def _is_tl0_restricted(user) -> bool:
    if user is None or not getattr(user, "is_authenticated", False):
        return True
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return False
    if getattr(user, "is_moderator", False):
        return False
    role = getattr(user, "role", "")
    if role in ("admin", "moderator"):
        return False
    trust_level = getattr(user, "trust_level", 0)
    return int(trust_level) <= 0


def strip_external_links_if_tl0(user, text: str) -> tuple[bool, str]:
    """Check if a TL0 user included external links (including entity-obfuscated or mailto) and strip them.

    Returns ``(had_links, sanitized_text)``.
    """
    if not text or not _is_tl0_restricted(user):
        return False, text or ""

    had_links = False

    def _replace_md_link(match: re.Match) -> str:
        nonlocal had_links
        label = (match.group(1) or "").strip()
        target = match.group(2) or ""
        if not _looks_like_link_target(target):
            return match.group(0)
        had_links = True
        return f"{label} [link removed]" if label else "[link removed]"

    def _replace_ref_def(match: re.Match) -> str:
        nonlocal had_links
        target = match.group(2) or ""
        if not _looks_like_link_target(target):
            return match.group(0)
        had_links = True
        return "[link removed]"

    def _replace_angle_link(match: re.Match) -> str:
        nonlocal had_links
        inner = match.group(1) or ""
        if not _looks_like_link_target(inner):
            return match.group(0)
        had_links = True
        return "[link removed]"

    def _replace_html_anchor(match: re.Match) -> str:
        nonlocal had_links
        had_links = True
        label = re.sub(r"<[^>]+>", "", match.group(1) or "").strip()
        return f"{label} [link removed]" if label else "[link removed]"

    cleaned = _HTML_ANCHOR_RE.sub(_replace_html_anchor, text)
    cleaned = _MD_LINK_RE.sub(_replace_md_link, cleaned)
    cleaned = _MD_REF_DEF_RE.sub(_replace_ref_def, cleaned)
    cleaned = _ANGLE_LINK_RE.sub(_replace_angle_link, cleaned)

    if _BARE_URL_RE.search(cleaned):
        had_links = True
        cleaned = _BARE_URL_RE.sub("[link removed]", cleaned)

    # Defense-in-depth: inspect rendered HTML for any remaining <a ...> tags
    # (catches exotic HTML-entity obfuscation, multiline links, or reference tricks).
    rendered = render_markdown(cleaned)
    if _RENDERED_ANCHOR_RE.search(rendered):
        had_links = True
        # Strip any remaining Markdown links/definitions/autolinks unconditionally
        cleaned = re.sub(
            r"\[([^\]]*)\]\([^)]*\)",
            lambda m: f"{m.group(1).strip()} [link removed]" if m.group(1).strip() else "[link removed]",
            cleaned,
        )
        cleaned = _MD_REF_DEF_RE.sub("[link removed]", cleaned)
        cleaned = _HTML_ANCHOR_RE.sub(_replace_html_anchor, cleaned)
        cleaned = re.sub(r"<[^>]+>", "[link removed]", cleaned)
        if _RENDERED_ANCHOR_RE.search(render_markdown(cleaned)):
            # Final fallback: strip anchor markup from rendered HTML to guarantee zero <a> tags
            cleaned = re.sub(r"<a\b[^>]*>(.*?)</a>", r"\1 [link removed]", rendered, flags=re.IGNORECASE | re.DOTALL)
            cleaned = re.sub(r"<[^>]+>", "", cleaned)
            cleaned = html.unescape(cleaned).strip()

    return had_links, cleaned

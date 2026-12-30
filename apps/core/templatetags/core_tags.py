"""Template tags and filters for sanitized Markdown, durations, and file sizes."""
from __future__ import annotations

import math

from django import template
from django.utils.safestring import mark_safe

from apps.core.markdown_utils import render_markdown

register = template.Library()


@register.filter(name="markdown_html")
def markdown_html(value: str | None) -> str:
    """Render sanitized Markdown as safe HTML."""
    return mark_safe(render_markdown(value or ""))


@register.filter(name="duration_fmt")
def duration_fmt(seconds) -> str:
    """Format seconds as m:ss or h:mm:ss."""
    if seconds is None or seconds == "":
        return "0:00"
    try:
        val = float(seconds)
        if not math.isfinite(val):
            return "0:00"
        total = max(0, int(round(val)))
    except (ValueError, TypeError, OverflowError):
        return "0:00"

    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


@register.filter(name="filesize_fmt")
def filesize_fmt(num_bytes) -> str:
    """Format a byte count into a human-readable file size."""
    if num_bytes is None or num_bytes == "":
        return "0 B"
    try:
        size = float(num_bytes)
        if not math.isfinite(size):
            return "0 B"
    except (ValueError, TypeError, OverflowError):
        return "0 B"
    if size < 0:
        size = 0.0

    units = ("B", "KB", "MB", "GB", "TB")
    idx = 0
    while size >= 1024.0 and idx < len(units) - 1:
        size /= 1024.0
        idx += 1

    if idx == 0:
        return f"{int(size)} B"
    if size >= 100:
        return f"{size:.0f} {units[idx]}"
    if size >= 10:
        return f"{size:.1f} {units[idx]}"
    return f"{size:.2f} {units[idx]}"

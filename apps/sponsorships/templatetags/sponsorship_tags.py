"""Template tags for rendering non-profit supporter tier badges."""
from __future__ import annotations

from django import template

register = template.Library()

BADGE_COLOR_STYLES: dict[str, str] = {
    "gold": "background: #fbf4e6; color: #7c5218; border: 1px solid rgba(180, 131, 62, 0.48);",
    "burgundy": "background: #f7ebed; color: #7c2d36; border: 1px solid rgba(124, 45, 54, 0.38);",
    "emerald": "background: #e9f6f0; color: #16593e; border: 1px solid rgba(31, 111, 80, 0.38);",
    "sapphire": "background: #eaf1fb; color: #1d4b8f; border: 1px solid rgba(29, 75, 143, 0.38);",
}


@register.inclusion_tag("sponsorships/partials/supporter_badge.html")
def supporter_badge(user=None, tier=None) -> dict:
    """Render a supporter pill badge for ``user`` (or a direct ``tier`` preview).

    Renders nothing when the user has no active or grace-period supporter tier.
    """
    resolved_tier = tier
    if resolved_tier is None and user is not None:
        if getattr(user, "is_authenticated", True) and getattr(user, "pk", None) is not None:
            resolved_tier = getattr(user, "active_supporter_tier", None)

    style = ""
    if resolved_tier is not None:
        color_key = str(getattr(resolved_tier, "badge_color", "gold") or "gold").lower()
        style = BADGE_COLOR_STYLES.get(color_key, BADGE_COLOR_STYLES["gold"])

    return {
        "tier": resolved_tier,
        "badge_style": style,
    }

"""Template tags for curated reaction bars."""
from __future__ import annotations

from django import template

from apps.interactions.services import get_reaction_items

register = template.Library()


@register.inclusion_tag("interactions/partials/reaction_bar.html", takes_context=True)
def reaction_bar(context, target_type: str, target_id) -> dict:
    """Render the curated reaction pill bar for a recording, sample set, or forum post."""
    request = context.get("request")
    user = getattr(request, "user", None) if request is not None else context.get("user")
    target_id_str = str(target_id or "")
    items = get_reaction_items(target_type, target_id_str, user=user)
    return {
        "target_type": target_type,
        "target_id": target_id_str,
        "items": items,
        "user": user,
        "request": request,
    }

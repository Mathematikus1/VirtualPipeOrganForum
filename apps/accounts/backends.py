"""Custom authentication backends enforcing active, non-banned, non-deleted accounts."""
from __future__ import annotations

from django.contrib.auth.backends import ModelBackend


class ActiveNotBannedModelBackend(ModelBackend):
    """Reject authentication for inactive, banned, or soft-deleted user accounts."""

    def user_can_authenticate(self, user) -> bool:
        return (
            bool(getattr(user, "is_active", False))
            and not bool(getattr(user, "is_banned", False))
            and getattr(user, "deleted_at", None) is None
        )

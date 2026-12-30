"""URL routes for apps.core."""
from django.urls import path

from apps.core import consistency_views, views

app_name = "core"

urlpatterns = [
    path("healthz/", views.healthz_view, name="healthz"),
    path("altcha/challenge/", views.altcha_challenge_view, name="altcha_challenge"),
    path("moderation/", views.moderation_queue_view, name="moderation_queue"),
    path(
        "moderation/<uuid:item_id>/resolve/",
        views.moderation_resolve_view,
        name="moderation_resolve",
    ),
    path(
        "moderation/nuke/<str:user_id>/",
        views.moderation_nuke_user_view,
        name="moderation_nuke_user",
    ),
    path(
        "moderation/restore/<str:user_id>/",
        views.moderation_restore_user_view,
        name="moderation_restore_user",
    ),
    path("audit-log/", views.audit_log_view, name="audit_log"),
    path("consistency/", consistency_views.consistency_dashboard_view, name="consistency_dashboard"),
    path(
        "consistency/trigger/",
        consistency_views.consistency_trigger_view,
        name="consistency_trigger",
    ),
    path("flag/", views.flag_content_view, name="flag_content"),
    path("set-language/", views.set_language_view, name="set_language"),
]

"""URL routing for the token-authenticated legacy import API (/api/v1/import/)."""
from __future__ import annotations

from django.urls import path

from apps.importer import api_views

app_name = "importer_api"

urlpatterns = [
    path("status/", api_views.api_status, name="status"),
    path("profile/", api_views.api_import_profile, name="profile"),
    path("playlists/", api_views.api_import_playlist, name="playlist_import"),
    path("recordings/init/", api_views.api_import_recording_init, name="recording_init"),
    path(
        "recordings/<uuid:pk>/complete/",
        api_views.api_import_recording_complete,
        name="recording_complete",
    ),
]

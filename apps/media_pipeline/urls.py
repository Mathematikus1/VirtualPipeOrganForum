"""URL routing for the media pipeline application."""
from __future__ import annotations

from django.urls import path

from apps.media_pipeline import views

app_name = "media_pipeline"

urlpatterns = [
    path("local-upload/<str:token>/", views.local_upload_view, name="local_upload"),
    path("stream/<path:object_key>", views.local_stream_view, name="local_stream"),
    path("jobs/<uuid:recording_id>/status/", views.job_status_view, name="job_status"),
]

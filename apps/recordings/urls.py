"""URL routes for Concert Hall, Search, Charts, Upload Studio, Recordings, Recitals, and Playlists."""
from __future__ import annotations

from django.urls import path

from apps.recordings import stats_views, views

app_name = "recordings"

urlpatterns = [
    path("", views.home, name="home"),
    path("search/", views.search, name="search"),
    path("charts/", views.charts, name="charts"),
    # Statistics & Timelines
    path("stats/", stats_views.stats_overview, name="stats_overview"),
    path("stats/my-music/", stats_views.stats_my_music, name="stats_my_music"),
    path("stats/sample-sets/", stats_views.stats_sample_sets, name="stats_sample_sets"),
    path("stats/global/", stats_views.stats_global, name="stats_global"),
    path(
        "stats/recording/<uuid:pk>/",
        stats_views.stats_recording_detail,
        name="stats_recording_detail",
    ),
    path(
        "stats/sample-set/<slug:slug>/",
        stats_views.stats_sample_set_detail,
        name="stats_sample_set_detail",
    ),
    path("upload/", views.upload_page, name="upload_page"),
    # Direct-to-storage upload API
    path("recordings/api/upload/init/", views.api_upload_init, name="api_upload_init"),
    path(
        "recordings/api/upload/<uuid:pk>/complete/",
        views.api_upload_complete,
        name="api_upload_complete",
    ),
    # Recording detail & actions
    path("recordings/<uuid:pk>/", views.detail, name="detail"),
    path("recordings/<uuid:pk>/edit/", views.edit_recording, name="edit_recording"),
    path("recordings/<uuid:pk>/play/", views.record_play, name="record_play"),
    path("recordings/<uuid:pk>/delete/", views.delete_recording, name="delete_recording"),
    path("recordings/<uuid:pk>/flag/", views.flag_recording, name="flag_recording"),
    path(
        "recordings/<uuid:pk>/start-discussion/",
        views.start_discussion,
        name="start_discussion",
    ),
    # Recitals (Multi-Movement Works / Albums)
    path("recitals/", views.recital_list, name="recital_list"),
    path("recitals/new/", views.recital_create, name="recital_create"),
    path("recitals/<uuid:pk>/", views.recital_detail, name="recital_detail"),
    path("recitals/<uuid:pk>/add-item/", views.recital_add_item, name="recital_add_item"),
    path(
        "recitals/<uuid:pk>/remove-item/<int:item_id>/",
        views.recital_remove_item,
        name="recital_remove_item",
    ),
    # Playlists
    path("playlists/", views.playlist_list, name="playlist_list"),
    path("playlists/new/", views.playlist_create, name="playlist_create"),
    path("playlists/<uuid:pk>/", views.playlist_detail, name="playlist_detail"),
    path("playlists/add-item/", views.playlist_add_item, name="playlist_add_item"),
    path(
        "playlists/<uuid:pk>/remove-item/<int:item_id>/",
        views.playlist_remove_item,
        name="playlist_remove_item",
    ),
]

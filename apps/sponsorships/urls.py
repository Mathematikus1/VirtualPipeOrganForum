"""URL routes for the sponsorships app."""
from __future__ import annotations

from django.urls import path

from apps.sponsorships import views

app_name = "sponsorships"

urlpatterns = [
    path("", views.support_page, name="support_page"),
    path("webhooks/<str:provider>/", views.webhook_endpoint, name="webhook"),
]

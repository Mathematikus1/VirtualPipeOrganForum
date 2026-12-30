"""URL routing for the Personal Import Token & Migration Dashboard (/import/)."""
from __future__ import annotations

from django.urls import path

from apps.importer import views

app_name = "importer"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("tokens/create/", views.token_create, name="token_create"),
    path("tokens/<uuid:pk>/revoke/", views.token_revoke, name="token_revoke"),
]

"""URL routing for the catalog app (sample sets and composers)."""
from django.urls import path

from apps.catalog import views

app_name = "catalog"

urlpatterns = [
    path("sample-sets/", views.sample_set_list, name="sample_set_list"),
    path("sample-sets/new/", views.sample_set_create, name="sample_set_create"),
    path("sample-sets/<slug:slug>/", views.sample_set_detail, name="sample_set_detail"),
    path("sample-sets/<slug:slug>/edit/", views.sample_set_edit, name="sample_set_edit"),
    path(
        "sample-sets/<slug:slug>/toggle-own/",
        views.sample_set_toggle_own,
        name="sample_set_toggle_own",
    ),
    path("sample-sets/<slug:slug>/merge/", views.sample_set_merge, name="sample_set_merge"),
    path("composers/", views.composer_list, name="composer_list"),
    path("composers/new/", views.composer_create, name="composer_create"),
    path("curation/freetext/", views.freetext_curation_view, name="freetext_curation"),
    path("curation/freetext/promote/", views.freetext_promote_view, name="freetext_promote"),
    path("curation/freetext/merge/", views.freetext_merge_view, name="freetext_merge"),
]

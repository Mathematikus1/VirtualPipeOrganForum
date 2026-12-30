"""URL routes for the community forum app."""
from django.urls import path

from apps.forum import views

app_name = "forum"

urlpatterns = [
    path("", views.index, name="index"),
    path("c/<slug:slug>/", views.category_detail, name="category_detail"),
    path("new/", views.topic_create, name="topic_create"),
    path("t/<uuid:pk>/", views.topic_detail, name="topic_detail"),
    path("t/<uuid:pk>/reply/", views.post_reply, name="post_reply"),
    path("t/<uuid:pk>/moderate/", views.topic_moderate, name="topic_moderate"),
    path("p/<uuid:pk>/delete/", views.post_delete, name="post_delete"),
]

"""URL configuration for apps.interactions."""
from django.urls import path

from apps.interactions import views

app_name = "interactions"

urlpatterns = [
    path("react/", views.toggle_reaction_view, name="toggle_reaction"),
    path("notifications/", views.notification_list, name="notification_list"),
    path("notifications/mark-read/", views.notifications_mark_read, name="notifications_mark_read"),
    path("messages/", views.dm_inbox, name="dm_inbox"),
    path("messages/new/", views.dm_compose, name="dm_compose"),
    path("messages/with/<str:username>/", views.dm_thread, name="dm_thread"),
]

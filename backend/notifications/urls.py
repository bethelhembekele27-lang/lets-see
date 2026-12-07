from django.urls import path

from . import views

urlpatterns = [
    path("me/devices/", views.DevicesView.as_view()),
    path("me/notifications/", views.NotificationsView.as_view()),
    path("me/notifications/unread/", views.UnreadView.as_view()),
    path("me/notifications/read/", views.MarkReadView.as_view()),
    path("me/notification-preferences/", views.PreferencesView.as_view()),
]
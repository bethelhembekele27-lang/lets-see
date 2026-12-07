from django.urls import path

from . import views, viewing

urlpatterns = [
    path("conversations/", views.ConversationsView.as_view()),
    path("conversations/<uuid:conversation_id>/", views.ConversationView.as_view()),
    path("conversations/<uuid:conversation_id>/messages/", views.MessagesView.as_view()),
    path("conversations/<uuid:conversation_id>/read/", views.ReadView.as_view()),
    path("messages/<uuid:message_id>/", views.MessageItemView.as_view()),
    path("me/unread/", views.UnreadView.as_view()),

    path("listings/<uuid:listing_id>/viewing-requests/",
         viewing.ViewingRequestsView.as_view()),
    path("viewing-requests/<uuid:request_id>/", viewing.ViewingRequestItemView.as_view()),
    path("me/viewing-requests/", viewing.MyViewingRequestsView.as_view()),
]
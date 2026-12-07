from django.urls import path

from . import events, views

urlpatterns = [
    path("events/", events.EventsView.as_view()),

    path("me/saved/", views.SavedListView.as_view()),
    path("me/saved/ids/", views.SavedIdsView.as_view()),
    path("me/saved/<uuid:listing_id>/", views.SavedItemView.as_view()),

    path("me/compare/", views.CompareView.as_view()),
    path("me/compare/<uuid:listing_id>/", views.CompareItemView.as_view()),

    path("me/recently-viewed/", views.RecentlyViewedView.as_view()),

    path("me/following/", views.FollowingView.as_view()),
    path("follows/users/<uuid:user_id>/", views.FollowUserView.as_view()),

    path("me/saved-searches/", views.SavedSearchesView.as_view()),
    path("me/saved-searches/<uuid:search_id>/", views.SavedSearchItemView.as_view()),

    path("me/listings/<uuid:listing_id>/stats/", views.ListingStatsView.as_view()),
]
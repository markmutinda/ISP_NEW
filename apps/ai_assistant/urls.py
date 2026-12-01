from django.urls import path

from . import views

app_name = "ai_assistant"

urlpatterns = [
    path("status/", views.StatusView.as_view(), name="status"),
    path("chat/", views.ChatView.as_view(), name="chat"),
    path("conversations/", views.ConversationListView.as_view(), name="conversations"),
    path("conversations/<str:pk>/", views.ConversationDetailView.as_view(), name="conversation-detail"),
    path("insights/", views.InsightListView.as_view(), name="insights"),
    path("insights/<str:insight_id>/dismiss/", views.InsightDismissView.as_view(), name="insight-dismiss"),
    path("feedback/", views.FeedbackView.as_view(), name="feedback"),
]

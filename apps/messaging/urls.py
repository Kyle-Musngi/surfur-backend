from django.urls import path
from . import views, complaints

urlpatterns = [
    path('complaints/', complaints.ComplaintList.as_view()),
    path('complaints/stats/', complaints.ComplaintStats.as_view()),
    path('complaints/evidence/<uuid:pk>/', complaints.EvidenceDownload.as_view()),
    path('complaints/<uuid:pk>/', complaints.ComplaintDetail.as_view()),
    path('user-conversations/<uuid:pk>/block/', complaints.BlockConversation.as_view()),
    path('conversations/', views.ConversationListCreateView.as_view(), name='messaging_conversations'),
    path('conversations/<uuid:pk>/', views.ConversationDetailView.as_view(), name='messaging_conversation_detail'),
    path('conversations/<uuid:pk>/messages/', views.ConversationMessagesView.as_view(), name='messaging_messages'),
    path('conversations/<uuid:pk>/mark-read/', views.ConversationMarkReadView.as_view(), name='messaging_mark_read'),
    path('unread-count/', views.UnreadCountView.as_view(), name='messaging_unread_count'),
    path('attachments/<uuid:pk>/', views.MessageAttachmentDownloadView.as_view(), name='messaging_attachment_download'),
    # User-to-Shelter Private Messaging (Fix 24)
    path('user-conversations/', views.UserConversationListCreateView.as_view(), name='user_messaging_conversations'),
    path('user-conversations/<uuid:pk>/', views.UserConversationDetailView.as_view(), name='user_messaging_conversation_detail'),
    path('user-conversations/<uuid:pk>/messages/', views.UserConversationMessagesView.as_view(), name='user_messaging_messages'),
    path('user-conversations/<uuid:pk>/mark-read/', views.UserConversationMarkReadView.as_view(), name='user_messaging_mark_read'),
    path('user-conversations/<uuid:pk>/archive/', views.UserConversationArchiveView.as_view(), name='user_messaging_archive'),
    path('user-conversations/<uuid:pk>/report/', views.UserConversationReportView.as_view(), name='user_messaging_report'),
    path('user-unread-count/', views.UserUnreadCountView.as_view(), name='user_messaging_unread_count'),
]

from django.urls import path
from . import views

urlpatterns = [
    path('dataset/', views.dataset, name='retention-dataset'),
    path('hotspot-dataset/', views.hotspot_dataset, name='retention-hotspot-dataset'),
    path('chase/', views.chase_collection, name='retention-chase'),
    path('chase/<int:pk>/', views.chase_detail, name='retention-chase-detail'),
    path('activity/', views.activity_collection, name='retention-activity'),
    path('gifts/', views.gift_collection, name='retention-gifts'),
    path('messages/', views.message_collection, name='retention-messages'),
    path('campaigns/', views.campaign_collection, name='retention-campaigns'),
    path('playbooks/<str:key>/', views.playbook_detail, name='retention-playbook'),
]

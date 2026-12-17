from django.urls import path

from . import views

app_name = 'dayparting'

urlpatterns = [
    path('', views.overview, name='overview'),
    path('api/overview/', views.api_overview, name='api_overview'),
    path('campaign/<str:mp>/<str:campaign_id>/', views.campaign, name='campaign'),
    path('api/campaign/<str:mp>/<str:campaign_id>/', views.api_campaign, name='api_campaign'),
    path('api/schedule/<str:mp>/<str:campaign_id>/', views.api_schedule, name='api_schedule'),
    path('api/schedule/<str:mp>/<str:campaign_id>/recommend/', views.api_schedule_recommend, name='api_schedule_recommend'),
    path('api/schedule/<str:mp>/<str:campaign_id>/save/', views.api_schedule_save, name='api_schedule_save'),
    path('api/schedule/<str:mp>/<str:campaign_id>/activate/', views.api_schedule_activate, name='api_schedule_activate'),
    path('api/schedule/<str:mp>/<str:campaign_id>/pause/', views.api_schedule_pause, name='api_schedule_pause'),
    path('api/changes/<str:mp>/<str:campaign_id>/', views.api_changes, name='api_changes'),
    path('api/control/', views.api_control, name='api_control'),
]

from django.urls import path

from . import views

app_name = 'dayparting'

urlpatterns = [
    path('', views.overview, name='overview'),
    path('api/overview/', views.api_overview, name='api_overview'),
    path('campaign/<str:mp>/<str:campaign_id>/', views.campaign, name='campaign'),
    path('api/campaign/<str:mp>/<str:campaign_id>/', views.api_campaign, name='api_campaign'),
]

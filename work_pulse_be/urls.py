from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path, include
from rest_framework_simplejwt.views import TokenRefreshView

urlpatterns = [
    path('admin/', admin.site.urls),

    # JWT Authentication. Sign-in is /api/login/ (users.views.EmailLoginView, rate limited); the plain
    # TokenObtainPairView route was a second, unthrottled way to guess passwords and is gone.
    path('api/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),

    # Core App
    path('api/core/', include('core.urls')),

    # Users
    path('api/', include('users.urls')),

    # Workspaces
    path('api/', include('workspaces.urls')),

    # Workspace Assets
    path("api/assets/", include("organization_asset.urls")),

    # Clients
    path('api/', include('clients.urls')),

    # Projects
    path('api/', include('projects.urls')),

    # Tasks
    path('api/', include('tasks.urls')),

    # Time Entries
    path('api/', include('time_entries.urls')),

    # Approvals
    path('api/', include('approvals.urls')),

    # Time Off
    path('api/', include('time_off.urls')),

    # Tags
    path('api/', include('tags.urls')),

    # Reports (existing)
    path("api/reports/", include("reports.urls")),

    # Envision GEO Reports
    path("api/reports/envision/", include("reports.envision_urls")),

    # User Permissions
    path("api/", include("user_permissions.urls")),

    # Notifications (the bell)
    path("api/", include("notifications.urls")),
    path("api/", include("purchase_orders.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

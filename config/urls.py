"""Root URL configuration for Virtual Pipe Organ."""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("core/", include("apps.core.urls")),
    path("accounts/", include("apps.accounts.urls")),
    path("media-pipeline/", include("apps.media_pipeline.urls")),
    path("catalog/", include("apps.catalog.urls")),
    path("forum/", include("apps.forum.urls")),
    path("interactions/", include("apps.interactions.urls")),
    path("import/", include("apps.importer.urls")),
    path("api/v1/import/", include("apps.importer.api_urls")),
    path("support/", include("apps.sponsorships.urls")),
    path("", include("apps.recordings.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

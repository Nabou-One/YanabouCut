from django.contrib import admin
from django.urls import path
from indexation.views import (
    download_site_json,
    index,
    job_status_api,
    retry_drive,
    run_queued,
    videos_delete,
    videos_download_file,
    videos_page,
)

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', index, name='home'),
    path('telecharger-json/', download_site_json, name='download-json'),
    path('etat-traitement/', job_status_api, name='job-status'),
    path('reessayer-drive/', retry_drive, name='retry-drive'),
    path('lancer-file/', run_queued, name='run-queue'),
    path('videos/', videos_page, name='videos'),
    path('videos/<int:account>/', videos_page, name='videos_account'),
    path('videos/<int:account>/supprimer/', videos_delete, name='videos-delete'),
    path('videos/<int:account>/telecharger/<str:file_id>/', videos_download_file, name='videos-download-file'),
]

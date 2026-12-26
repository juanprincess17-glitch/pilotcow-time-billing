from .transfer import export, setup
from django.contrib.auth.views import PasswordChangeView
from django.urls import path
from django.contrib.auth.views import LoginView, LogoutView
from log.views import home
from log.clickup import preview

from log.learning import activity
from log.timer import quick
from log.notifications import inbox
urlpatterns = [
    path("notifications/", inbox),
    path("quick-timer/",quick),
    path("learning-activity/", activity),
    path("backup/", export),
    path("setup/", setup),
    path("password/", PasswordChangeView.as_view(template_name="password.html", success_url="/?page=Profile")),
    path("clickup/preview/", preview),
    path("login/", LoginView.as_view(template_name="login.html", redirect_authenticated_user=True)),
    path("logout/", LogoutView.as_view()),
    path("", home),
]

from django.conf import settings
from django.http import FileResponse, Http404

def trial_source(request):
    if not request.user.is_staff:
        raise Http404
    return FileResponse((settings.BASE_DIR / "PilotCow-Render.zip").open("rb"), as_attachment=True)

if not settings.HOSTED and (settings.BASE_DIR / "PilotCow-Render.zip").exists():
    urlpatterns.append(path("trial-source/", trial_source))

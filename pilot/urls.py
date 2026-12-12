from .transfer import export, setup
from django.contrib.auth.views import PasswordChangeView
from django.urls import path
from django.contrib.auth.views import LoginView, LogoutView
from log.views import home
from log.clickup import preview

urlpatterns = [
    path("backup/", export),
    path("setup/", setup),
    path("password/", PasswordChangeView.as_view(template_name="password.html", success_url="/?page=Profile")),
    path("clickup/preview/", preview),
    path("login/", LoginView.as_view(template_name="login.html", redirect_authenticated_user=True)),
    path("logout/", LogoutView.as_view()),
    path("", home),
]

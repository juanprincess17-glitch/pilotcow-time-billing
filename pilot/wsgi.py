"""
WSGI config for pilot project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pilot.settings")

application = get_wsgi_application()

# The private preview proxy can pass an internal Host to the upstream.
# Pin absolute URLs to our configured origin, never a supplied proxy header.
if os.environ.get("PILOTCOW_PRIVATE_PREVIEW") == "1":
    from django.conf import settings

    django_app = application

    def application(environ, start_response):
        host = environ.get("HTTP_HOST", "").split(":")[0]
        if host not in ("localhost", "127.0.0.1"):
            environ["HTTP_HOST"] = settings.PREVIEW_HOST
            environ["wsgi.url_scheme"] = "https"
        return django_app(environ, start_response)

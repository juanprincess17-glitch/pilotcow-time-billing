from django.apps import AppConfig


class LogConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "log"

    def ready(self):
        from django.db.models.signals import post_save
        from .employee_ids import assign_employee_id
        post_save.connect(assign_employee_id, sender="auth.User", dispatch_uid="log.employee_identity")

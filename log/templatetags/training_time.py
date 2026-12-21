from django import template

register = template.Library()


@register.filter
def training_time(value):
    if not value:
        return "—"
    hours, minutes = divmod(value, 60)
    if not hours:
        return f"{minutes}min"
    return f"{hours}h {minutes:02d}min" if minutes else f"{hours}h"


@register.filter
def video_time(seconds):
    if not seconds:
        return "—"
    minutes, seconds = divmod(seconds,60)
    return " ".join(part for part in (
        training_time(minutes) if minutes else "",
        f"{seconds:02d}s" if seconds else "",
    ) if part)

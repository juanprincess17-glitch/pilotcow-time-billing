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

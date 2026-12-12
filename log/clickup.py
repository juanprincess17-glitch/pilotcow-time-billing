"""Read-only ClickUp v2 adapter. No network calls without explicit configuration."""

from datetime import datetime, timezone, timedelta
from urllib.request import build_opener, Request, HTTPRedirectHandler
from urllib.parse import urlencode
from urllib.error import URLError
from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.views.decorators.http import require_POST
from .models import Entry
import os, json, re


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read(path, token):
    request = Request(
        "https://api.clickup.com/api/v2/" + path, headers={"Authorization": token}
    )
    with build_opener(NoRedirect()).open(request, timeout=7) as result:
        return json.load(result)


def normalize(link):
    match = re.search(
        r"(?<![\w./@-])(?:https://)?(?:app\.)?clickup\.com/(?:t/|(?:[0-9]+/)?v/t/|[0-9]+/t/)((?:[0-9]+/)?[a-zA-Z0-9_-]+)(?=[/?#\s)>]|$)",
        link,
        re.I,
    )
    if not match:
        raise ValueError(
            "Copy the task link from ClickUp, not a list or workspace URL. You can also try the sample."
        )
    return "https://app.clickup.com/t/" + match[1]


def timers(user, link, month=None):
    task_id = link.rsplit("/", 1)[-1]
    custom = link.split("/t/")[1].split("/")
    if task_id == "pc-demo-01":
        return [
            dict(
                key=f"sample:{user.pk}:pc-demo-01",
                task="Edit a product reel",
                date=datetime.now(timezone.utc).date().isoformat(),
                minutes=75,
                client="Celato Fresh",
            )
        ]
    workspace = os.environ.get("PILOTCOW_CLICKUP_WORKSPACE", "")
    token = os.environ.get(f"PILOTCOW_CLICKUP_TOKEN_{user.pk}", "")
    if not workspace.isdigit() or not token:
        raise ValueError(
            "Live access is off. Try the sample, or log manually with your link."
        )
    if len(custom) > 1 and custom[0] != workspace:
        raise ValueError("This task link belongs to another workspace.")
    identity = str(read("user", token)["user"]["id"])
    suffix = (
        "?custom_task_ids=true&team_id=" + workspace
        if len(custom) > 1 or "-" in task_id
        else ""
    )
    task = read("task/" + task_id + suffix, token)
    if str(task.get("team_id")) != workspace:
        raise ValueError("This task does not belong to the configured workspace.")
    task_id = str(task["id"])
    if month:
        start = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
        end = (start + timedelta(days=32)).replace(day=1) - timedelta(milliseconds=1)
    else:
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=30)
    params = urlencode(
        dict(
            task_id=task_id,
            assignee=identity,
            start_date=int(start.timestamp() * 1000),
            end_date=int(end.timestamp() * 1000),
        )
    )
    rows = read(f"team/{workspace}/time_entries?" + params, token)["data"]
    results = []
    for row in rows:
        if (
            str((row.get("user") or {}).get("id")) != identity
            or str((row.get("task") or {}).get("id")) != task_id
        ):
            continue
        ms = int(row["duration"])
        if not 0 < ms <= 86400000:
            continue
        day = datetime.fromtimestamp(int(row["start"]) / 1000, timezone.utc).date()
        description = row.get("description") or task.get("description") or ""
        results.append(
            dict(
                key=f"clickup:{workspace}:{row['id']}",
                task=(task["name"] + (" — " + description if description else ""))[
                    :240
                ],
                minutes=max(1, (ms + 30000) // 60000),
                date=day.isoformat(),
                client="",
            )
        )
    return results


@login_required
@require_POST
def preview(request):
    link = request.POST.get("link", "").strip()
    try:
        link = normalize(link)
        records = timers(request.user, link, request.POST.get("month"))
        for record in records:
            key = record.pop("key")
            record["used"] = Entry.objects.filter(
                source_id=key, sheet__owner=request.user
            ).exists()
            record["token"] = signing.dumps(
                [request.user.pk, link, key], salt="clickup"
            )
        return JsonResponse({"records": records, "link": link})
    except (
        URLError,
        OSError,
        KeyError,
        TypeError,
        OverflowError,
        json.JSONDecodeError,
    ):
        return JsonResponse(
            {"error": "Could not read this task. Check access or log manually."}
        )
    except ValueError as exc:
        return JsonResponse({"error": str(exc)})


def verified(user, link, token):
    try:
        owner, url, key = signing.loads(token, salt="clickup", max_age=1800)
        if owner == user.pk and url == link:
            return key
    except signing.BadSignature:
        pass
    raise ValueError("Preview the timer again before importing.")

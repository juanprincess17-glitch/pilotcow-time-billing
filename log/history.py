from collections import defaultdict
from django import forms
from django.core.paginator import Paginator
from django.utils import timezone
from .activity import MANILA
from .models import Client, Entry, Priority, PriorityDone, User, duration


class HistoryFilters(forms.Form):
    search = forms.CharField(required=False, max_length=300, widget=forms.TextInput(
        attrs={"aria-label":"Search history","type":"search", "placeholder":"Search tasks, descriptions, names, clients or links"}))
    kind = forms.ChoiceField(required=False, label="Show", choices=[
        ("","All records"),("tasks","All tasks"),("Completed","Completed tasks"),
        ("Pending","Pending tasks"),("Scheduled","Scheduled tasks"),("time","All time logs"),
        ("Billable","Billable logs"),("Non-billable","Non-billable logs")])
    employee = forms.ModelChoiceField(User.objects.order_by("first_name","username"), required=False, empty_label="Everyone")
    customer = forms.ModelChoiceField(Client.objects.order_by("name"), label="Client", required=False, empty_label="All clients")
    start = forms.DateField(label="From", required=False, widget=forms.DateInput(attrs={"type":"date"}))
    end = forms.DateField(label="Through", required=False, widget=forms.DateInput(attrs={"type":"date"}))

    def clean(self):
        data = super().clean()
        if data.get("start") and data.get("end") and data["start"] > data["end"]:
            raise forms.ValidationError("Choose an end date on or after the start date.")
        return data


def display(user):
    return user.get_full_name() or user.username


def search_history(query, priority_lines):
    form = HistoryFilters(query)
    form.fields["employee"].label_from_instance = display
    if not form.is_valid():
        return {"form":form}
    f = form.cleaned_data
    terms = f["search"].casefold().split()
    today = timezone.localdate(timezone=MANILA)
    rows = []
    def add(day, person, client, title, link, status, detail, minutes=None, stamp=None):
        if f["employee"] and person != f["employee"]:
            return
        if f["kind"] and f["kind"] not in (status, "tasks" if minutes is None else "time"):
            return
        if f["start"] and (not day or day < f["start"]):
            return
        if f["end"] and (not day or day > f["end"]):
            return
        name = display(person) if person else "Team"
        text = " ".join([name, getattr(person,"username",""),str(client or "General"),title,
                         link,status,detail,str(day or "")]).casefold()
        if all(term in text for term in terms):
            rows.append(dict(day=day, name=name, client=client, title=title, link=link,
                             status=status, detail=detail, minutes=minutes, stamp=stamp))
    if f["kind"] in ("","time","Billable","Non-billable"):
        logs = Entry.objects.select_related("sheet__owner","client","line__invoice")
        for field,key in [("sheet__owner","employee"),("client","customer"),("date__gte","start"),("date__lte","end")]:
            if f[key]:
                logs = logs.filter(**{field:f[key]})
        for e in logs.iterator():
            add(e.date,e.sheet.owner,e.client,e.task,e.link,"Billable" if e.billable else "Non-billable",
                f"{e.time} · {e.state}",e.minutes)
    if f["kind"] in ("","tasks","Completed","Pending","Scheduled"):
        people = {u.pk:u for u in User.objects.filter(is_staff=False,is_active=True)}
        members = defaultdict(set)
        for cid,uid in Client.members.through.objects.values_list("client_id","user_id"):
            members[cid].add(uid)
        notes = Priority.objects.select_related("client","recipient","assigned_by").prefetch_related("prioritydone_set__employee").order_by("-day","-pk")
        if f["customer"]:
            notes = notes.filter(client=f["customer"])
        for note in notes.iterator(chunk_size=200):
            audience = {note.recipient_id:note.recipient} if note.recipient_id else {
                uid:u for uid,u in people.items() if not note.client_id or uid in members[note.client_id]}
            checked = defaultdict(dict)
            for check in note.prioritydone_set.all():
                checked[check.task_key][check.employee_id] = check
            for key,line in priority_lines(note):
                recipients = {**audience, **{uid:c.employee for uid,c in checked[key].items()}}
                for uid,person in (recipients or {None:None}).items():
                    check = checked[key].get(uid)
                    stamp = check.completed_at.astimezone(MANILA) if check and check.completed_at else None
                    status = "Completed" if check else ("Scheduled" if note.day > today else "Pending")
                    detail = "Assigned " + note.day.strftime("%b %d, %Y")
                    if note.assigned_by:
                        detail += " by " + display(note.assigned_by)
                    if note.due_date:
                        detail += " · Due " + note.due_date.isoformat()
                    add((stamp.date() if stamp else None) if check else note.day, person,note.client,line,note.link,status,detail,stamp=stamp)
    rows.sort(key=lambda row:(str(row["day"] or ""),str(row["stamp"] or "")),reverse=True)
    params=query.copy()
    params.pop("index",None)
    logs=[row["minutes"] for row in rows if row["minutes"] is not None]
    return dict(form=form, results=Paginator(rows,25).get_page(query.get("index")), params=params.urlencode(),
                tasks=len(rows)-len(logs), logs=len(logs), hours=duration(sum(logs)))

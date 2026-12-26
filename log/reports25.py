import os
import re
from datetime import date
from urllib.parse import urlsplit

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from .models import WatchDay, Attempt


def transcript(data):
    from .trainings import youtube
    import requests
    url=data.get("url","").strip()
    pasted=data.get("captions","")
    if pasted.strip():
        return "\n".join(line.strip() for line in pasted.splitlines()
                         if line.strip() and "-->" not in line and not re.fullmatch(r"\d+|WEBVTT",line.strip()))
    video=youtube(url)
    if video:
        from youtube_transcript_api import YouTubeTranscriptApi
        class TimedSession(requests.Session):
            def request(self,*args,**kwargs):
                kwargs["timeout"]=8
                return super().request(*args,**kwargs)
        with TimedSession() as session:
            tracks=list(YouTubeTranscriptApi(http_client=session).list(video))
            track=next((t for t in tracks if t.language_code.startswith("en")),tracks[0])
            return " ".join(s.text for s in track.fetch())
    path=urlsplit(url)
    if path.scheme!="https" or not path.hostname or path.username or not data.get("consent") or not os.environ.get("DEEPGRAM_API_KEY"):
        return ""
    res=requests.post("https://api.deepgram.com/v1/listen",
        params={"model":"nova-3","smart_format":"true","detect_language":"true"},
        headers={"Authorization":"Token "+os.environ["DEEPGRAM_API_KEY"]},
        json={"url":url},timeout=20,allow_redirects=False)
    res.raise_for_status()
    return res.json()["results"]["channels"][0]["alternatives"][0]["transcript"]


def report(r,ctx):
    if not r.user.is_staff:
        raise PermissionDenied
    page=ctx["page"]
    if page=="Transcripts":
        ctx["provider"]=bool(os.environ.get("DEEPGRAM_API_KEY"))
        if r.method=="POST":
            try:
                ctx["text"]=transcript(r.POST)
            except Exception:
                # Provider messages can contain private URLs and credentials.
                ctx["text"]=""
        return render(r,"transcript.html",ctx)
    ctx["people"]=User.objects.all().order_by("first_name","username")
    person=r.GET.get("employee","")
    where={"user_id":int(person)} if person.isdigit() and len(person)<12 else {}
    if page=="Viewing":
        try:
            month=date.fromisoformat(r.GET.get("month",ctx["month"])+"-01")
        except ValueError:
            month=ctx["today"]
        ctx["month"]=month.strftime("%Y-%m")
        rows=WatchDay.objects.filter(day__year=month.year,day__month=month.month,**where).select_related("lesson__training","user").order_by("-day","user_id","title")
        totals={}
        daily={}
        for row in rows:
            rec=totals.setdefault(row.user,[0,0])
            rec[0]+=row.seconds
            rec[1]+=int(row.ended)
            group=daily.setdefault((row.day,row.user_id),dict(person=row.user,day=row.day,seconds=0,finished=0,items=[]))
            group["seconds"]+=row.seconds
            group["finished"]+=int(row.ended)
            group["items"].append(row)
        ctx.update(rows=rows,totals=totals,daily_groups=daily.values())
    else:
        ctx["attempts"]=Attempt.objects.filter(**where).select_related("quiz__lesson","user").order_by("-started")
    return render(r,"results25.html",ctx)

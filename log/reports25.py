import os
import re
from datetime import date
from urllib.parse import urlsplit

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from .models import WatchDay, Attempt


class CaptionError(Exception):
    """Safe to display without leaking private URLs or provider details."""


def youtube_text(video, session, meta=None):
    import youtube_transcript_api as yt
    import requests
    from time import monotonic
    deadline = monotonic()+19
    try:
        tracks = list(yt.YouTubeTranscriptApi(http_client=session).list(video))
        tracks.sort(key=lambda t: (t.language_code.lower().split("-")[0]!="en", getattr(t,"is_generated",False)))
        for track in tracks:
            if monotonic()>deadline:
                break
            try:
                snippets=[s for s in track.fetch() if s.text.strip()]
                chunks = [" ".join(s.text.split()) for s in snippets]
                if meta is not None and snippets and all(hasattr(s,"start") for s in snippets):
                    def line(s):
                        t=int(s.start)
                        return f"{t//3600:02}:{t//60%60:02}:{t%60:02}  {s.text.strip()}"
                    meta["timed"]="\n".join(line(s) for s in snippets)
                if chunks:
                    return "\n\n".join(" ".join(chunks[i:i+10]) for i in range(0,len(chunks),10))
            except (yt.RequestBlocked, yt.PoTokenRequired):
                raise
            except (yt.CouldNotRetrieveTranscript, requests.RequestException, ValueError, SyntaxError):
                continue
        if tracks:
            raise CaptionError("YouTube listed captions but could not deliver the text. Try again or paste an SRT or VTT transcript.")
        raise CaptionError("No available captions were found. Try another video or paste captions below.")
    except (yt.RequestBlocked, yt.PoTokenRequired):
        raise CaptionError("YouTube blocked the server’s caption request. Paste authorized captions from YouTube, SRT or VTT instead.")
    except (yt.TranscriptsDisabled, yt.NoTranscriptFound):
        raise CaptionError("This video has no accessible captions. Try another video or paste captions below.")
    except (yt.VideoUnavailable, yt.VideoUnplayable, yt.AgeRestricted):
        raise CaptionError("This video is unavailable or requires sign-in. Check the link or paste captions below.")
    except (yt.CouldNotRetrieveTranscript, requests.RequestException):
        raise CaptionError("We couldn’t connect to YouTube for captions. Try again later or paste your captions.")


def transcript(data, meta=None):
    from .trainings import youtube
    import requests
    url=data.get("url","").strip()
    pasted=data.get("captions","")
    if pasted.strip():
        return "\n".join(line.strip() for line in pasted.splitlines()
                         if line.strip() and "-->" not in line and not re.fullmatch(r"\d+|WEBVTT",line.strip()))
    video=youtube(url)
    if video:
        class TimedSession(requests.Session):
            def request(self,*args,**kwargs):
                kwargs["timeout"]=8
                return super().request(*args,**kwargs)
        with TimedSession() as session:
            result=youtube_text(video,session,meta)
            if meta is not None:
                meta["video_id"]=video
            return result
    host = urlsplit(url if "://" in url else "https://"+url).hostname or ""
    if any(host == domain or host.endswith("."+domain) for domain in ("youtube.com","youtube-nocookie.com","youtu.be")):
        raise CaptionError("Use a YouTube video link, including its 11-character video ID.")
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
                ctx["text"]=transcript(r.POST,ctx)
                if not ctx["text"].strip():
                    ctx["error"]="Enter a video link or paste captions. Direct audio and video require Deepgram and your consent."
            except CaptionError as exc:
                ctx["error"]=str(exc)
            except Exception:
                # Provider messages can contain private URLs and credentials.
                ctx["error"]="The transcript service could not return text. Check the link and provider settings or paste captions."
        return render(r,"transcript.html",ctx)
    ctx["people"]=User.objects.all().order_by("first_name","username")
    person=r.GET.get("employee","")
    where={"user_id":int(person)} if person.isdigit() and len(person)<12 else {}
    from .models import Training
    ctx["courses"]=Training.objects.only("id","title")
    term=r.GET.get("term","").strip()
    course=r.GET.get("training","")
    if course.isdecimal() and len(course)<=18:
        where["lesson__training_id" if page=="Viewing" else "quiz__lesson__training_id"]=course
    if page=="Viewing":
        try:
            month=date.fromisoformat(r.GET.get("month",ctx["month"])+"-01")
        except ValueError:
            month=ctx["today"]
        ctx["month"]=month.strftime("%Y-%m")
        rows=WatchDay.objects.filter(day__year=month.year,day__month=month.month,**where).select_related("lesson__training","user").order_by("-day","user_id","title")
        if term:
            rows=rows.filter(title__icontains=term)
        if r.GET.get("day"):
            try:
                rows=rows.filter(day=date.fromisoformat(r.GET["day"]))
            except ValueError:
                rows=rows.none()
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
        by_day={}
        for (day,uid),group in daily.items():
            by_day[day]=by_day.get(day,0)+group["seconds"]
        peak=max([1,*by_day.values()])
        bars=[(day,value,round(value*100/peak)) for day,value in sorted(by_day.items())]
        ctx.update(rows=rows,totals=totals,daily_groups=daily.values(),bars=bars,
                   watched=sum(by_day.values()),finished=sum(x[1] for x in totals.values()),
                   runtime=sum(row.duration or 0 for row in rows))
    else:
        attempts=Attempt.objects.filter(**where).select_related("quiz__lesson","user").order_by("-started")
        if term:
            attempts=attempts.filter(quiz__title__icontains=term)
        if r.GET.get("month"):
            from zoneinfo import ZoneInfo
            try:
                period=date.fromisoformat(r.GET["month"]+"-01")
                attempts=[a for a in attempts if a.started.astimezone(ZoneInfo("Asia/Manila")).date().replace(day=1)==period]
            except ValueError:
                attempts=[]
        counts={"Passed":0,"Needs retry":0,"Exhausted":0}
        for a in attempts:
            a.result="In progress"
            if a.submitted:
                a.result="Passed" if a.score>=a.quiz.passing else ("Needs retry" if a.number<3 else "Exhausted")
                counts[a.result]+=1
                a.details=[(question,choices[int(answer)],choices[int(correct)]) for (question,choices,correct),answer
                           in zip(a.quiz.questions,a.answers) if str(answer) in ("0","1","2","3")]
        ctx.update(attempts=attempts,counts=counts,submitted=sum(counts.values()))
    return render(r,"results25.html",ctx)

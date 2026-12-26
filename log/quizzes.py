from django.core.exceptions import PermissionDenied,ValidationError
from django.shortcuts import get_object_or_404 as get,redirect
from django.db import transaction
from django.utils import timezone
from .models import Quiz,Attempt

LIMIT=3


def locked(user,lesson):
    return Attempt.objects.filter(user=user,quiz__lesson=lesson,submitted=None).exists()


def status(user,quiz):
    attempts=list(Attempt.objects.filter(user=user,quiz=quiz).order_by("-number"))
    current=attempts[0] if attempts else None
    return dict(current=current,remaining=LIMIT-len(attempts),
                passed=any(a.score is not None and a.score>=quiz.passing for a in attempts))


def questions(data):
    result=[]
    prompts=data.getlist("prompt")
    if not 1<=len(prompts)<=50:
        raise ValidationError("Use 1 to 50 questions.")
    for i,text in enumerate(prompts):
        choices=[data.getlist("choice"+str(j))[i].strip() for j in range(4)]
        correct=int(data.getlist("correct")[i])
        if not text.strip() or not all(choices) or len(set(choices))!=4 or correct not in range(4):
            raise ValidationError("Each question needs four different choices and one correct answer.")
        result.append([text.strip(),choices,correct])
    return result


@transaction.atomic
def save(request,lesson):
    if not request.user.is_staff:
        raise PermissionDenied
    data=request.POST
    title=data["title"].strip()
    passing=int(data["passing"])
    if not 1<=passing<=100 or not 0<len(title)<=160:
        raise ValidationError("Choose a title and a passing score from 1 to 100.")
    if Attempt.objects.filter(quiz__lesson=lesson).exists():
        raise ValidationError("This quiz already has attempts. Its questions and score are locked.")
    Quiz.objects.update_or_create(lesson=lesson,defaults=dict(title=title,passing=passing,questions=questions(data)))
    return redirect(f"/?page=Library&course={lesson.training_id}")


@transaction.atomic
def run(request,lesson):
    quiz=get(Quiz.objects.select_for_update(),lesson=lesson)
    state=status(request.user,quiz)
    attempt=state["current"]
    url=f"/?page=Trainings&course={lesson.training_id}&lesson={lesson.pk}"
    if request.POST["act"]=="start_quiz":
        if state["passed"] or not state["remaining"] or (attempt and not attempt.submitted):
            raise PermissionDenied
        Attempt.objects.create(user=request.user,quiz=quiz,number=LIMIT-state["remaining"]+1)
    else:
        if not attempt or attempt.submitted or str(attempt.pk)!=request.POST.get("attempt"):
            raise PermissionDenied
        answers=[request.POST.get("q"+str(i),"") for i in range(len(quiz.questions))]
        if not all(x in ("0","1","2","3") for x in answers):
            raise ValidationError("Answer every question.")
        attempt.answers=answers
        right=sum(int(x)==q[2] for x,q in zip(answers,quiz.questions))
        attempt.score=100*right//len(answers)
        attempt.submitted=timezone.now()
        attempt.save()
    return redirect(url)


def bank(raw):
    rows=[]
    for line in raw.strip().splitlines():
        prompt,*options=line.split("|")
        key=next(i for i,s in enumerate(options) if s.startswith("*"))
        rows.append([prompt,[s.lstrip("*") for s in options],key])
    return rows


BANK={"ChatGPT Models":bank("""
What does choosing a model in ChatGPT primarily change?|Which files the team may share|*The capabilities and tradeoffs used to answer|Which coworkers can read the chat|How long the chat is retained
Which task benefits most from a reasoning-focused model?|Alphabetizing four names|Changing capitalization|*Debugging a multi-step workflow with constraints|Counting two items
What would you try first for many short routine rewrites?|*A fast lightweight model|A maximum reasoning setting for each line|A separate long research workflow per line|A model selected solely for long context
A screenshot needs analysis. What should you check?|Whether it can generate images|Whether it can browse the web|Whether it can execute code|*Whether image input is supported
What is a context window?|The maximum file size per upload|*The amount of information a model can process at once|The period covered by its training data|The number of messages allowed per hour
Which approach is best for current prices?|Ask for a confident guess|Reuse last year’s numbers|*Use current sources and verify dates|Change the response tone
How should you compare two models for client briefs?|*Test both on representative briefs using the same rubric|Pick the longer answer|Choose randomly|Only compare model names
An answer contains a citation. What should you do before publishing?|Assume it is correct|Remove the author|Switch to a faster model|*Open the source and check that it supports the claim
Which instruction helps when analyzing time logs?|Guess missing time|*Specify columns, rounding rules and output format|Request more adjectives|Avoid examples
What should guide uploading sensitive client files?|Model speed|The amount of free storage|*Client permission and approved data handling rules|The file name
"""),"Claude Models":bank("""
Who develops the Claude family of models?|Google|OpenAI|*Anthropic|Microsoft
Which Claude family is generally designed for fast lightweight work?|*Haiku|Opus|Sonnet|All three have identical latency
Which family commonly balances capability and speed for everyday work?|Opus|*Sonnet|Haiku|All three have identical capabilities
Which Claude family would you evaluate first for a particularly complex analysis if quality outweighs cost?|Haiku|Sonnet|Whichever has the shortest output|*Opus
What should you check before giving Claude an image-heavy PDF?|Whether the document has a title page|*File support and limits of the chosen model and interface|Only the number of pages|Whether Claude can produce a PDF
How can you help Claude compare several policies accurately?|*Label each policy and require evidence from the text|Hide the dates|Mix all excerpts without labels|Only request a short answer
What is a good use of structured tags in a Claude prompt?|Expand the context window|Assign higher model permissions|*Separate instructions, examples and source material|Guarantee factual accuracy
Which is a sensible use for extended thinking when available?|Converting one word to uppercase|Changing a font|Printing a greeting|*Evaluating tradeoffs in a complex migration
Claude proposes a code change. What should happen before release?|Deploy directly|*Review the change and run relevant tests|Delete the test suite|Accept the longest answer
How should a team choose between Claude versions?|*Compare quality, cost and latency on real tasks|Always select the newest name|Rely on answer length|Ignore task requirements
""")}

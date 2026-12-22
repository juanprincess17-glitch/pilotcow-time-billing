"""Private document library, grouped by the payment date of each expense."""
from tempfile import SpooledTemporaryFile
from zipfile import ZipFile

from django.db.models import Exists, OuterRef, Prefetch, Q
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.http import content_disposition_header
from django.utils.text import get_valid_filename

from .finance import cipher
from .models import CashEntry, FinanceFile


def library(query, first):
    expenses = CashEntry.objects.filter(kind="Expense", void=False)
    scope = query.get("period","month")
    if scope != "all":
        expenses = expenses.filter(day__year=first.year)
        if scope != "year":
            expenses = expenses.filter(day__month=first.month)
    search = query.get("search","").strip()
    if search:
        expenses = expenses.filter(Q(title__icontains=search) | Q(category__icontains=search)
            | Q(subscription__vendor__icontains=search) | Q(financefile__name__icontains=search)).distinct()
    expenses = expenses.annotate(attached=Exists(FinanceFile.objects.filter(entry=OuterRef("pk"))))
    if query.get("status") in ("missing","attached"):
        expenses = expenses.filter(attached=query["status"]=="attached")
    rows = expenses.select_related("subscription").prefetch_related(
        Prefetch("financefile_set",queryset=FinanceFile.objects.defer("encrypted").order_by("pk"),to_attr="docs")
    ).order_by("-day","-pk")
    return dict(rows=rows,scope=scope,search=search,
                missing=sum(not e.docs for e in rows),files=sum(len(e.docs) for e in rows))


def preview(pk, query=None):
    doc = get_object_or_404(FinanceFile,pk=pk,entry__kind="Expense",entry__void=False)
    data = cipher().decrypt(bytes(doc.encrypted))
    signatures = [(b"%PDF-","application/pdf"),(b"\x89PNG\r\n\x1a\n","image/png"),
                  (b"\xff\xd8\xff","image/jpeg"),(b"GIF87a","image/gif"),(b"GIF89a","image/gif")]
    mime = next((mime for prefix,mime in signatures if data.startswith(prefix)),None)
    if not mime:
        return HttpResponse("Preview unavailable for this format. Use Download to open the original file.",content_type="text/plain")
    response = HttpResponse(data,content_type=mime)
    response["Content-Disposition"] = content_disposition_header(False,doc.name)
    if mime == "application/pdf" and query and "render" in query:
        from .pdf import document, pdfium
        try:
            return document(response, query)
        except (pdfium.PdfiumError, ValueError, OverflowError):
            raise Http404
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


def expense_zip(first, all_months=False):
    docs = FinanceFile.objects.filter(entry__kind="Expense",entry__void=False)
    if not all_months:
        docs = docs.filter(entry__day__year=first.year,entry__day__month=first.month)
    docs = docs.select_related("entry").order_by("entry__day","pk")
    period = "all-months" if all_months else first.strftime("%Y-%m")
    if not docs.exists():
        raise Http404
    stream = SpooledTemporaryFile(max_size=2**20)
    try:
        with ZipFile(stream,"w") as archive:
            for doc in docs.iterator(chunk_size=1):
                name = get_valid_filename(f"{doc.entry.day}_{doc.entry_id}_{doc.pk}_{doc.name}")[:235]
                if all_months:
                    name = f"{doc.entry.day:%Y-%m}/{name}"
                archive.writestr(name,cipher().decrypt(bytes(doc.encrypted)))
        stream.seek(0)
        response = FileResponse(stream,as_attachment=True,filename=f"Expense-documents-{period}.zip")
        response["Cache-Control"]="private, no-store"
        return response
    except Exception:
        stream.close()
        raise

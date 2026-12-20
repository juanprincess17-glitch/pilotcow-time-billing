"""Annual invoice references. The nullable number still signals finalization."""
from django.db import transaction


@transaction.atomic
def reserve(year):
    from .models import InvoiceSequence
    counter,_=InvoiceSequence.objects.select_for_update().get_or_create(year=year)
    counter.last+=1
    counter.save(update_fields=["last"])
    return f"PC-{year:04}-{counter.last:05}"


def backfill(apps, schema_editor=None):
    Invoice=apps.get_model("log","Invoice")
    Sequence=apps.get_model("log","InvoiceSequence")
    Cash=apps.get_model("log","CashEntry")
    rows=list(Invoice.objects.filter(reference=None).order_by("issued","pk"))
    for row in rows:
        if row.number:
            Invoice.objects.filter(pk=row.pk).update(number=None,previous_number=row.number)
    for row in rows:
        year=row.issued.year
        seq,_=Sequence.objects.get_or_create(year=year)
        seq.last+=1
        seq.save(update_fields=["last"])
        ref=f"PC-{year:04}-{seq.last:05}"
        Invoice.objects.filter(pk=row.pk).update(reference=ref,number=ref if row.number else None)
        if row.number:
            for payment in Cash.objects.filter(invoice_id=row.pk):
                if payment.title.endswith(row.number):
                    payment.title=payment.title[:-len(row.number)]+ref
                    payment.save(update_fields=["title"])

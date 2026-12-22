from .models import money, duration
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Table,
    TableStyle,
    Spacer,
    KeepTogether,
)
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from django.http import HttpResponse
from xml.sax.saxutils import escape

ink = "#4c246d"
green = "#c2266f"


def p(s, size=10, color=ink):
    return Paragraph(
        escape(str(s)).replace("\n", "<br/>"),
        ParagraphStyle(
            "text",
            fontName="Helvetica-Bold" if size >= 12 else "Helvetica",
            fontSize=size,
            leading=size * 1.35,
            textColor=HexColor(color),
            spaceAfter=4,
        ),
    )


def table(rows, widths):
    t = Table(
        [
            [p(v, 9, "#ffffff" if not i else ink) for v in row]
            for i, row in enumerate(rows)
        ],
        colWidths=widths,
        repeatRows=1, splitInRow=1,
    )
    t.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), HexColor(ink)),
                (
                    "ROWBACKGROUNDS",
                    (0, 1),
                    (-1, -1),
                    [HexColor("#eff7f6"), HexColor("#ffffff")],
                ),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    return t


def build(name, story, inline=False):
    r = HttpResponse(content_type="application/pdf")
    r["Content-Disposition"] = (
        "inline" if inline else "attachment"
    ) + f'; filename="{name}.pdf"'
    SimpleDocTemplate(
        r,
        pagesize=A4,
        leftMargin=42,
        rightMargin=42,
        topMargin=48,
        bottomMargin=48,
        title=name,
    ).build(story)
    return r


def worksheet_groups(entries):
    groups = {}
    for e in entries:
        group = groups.setdefault((e.date, e.client_id), dict(date=e.date, client=e.client, tasks=[], minutes=0))
        group["tasks"].append(e)
        group["minutes"] += e.minutes
    for group in groups.values():
        group["time"] = duration(group["minutes"])
    return list(groups.values())


def worksheet(user, first, sheet, entries):
    from .finance import bank
    rows = [["Date", "Client", "Work description", "Duration"]]
    totals = {}
    for g in worksheet_groups(entries):
        descriptions = [f"{e.task}  ·  {e.time}" for e in g["tasks"]]
        rows.append([g["date"], g["client"], "\n".join(descriptions), g["time"]])
        client = g["client"]
        totals[client] = totals.get(client, 0) + g["minutes"]
    details = bank(getattr(user, "profile", None))
    payment = [p(label + "   " + details[key]) for key,label in (
        ("bank","Bank"), ("holder","Account holder"), ("account","Account number"),
        ("branch","Branch / routing code")) if details.get(key)]
    return build(
        "Worksheet-" + first.strftime("%Y-%m"),
        [
            p("PilotCow   /   TIME & BILLING", 12, green),
            p(
                "Monthly worksheet"
                + ("" if sheet and sheet.status == "Approved" else "   /   " + (sheet.status if sheet else "Draft")),
                24,
            ),
            p(user.get_full_name() + "   ·   " + first.strftime("%B %Y"), 14),
            Spacer(1, 16),
            table(rows, [76, 110, 249, 75]),
            Spacer(1, 18),
            KeepTogether([
                p("Total time    " + duration(sum(totals.values())), 16, green),
                Spacer(1, 6),
                table([["Time by client", "Duration"]] + [
                    [c.name, duration(n)] for c, n in sorted(totals.items(), key=lambda pair: pair[0].name)
                ], [410, 100]),
            ]),
            *([KeepTogether([Spacer(1,16),p("Bank details",12,green),*payment])] if payment else []),
        ],
    )


def invoice(i, inline):
    rows = [["Item", "Hours", "Rate " + i.currency, "Amount " + i.currency]]
    groups = {}
    for line in i.line_set.select_related("entry").all():
        key = (line.entry.date, line.rate) if line.entry_id else (None, line.pk)
        groups.setdefault(key, []).append(line)
    for (day, _), lines in groups.items():
        line = lines[0]
        description = line.description
        if day and len(lines) > 1:
            description = str(day) + "\n" + "\n".join(
                item.description.removeprefix(f"{day} · ") for item in lines)
        rows.append([description, duration(sum(l.minutes for l in lines)) if day else line.hours,
                     format(line.rate, ".4f").rstrip("0").rstrip(".") if day else "-",
                     sum(l.amount for l in lines)])
    header = Table(
        [
            [
                [
                    p("PilotCow", 21, green),
                    *[p(line) for line in i.sender.splitlines() if line.strip()],
                    p("Tax ID " + i.tax_id if i.tax_id else ""),
                ],
                [
                    p("INVOICE", 24),
                    p(f"Invoice No. {i.number}" if i.number else f"Draft · {i.display_number}", 13),
                    p("Issue date   " + str(i.issued)),
                ],
            ],
            [
                [p("BILL TO", 12), p(i.recipient),
                 *[p(line) for line in i.billing_address.splitlines() if line.strip()],
                 *([p("Owner: " + i.company_owner)] if i.company_owner else [])],
                [
                    p("PAID" if i.paid_at else "BALANCE DUE", 12),
                    p(f"{i.currency} {i.total if i.paid_at else i.balance}", 18, green),
                ],
            ],
        ],
        colWidths=[300, 210],
        style=[("VALIGN", (0, 0), (-1, -1), "TOP")],
    )
    totals = [
        Spacer(1, 18),
        Table(
            [
                [p(a, s), p(f"{i.currency} {b}", s)]
                for a, b, s in [
                    ("Subtotal", i.subtotal, 10),
                    *([("Discount", money(-i.discount, i.currency), 10)] if i.discount else []),
                    *([("Additional fee", money(i.client_fee, i.currency), 10)] if i.client_fee else []),
                    (f"Tax ({i.tax}%)", i.taxes, 10),
                    ("Total", i.total, 14),
                    *([("Paid to date",i.collected,10),("Balance due",i.balance,12)] if i.installments and not i.paid_at else []),
                ]
            ],
            colWidths=[126, 150],
            hAlign="RIGHT",
        ),
    ]
    return build(
        i.number or f"Draft-{i.display_number}",
        [header, Spacer(1, 20), table(rows, [245, 78, 90, 97]), KeepTogether(totals)]
        + ([p("Payment notes", 12), p(i.notes)] if i.notes else []),
        inline,
    )


from threading import Lock
from django.http import Http404
import pypdfium2 as pdfium

# PDFium requires serialized access, including destruction of page objects.
render_lock = Lock()


def document(response, query):
    response["Cache-Control"] = "private, no-store"
    if "render" not in query:
        if "preview" in query:
            response["Content-Disposition"] = response["Content-Disposition"].replace(
                "attachment", "inline"
            )
        return response
    try:
        index = int(query["render"]) - 1
    except ValueError:
        raise Http404
    with render_lock, pdfium.PdfDocument(response.content) as doc:
        if not 0 <= index < len(doc):
            raise Http404
        page = doc[index]
        try:
            scale = min(1.8, 2400 / max(1, *page.get_size()))
            bitmap = page.render(scale=scale)
            try:
                out = HttpResponse(content_type="image/png")
                bitmap.to_pil().save(out, format="PNG")
                out["X-Pages"] = str(len(doc))
                out["Cache-Control"] = "private, no-store"
                return out
            finally:
                bitmap.close()
        finally:
            page.close()

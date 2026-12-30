"""Read text statements locally. All extracted values require owner review."""
import csv
import io
import re
from datetime import datetime
from decimal import Decimal

from pypdfium2 import PdfDocument, PdfiumError

DATE = r"(?:\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}(?:/\d{2,4})?|[A-Za-z]{3,9} +\d{1,2}(?:,? +\d{4})?|\d{1,2} +[A-Za-z]{3,9}(?: +\d{4})?)"
AMT = r"(?:PHP\s*|₱\s*)?\(?-?[\d,]+\.\d{2}\)?(?:\s*CR|-)?"
KINDS = ("purchase","installment","fee","interest","credit","refund","payment")


def day(raw, month):
    raw = raw.strip().replace(",","").title()
    for fmt in ("%Y-%m-%d","%m/%d/%Y","%m/%d/%y","%b %d %Y","%B %d %Y","%d %b %Y","%d %B %Y",
                "%m/%d","%b %d","%B %d","%d %b","%d %B"):
        try:
            if fmt.endswith(("%Y","%y","-%d")):
                return datetime.strptime(raw,fmt).date()
            parsed = datetime.strptime(raw+" 2000",fmt+" %Y").date()
            return parsed.replace(year=month.year-int(parsed.month>month.month+6)+int(parsed.month+6<month.month))
        except ValueError:
            pass
    raise ValueError("Check the transaction dates or use YYYY-MM-DD.")


def money(raw):
    raw = raw.upper().replace("PHP","").replace("₱","").replace(",","").strip()
    negative = raw.endswith(("CR","-",")")) or raw.startswith("-")
    value = raw.strip("() -CR")
    if not re.fullmatch(r"\d{1,14}(?:\.\d{1,2})?",value):
        raise ValueError("Check the statement amounts.")
    return Decimal(value) * (-1 if negative else 1)


def line(when,label,value,month,kind="",currency="PHP"):
    amount = money(value)
    if not kind:
        kind = next((k for k,pattern in [
            ("payment",r"payment received|payment thank|^payment$|payment - thank"),
            ("refund","refund|reversal"), ("credit","cashback|credit adjustment"),
            ("interest","interest|finance charge"),("fee",r"\bfee\b"),
            ("installment",r"instal+ment|\binst\b|\d{2}/\d{2}") ]
            if re.search(pattern,label,re.I)), "credit" if amount<0 else "purchase")
    if kind not in KINDS:
        raise ValueError("Unknown row type. Use purchase, installment, fee, interest, payment, credit or refund.")
    return dict(day=str(day(when,month)),label=label.strip(),kind=kind,amount=str(abs(amount)),currency=currency.upper())


def extract(raw, month):
    meta, rows, warnings = {}, [], []
    if raw.startswith(b"%PDF"):
        try:
            with PdfDocument(raw) as pdf:
                if len(pdf)>40:
                    raise ValueError("Please use a statement of up to 40 pages.")
                texts = []
                for page in pdf:
                    text = page.get_textpage()
                    texts.append(text.get_text_bounded())
                    text.close()
                    page.close()
        except PdfiumError:
            raise ValueError("Upload an unlocked, text-based PDF or CSV.") from None
        for source in "\n".join(texts).splitlines():
            s = " ".join(source.split())
            if re.search("statement period|billing period|billing cycle",s,re.I):
                dates = re.findall(DATE,s)
                if len(dates)>=2:
                    try:
                        meta.update(start=str(day(dates[0],month)),end=str(day(dates[1],month)))
                    except ValueError:
                        warnings.append("Check the billing period.")
            for key,pattern in [("due_date","(?:payment )?due date"),("end","statement date"),
                                ("opening","previous balance|opening balance|balance forward"),
                                ("closing","closing balance|total amount due|new balance|statement balance")]:
                match = re.search(r"(?:"+pattern+r")\s*[:•]?\s*("+ (DATE if key in ("end","due_date") else AMT)+")",s,re.I)
                if match:
                    try:
                        meta[key] = str(day(match[1],month) if key in ("end","due_date") else money(match[1]))
                    except ValueError:
                        warnings.append("Check "+key)
            match = re.fullmatch(f"({DATE}) +(?:{DATE} +)?(.+?) +({AMT})",s,re.I)
            if match:
                foreign = re.search(r"\b(USD|INR|EUR|GBP|AUD|JPY|SGD)\b", match[2])
                rows.append(line(match[1],match[2],match[3],month,currency=foreign[1] if foreign else "PHP"))
            elif re.match(DATE,s):
                warnings.append("Check an unread date or transaction against the PDF.")
        if not rows:
            raise ValueError("No readable transaction rows. Use a text PDF or export a CSV. Scanned statements need OCR first.")
        warnings.append("Verify every row against the PDF. Dates without a year use the selected billing month as a reference.")
    else:
        try:
            reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
            for item in reader:
                rows.append(line(item["date"],item["description"],item["amount"],month,
                                 item.get("type","").lower(),item.get("currency") or "PHP"))
                if len(rows)==1:
                    meta.update({k:item[k] for k in ("start","end","due_date","opening","closing") if item.get(k)})
        except (KeyError,UnicodeError,csv.Error,AttributeError):
            raise ValueError("Use UTF-8 CSV with date,description,amount.") from None
    if not 1<=len(rows)<=100:
        raise ValueError("Use one statement with 1–100 transaction rows.")
    return meta,rows,warnings

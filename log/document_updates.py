"""Review and reissue eligible employee documents without touching payroll."""
import base64
import json
from hashlib import sha256

from cryptography.fernet import InvalidToken
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect, render

from . import letters, nda, payslips, payslip_edits
from .business import owner
from .finance import cipher
from .models import NDAReplacement


def revised_slip(doc, slip, config, details, ink):
    identity = getattr(doc.employee, "employee_identity", None)
    if not identity or not slip or slip.get("month") != doc.month:
        raise ValueError("Check the employee ID and original payslip individually.")
    fields = {"employee_id": ("Employee ID", identity.code)}
    if details:
        fields.update(company=("Company", config.company), location=("Address", config.location),
                      signatory=("Signatory", config.signatory), designation=("Title", config.designation))
        profile = getattr(doc.employee, "profile", None)
        if (slip.get("joined") in (None,"","—") and profile and profile.verified_by_id
                and profile.employment_start and profile.employment_start.strftime("%Y-%m") <= doc.month):
            fields["joined"] = ("Joined", profile.employment_start.strftime("%b %d, %Y"))
    if ink:
        fields.update(signatory=("Signatory", config.signatory), designation=("Title", config.designation))
    updated = slip.copy()
    changes = []
    for key,(label,value) in fields.items():
        if slip.get(key) != value:
            changes.append((label, slip.get(key) or "Missing", value))
            updated[key] = value
    if ink and ink != slip.get("ink"):
        changes.append(("Signature", "Previous" if slip.get("ink") else "None", "Current signature"))
    if changes and slip.get("ink") and not ink:
        raise ValueError("Select the saved signature before reissuing this signed payslip.")
    updated.update(ink=ink, revision=slip.get("revision",1)+1,
                   reissued=letters.today().strftime("%b %d, %Y"))
    return updated, changes


def revised_nda(doc, old, config, actor, ink):
    from .people25 import name
    if not old or not doc.employee.is_active or old["employee"] != name(doc.employee):
        raise ValueError("Check the employee’s identity and active status before replacing this NDA.")
    person, effective = old["employee"], old["effective"]
    # Batch 28–30 stored the contractor address only inside the generated introduction.
    marker = f'and {person} ("Contractor"), having an address at '
    ending = f', on the Effective Date ({effective}).'
    tail = old["intro"].partition(marker)[2]
    address = old.get("address") or (tail[:-len(ending)] if tail.endswith(ending) else "")
    if not address or len(address)>240 or marker+address+ending not in old["intro"]:
        raise ValueError("Could not verify the original contractor address. Review this NDA individually.")
    updated = nda.agreement(person, address, effective, config)
    changes = []
    if old["intro"] != updated["intro"] or old.get("company") != config.company:
        original = old["intro"].split("principal place of business at ",1)[-1].partition(", "+marker)[0]
        changes.append(("Company", old.get("company","Pilot Cow Studio Inc."), config.company))
        changes.append(("Business address", original, config.location))
    terms = list(old["terms"])
    if len(terms)!=10 or terms[5][0] != nda.TERMS[5][0]:
        raise ValueError("This agreement has different clauses. Review it individually.")
    if terms[5] != nda.TERMS[5]:
        if "Metro Manila" not in terms[5][1]:
            raise ValueError("Section 6 contains custom wording. Review this agreement individually.")
        changes.append(("Section 6", "Metro Manila", "Courts serving Cabatuan, Isabela"))
        terms[5] = nda.TERMS[5]
    updated.update(terms=terms, closing=old["closing"])
    signer = old.get("company_signer")
    if ink:
        nda.add_company_signature(updated, actor, config)
        if not signer or any(signer.get(k)!=updated["company_signer"][k] for k in ("ink","name","position")):
            changes.append(("Company signature", signer["name"] if signer else "None", config.signatory))
    elif signer and changes:
        raise ValueError("Select the saved signature to replace the company-signed request.")
    return updated, [item for item in changes if item[1]!=item[2] or item[0]=="Company signature"]


def version_token(doc, updated):
    tag = sha256(bytes(doc.encrypted))
    tag.update(json.dumps(updated, sort_keys=True).encode())
    return f"{doc.pk}.{tag.hexdigest()}"


def preview(is_nda, updated):
    if is_nda:
        return nda.response(nda.render_pdf(updated, preview=True), "NDA-replacement-preview", True)
    return payslips.response(updated, preview=True)


@transaction.atomic
def review(request, context):
    from .people25 import read
    actor = request.user
    if not actor.is_staff:
        raise PermissionDenied
    kind = request.GET["refresh"]
    if kind not in ("nda","payslips"):
        raise Http404
    is_nda = kind == "nda"
    query = payslips.released_documents().filter(kind="NDA" if is_nda else "Payslip")
    if is_nda:
        query = query.filter(requested=True, signed=None)
    config = letters.defaults()
    can_sign = owner(actor) and bool(config.encrypted)
    use_ink = request.GET.get("ink")=="1"
    if use_ink and not can_sign:
        raise PermissionDenied
    ink = base64.b64encode(cipher().decrypt(bytes(config.encrypted))).decode("ascii") if use_ink else ""
    details = not is_nda and request.GET.get("details")=="1"
    applying = request.method=="POST"
    selected = set(request.POST.getlist("selected"))
    target = request.GET.get("preview_update") if not applying else None
    if applying:
        query = query.select_for_update()
    if target:
        key = target.partition(".")[0]
        if not key.isdigit() or len(key)>18:
            raise Http404
        query = query.filter(pk=int(key))
    rows, blocked, pending = [], [], []
    unchanged = 0
    query = query.select_related("employee", "employee__employee_identity", "employee__profile")
    for doc in query.order_by("employee__first_name","-month","pk").iterator(chunk_size=20):
        try:
            payload = read(doc)
            if is_nda:
                updated, changes = revised_nda(doc, payload.get("nda"), config, actor, ink)
            else:
                updated, changes = revised_slip(doc, payload.get("payslip"), config, details, ink)
            if not changes:
                unchanged += 1
                continue
            token = version_token(doc, updated)
            if target == token:
                return preview(is_nda, updated)
            rows.append(dict(pk=doc.pk, employee=payload["employee"], month=doc.month,
                             changes=changes, token=token, acknowledge=doc.requested and not is_nda))
            if applying and token in selected:
                pending.append((doc, payload, updated, changes))
        except (InvalidToken, KeyError, TypeError, ValueError) as exc:
            reason = str(exc) if type(exc) is ValueError else "Review the original record individually."
            blocked.append((doc, reason))
    back = "/?page=Documents" + ("#nda28" if is_nda else "&tab=payslips")
    if target:
        messages.error(request,"The document changed. Refresh the list before previewing it.")
        return redirect(back)
    error = None
    if applying:
        if not selected or request.POST.get("confirm")!="yes":
            error = "Select at least one document and confirm the changes."
        elif len(selected) != len(pending):
            error = "A selected record changed or is no longer eligible. Nothing was updated. Review the refreshed list."
        else:
            # Validate every selected PDF before saving any changes.
            try:
                for doc, payload, updated, changes in pending:
                    preview(is_nda, updated)
            except (KeyError, ValueError, TypeError, OSError):
                error = "A PDF could not be generated. Preview the selected documents individually. Nothing was changed."
            if not error:
                for doc, payload, updated, changes in pending:
                    if is_nda:
                        new = nda.create_request(doc.employee, actor, doc.month, updated)
                        NDAReplacement.objects.create(original=doc, current=new)
                    else:
                        reason = "Updated " + ", ".join(label for label,_,_ in changes)
                        payslip_edits.release_correction(doc, payload, updated, actor, reason)
                messages.success(request, ("NDA requests replaced" if is_nda else "Corrected payslips released")
                                 + f" · {len(pending)}")
                return redirect(back)
    context.update(refresh_kind=kind, is_nda=is_nda, can_sign=can_sign, use_ink=use_ink,
                   config=config, details=details, update_rows=rows, blocked=blocked,
                   unchanged=unchanged, back=back, error=error)
    return render(request,"people25.html",context)

"""Verify Indeed source pages independently of the filename and generated cover."""
from __future__ import annotations

import hashlib

from . import config, person_name, resume_enrichment, resume_extraction


class IdentityHold(ValueError):
    """The document must not be released or used to enrich the candidate."""


def applies(candidate):
    return str(candidate.get("source") or "").strip().casefold() == "indeed"


def names_match(left, right):
    a, b = (person_name.identity_signature(str(s or "")) for s in (left, right))
    if (len(a["first"]) < 2 or not a["surname"] or a["first"] != b["first"]
            or a["surname"] != b["surname"] or a["suffix"] != b["suffix"]):
        return False
    # Permit a missing middle name or a compatible initial, never contrary names.
    return all(x == y or (min(len(x), len(y)) == 1 and x[0] == y[0])
               for x, y in zip(a["middle"], b["middle"]))


def api_name(candidate):
    """None means no Quick Sourcer match yet. An unnamed hit cannot verify contacts."""
    verification = candidate.get("verification") or {}
    if not isinstance(verification, dict) or verification.get("source") not in ("quick_sourcer", "apify_truepeoplesearch"):
        return None
    record = verification.get("record") or {}
    if not record and verification.get("identity_status") == "unverified":
        return None
    return str(record.get("name") or "").strip() if isinstance(record, dict) else ""


def pdf_name_matches(profile_name, pdf_name):
    return names_match(profile_name, pdf_name) or person_name.is_fragmented_name(profile_name, pdf_name)


def document_reason(candidate, parsed):
    """The source PDF must belong to the Indeed profile, independent of enrichment."""
    if not applies(candidate):
        return ""
    if not isinstance(parsed, dict) or parsed.get("status") != "extracted":
        return "unreadable"
    fields = parsed.get("fields")
    confidence = parsed.get("confidence")
    if not isinstance(fields, dict) or not isinstance(confidence, dict):
        return "unreadable"
    try:
        score = float(confidence.get("full_name") or 0)
    except (TypeError, ValueError):
        return "unreadable"
    if not config.RESUME_OCR_ACCEPT_CONFIDENCE <= score <= 1 or not fields.get("full_name"):
        return "unreadable"
    if not pdf_name_matches(candidate.get("name"), fields["full_name"]):
        return "name"
    return ""


def contact_conflict(candidate, parsed):
    # A missing middle name on the profile cannot bridge two opposing middle
    # names on the PDF and the API result. Compare all three pairs directly.
    contact = api_name(candidate)
    if contact is None:
        return False
    name = candidate.get("name")
    printed = parsed["fields"]["full_name"]
    return not names_match(contact, name) or not (
        names_match(contact, printed) or person_name.is_fragmented_name(name, printed))


def reason(candidate, parsed):
    """Eligibility for re-use and external delivery, including historical files."""
    problem = document_reason(candidate, parsed)
    if problem or not applies(candidate):
        return problem
    if parsed.get("original_only"):
        return "contact_review"
    if contact_conflict(candidate, parsed) and not parsed.get("corroborated_only"):
        return "api_name"
    return ""


def contact_projection(candidate, parsed, projected):
    """Restrict a trusted, DNC-filtered projection to evidence on the original PDF.

    A different provider name never authorizes a whole record. Re-intersect
    on every use so a later lookup cannot replace an approved phone/email.
    """
    if not applies(candidate):
        return projected
    if document_reason(candidate, parsed):
        raise IdentityHold("document_identity")
    from .store import contact_key
    header = parsed.get("header_contacts") or {}
    strict = bool(contact_conflict(candidate, parsed) or parsed.get("corroborated_only"))
    if not strict and not any(header.values()):
        return projected
    allowed = dict(projected)
    # Where the original provides direct evidence, do not append a second,
    # unrelated channel from the lookup.
    for field in ("phones", "emails"):
        evidence = set(header.get(field) or [])
        allowed[field] = [v for v in projected.get(field) or []
                          if len(evidence) == 1 and contact_key(v) in evidence]
    phones = {contact_key(v) for v in allowed.get("phones") or []}
    allowed["phone_contacts"] = [p for p in projected.get("phone_contacts") or []
                                 if contact_key(p.get("value")) in phones]
    for key in ("primary_email", "email", "latest_phone", "preferred_phone", "primary_phone", "phone"):
        allowed.pop(key, None)
    if strict:
        allowed.update(addresses=[], canonical_name=candidate.get("name"), verification={})
    return allowed


def recovery_target(peers, parsed):
    """Only consider a unique batch member with a matching API result."""
    fields = parsed["fields"]
    matches = [p for p in peers if pdf_name_matches(p["name"], fields["full_name"])]
    if len(matches) != 1:
        return None
    target = matches[0]
    if not target["eligible"] or not target.get("source_id"):
        return None
    if not api_name(target):
        return None
    # Recompute accepted fields for the correct profile, without re-running OCR.
    accepted, conflicts = resume_extraction._accepted(fields, parsed["confidence"], target)
    rebound = dict(parsed, accepted=accepted, conflicts=conflicts)
    if reason(target, rebound):
        return None
    return target, rebound


def original(data, candidate):
    try:
        raw, stripped = resume_enrichment.remove_contact_sheet(data)
        if stripped:
            # Never use another generated contact page as proof of identity.
            _, nested = resume_enrichment.remove_contact_sheet(raw)
            if nested:
                raise IdentityHold("nested_cover")
    except resume_enrichment.ContactSheetRefreshError as exc:
        raise IdentityHold("invalid_cover") from exc
    parsed = resume_extraction.extract(raw, candidate, require_identity=True)
    return raw, parsed


def verify_stored(data, candidate, resume, parsed, *, allow_original=False):
    """Verify the exact bytes before download or ATS delivery. Old files lack a binding."""
    if not applies(candidate):
        return
    actual = hashlib.sha256(data).hexdigest()
    if resume.get("checksum_sha256") and resume["checksum_sha256"] != actual:
        raise IdentityHold("checksum")
    verified = parsed.get("verified_pdf_sha256") if isinstance(parsed, dict) else None
    if verified and verified != actual:
        raise IdentityHold("checksum")
    if not verified:
        _, parsed = original(data, candidate)
    if allow_original and verified and parsed.get("original_only"):
        problem = document_reason(candidate, parsed)
    else:
        problem = reason(candidate, parsed)
    if problem:
        raise IdentityHold(problem)
    return parsed

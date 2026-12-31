"""Verify Indeed source pages independently of the filename and generated cover."""
from __future__ import annotations

import hashlib
from io import BytesIO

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
    if not isinstance(verification, dict) or verification.get("source") not in ("quick_sourcer", "apify_truepeoplesearch", "api12"):
        return None
    record = verification.get("record") or {}
    if not record and verification.get("identity_status") == "unverified":
        return None
    return str(record.get("name") or "").strip() if isinstance(record, dict) else ""


def pdf_name_matches(profile_name, pdf_name):
    return names_match(profile_name, pdf_name) or person_name.is_fragmented_name(profile_name, pdf_name)


def _name_reason(candidate, parsed):
    """Evaluate only the original header against the selected Indeed profile."""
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


def _binding(candidate):
    return {"id": int(candidate["id"]), "name": candidate.get("name") or "",
            "source_id": candidate.get("source_id") or ""}


def bind_capture(candidate, raw, parsed, peers):
    """Allow a fresh, usable PDF without a reliable name, never a legacy file by default."""
    from pypdf import PdfReader

    if _name_reason(candidate, parsed) != "unreadable":
        raise IdentityHold("name")
    try:
        reader = PdfReader(BytesIO(raw), strict=False)
        if reader.is_encrypted or not reader.pages or not any(
            page.get("/Contents") for page in reader.pages
        ):
            raise IdentityHold("invalid_pdf")
    except IdentityHold:
        raise
    except Exception as exc:
        raise IdentityHold("invalid_pdf") from exc
    if parsed.get("generated_cover") or parsed.get("foreign_cover"):
        raise IdentityHold("invalid_cover")
    # A weak OCR reading cannot authorize a reassignment to a peer.
    printed = (parsed.get("fields") or {}).get("full_name")
    if printed and not pdf_name_matches(candidate.get("name"), printed) and any(
        pdf_name_matches(peer["name"], printed) for peer in peers
    ):
        raise IdentityHold("possible_batch_peer")
    parsed["capture_binding"] = _binding(candidate)
    parsed["name_unconfirmed"] = True


def document_reason(candidate, parsed):
    problem = _name_reason(candidate, parsed)
    if problem == "unreadable" and isinstance(parsed, dict) and parsed.get("name_unconfirmed"):
        if candidate.get("id") and parsed.get("capture_binding") == _binding(candidate):
            return ""
    return problem


def reason(candidate, parsed):
    """Eligibility for re-use and external delivery, including historical files."""
    problem = document_reason(candidate, parsed)
    if problem or not applies(candidate):
        return problem
    if parsed.get("original_only"):
        return "contact_review"
    return ""


def contact_projection(candidate, parsed, projected):
    """Use this candidate's allowed contacts, respecting explicit header evidence."""
    if not applies(candidate):
        return projected
    if document_reason(candidate, parsed):
        raise IdentityHold("document_identity")
    from .store import contact_key
    header = parsed.get("header_contacts") or {}
    strict = bool(parsed.get("corroborated_only"))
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
    """Only consider a unique eligible Indeed profile in the same batch."""
    fields = parsed["fields"]
    matches = [p for p in peers if pdf_name_matches(p["name"], fields["full_name"])]
    if len(matches) != 1:
        return None
    target = matches[0]
    if not target["eligible"] or not target.get("source_id"):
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
    if stripped and _name_reason(candidate, parsed) == "unreadable":
        from pypdf import PdfReader
        marked = (PdfReader(BytesIO(data)).metadata or {}).get("/RadixsolCandidateId")
        if not marked or str(marked) != str(candidate.get("id")):
            parsed["foreign_cover"] = True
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

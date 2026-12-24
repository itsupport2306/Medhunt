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


def reason(candidate, parsed):
    """Cheap check on stored metadata, also used before showing resume IDs."""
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
    if not names_match(candidate.get("name"), fields["full_name"]):
        return "name"
    # A missing middle name on the profile cannot bridge two opposing middle
    # names on the PDF and the API result. Compare all three pairs directly.
    contact = api_name(candidate)
    if contact is not None and not (
        names_match(contact, candidate.get("name")) and names_match(contact, fields["full_name"])
    ):
        return "api_name"
    # Location conflicts are retained for field merging only. Older extractions
    # can contain stale conflicts, so always evaluate the current names above.
    return ""


def recovery_target(peers, parsed):
    """Only consider a unique batch member with a matching API result."""
    fields = parsed["fields"]
    matches = [p for p in peers if names_match(p["name"], fields["full_name"])]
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


def verify_stored(data, candidate, resume, parsed):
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
    problem = reason(candidate, parsed)
    if problem:
        raise IdentityHold(problem)

"""Deliver Ceipal-assigned, verified contacts through the Halo service channel."""
from __future__ import annotations

import base64
import hashlib
import logging
import threading
import time
from pathlib import Path

from . import config, contact_access, healthboard_auth, resume_enrichment, resume_identity, storage, store


_STOP = threading.Event()
_THREADS: list[threading.Thread] = []
_THREAD_LOCK = threading.Lock()


def queue_saved_indeed(candidate: dict, user_id: str) -> None:
    """Version 57 skips the upload endpoint when an existing cover is detected."""
    if not resume_identity.applies(candidate):
        return
    cid = int(candidate["id"])
    for row in store.eligible_resumes(cid):
        if row.get("contact_sheet_embedded"):
            queue_resume(cid, int(row["id"]), user_id)
            return


def queue_resume(candidate_id: int, resume_id: int, user_id: str) -> str:
    """Queue only a stored resume with trusted contact details."""
    owner = str(user_id or "local")
    route = store.get_candidate_ats_route(candidate_id, owner) or {}
    if route.get("destination") != "ceipal":
        return "disabled"
    eligibility = dict(route.get("eligibility") or {})
    previous = eligibility.get("ceipal_upload") or {}
    if previous.get("state") in {"uploaded_to_ceipal", "already_in_ceipal"}:
        return "uploaded" if previous["state"] == "uploaded_to_ceipal" else "already_in_ceipal"
    candidate = store.get_candidate(candidate_id)
    projected = contact_access.project_candidate(candidate or {})
    if not projected.get("contacts_trusted") or not (
        projected.get("emails") or projected.get("phones")
    ):
        return "waiting_for_contact"
    existing = store.get_ceipal_delivery(candidate_id, owner) or {}
    if existing.get("status") in {"uploaded", "already_in_ceipal", "indeterminate"}:
        return str(existing["status"])
    if existing.get("status") in {"processing", "writing", "halo_pending"}:
        return "queued"
    eligibility["ceipal_upload"] = {"state": "queued", "checked": False}
    store.set_candidate_ats_route(candidate_id, owner, "ceipal", eligibility)
    store.enqueue_ceipal_delivery(candidate_id, resume_id, owner)
    return "queued"


def _resume_payload(candidate_id: int, resume_id: int, candidate: dict, projected: dict) -> dict:
    resume = store.get_resume(candidate_id, resume_id)
    if not resume:
        raise RuntimeError("Stored Ceipal resume was not found.")
    data = bytes(resume.get("data") or b"")
    if not data and resume.get("storage_provider") == "r2":
        data = storage.download_resume(str(resume.get("object_key") or ""))
    if not data.startswith(b"%PDF") or len(data) > config.RESUME_MAX_BYTES:
        raise RuntimeError("Stored Ceipal resume is unavailable or invalid.")
    if resume_identity.applies(candidate):
        parsed = (store.get_resume_extraction(resume_id, candidate_id) or {}).get("extraction")
        parsed = resume_identity.verify_stored(data, candidate, resume, parsed)
        projected = resume_identity.contact_projection(candidate, parsed, projected)
        if not projected.get("emails") and not projected.get("phones"):
            raise resume_identity.IdentityHold("contact_review")
        data, _ = resume_enrichment.refresh_contact_sheet(data, projected)
        if len(data) > config.RESUME_MAX_BYTES:
            raise resume_identity.IdentityHold("oversize")
    filename = Path(str(resume.get("filename") or "resume.pdf")).name
    if not filename.lower().endswith(".pdf"):
        filename = f"{filename}.pdf"
    return {
        **_contact_payload(projected),
        "resume_filename": filename[:180],
        "resume_content_base64": base64.b64encode(data).decode("ascii"),
        "resume_sha256": hashlib.sha256(data).hexdigest(),
    }


def _contact_payload(projected):
    wireless = [str(item.get("value") or "").strip()
                for item in projected.get("phone_contacts") or []
                if isinstance(item, dict)
                and str(item.get("kind") or "").casefold() in {"wireless", "mobile"}]
    return {"emails": list(projected.get("emails") or []),
            "phones": list(projected.get("phones") or []),
            "wireless_phones": list(dict.fromkeys(wireless))}


def upload_candidate(candidate_id: int, user_id: str, resume_id: int | None = None) -> str:
    candidate = store.get_candidate(candidate_id)
    if not candidate:
        return "failed"
    owner = str(user_id or "local")
    route = store.get_candidate_ats_route(candidate_id, owner) or {}
    if route.get("destination") != "ceipal":
        return "disabled"
    eligibility = dict(route.get("eligibility") or {})
    previous = eligibility.get("ceipal_upload") or {}
    if previous.get("state") in {"uploaded_to_ceipal", "already_in_ceipal"}:
        return "uploaded" if previous.get("state") == "uploaded_to_ceipal" else "already_in_ceipal"

    projected = contact_access.project_candidate(candidate)
    if not projected.get("contacts_trusted") or not (
        projected.get("emails") or projected.get("phones")
    ):
        return "waiting_for_contact"
    payload = {
        "candidate_id": str(candidate_id),
        "name": str((candidate.get("name") if resume_identity.applies(candidate) else None)
                    or candidate.get("canonical_name") or candidate.get("name") or "").strip(),
        "location": str(candidate.get("location") or "").strip(),
        **_contact_payload(projected),
    }
    try:
        if resume_id is not None:
            payload.update(_resume_payload(candidate_id, resume_id, candidate, projected))
        result = healthboard_auth.medhunt_ceipal_candidate(
            user_id=owner, candidate=payload,
        )
        state = str(result.get("state") or "indeterminate")
        delivery_id = str(result.get("delivery_id") or "")
        if state in {"queued", "retrying", "verifying"}:
            if not delivery_id:
                raise RuntimeError("Halo returned no CEIPAL receipt.")
            eligibility["ceipal_upload"] = {"state": state, "checked": False,
                                             "delivery_id": delivery_id}
            store.set_candidate_ats_route(candidate_id, owner, "ceipal", eligibility)
            return "halo_pending"
        if state == "uploaded_to_ceipal" and resume_id is not None and result.get("resume_submitted") is not True:
            raise RuntimeError("Halo did not confirm that the resume was submitted to Ceipal.")
        eligibility["ceipal_upload"] = {
            "state": state,
            "applicant_id": str(result.get("applicant_id") or ""),
            "checked": bool(result.get("checked", True)),
            "resume_submitted": result.get("resume_submitted") is True,
        }
        store.set_candidate_ats_route(candidate_id, owner, "ceipal", eligibility)
        return "uploaded" if state == "uploaded_to_ceipal" else state
    except (resume_identity.IdentityHold, resume_enrichment.ContactSheetRefreshError):
        eligibility["ceipal_upload"] = {
            "state": "failed", "error": "Resume identity requires review.", "checked": False,
        }
        store.set_candidate_ats_route(candidate_id, owner, "ceipal", eligibility)
        return "failed"
    except Exception as exc:
        eligibility["ceipal_upload"] = {
            "state": "indeterminate",
            "error": str(exc)[:240],
            "checked": False,
        }
        store.set_candidate_ats_route(candidate_id, owner, "ceipal", eligibility)
        logging.getLogger("medhunt.ceipal").warning(
            "Ceipal upload failed for candidate %s: %s", candidate_id,
            str(exc)[:240],
        )
        return "indeterminate"


def process_once() -> dict | None:
    delivery = store.claim_ceipal_delivery()
    if not delivery:
        return None
    logging.getLogger("medhunt.ceipal").info(
        "Ceipal delivery claimed queue_age_seconds=%.2f",
        max(0.0, time.time() - float(delivery.get("created") or time.time())),
    )
    delivery_id = int(delivery["id"])
    lease_until = float(delivery["lease_until"])
    if not store.mark_ceipal_delivery_writing(delivery_id, lease_until):
        return {"status": "indeterminate", "delivery_id": delivery_id}
    try:
        result = upload_candidate(
            int(delivery["candidate_id"]), str(delivery["user_id"]), int(delivery["resume_id"]),
        )
        status = result if result in {"uploaded", "already_in_ceipal", "failed", "halo_pending"} else "indeterminate"
        store.finish_ceipal_delivery(delivery_id, lease_until, status)
        return {"status": status, "delivery_id": delivery_id}
    except Exception as exc:
        store.finish_ceipal_delivery(
            delivery_id, lease_until, "indeterminate", type(exc).__name__,
        )
        logging.getLogger("medhunt.ceipal").exception("CEIPAL delivery worker failed")
        return {"status": "indeterminate", "delivery_id": delivery_id}


def reconcile_receipts():
    """Reconcile confirmed Halo acknowledgements without any applicant writes."""
    rows = store.pending_ceipal_receipts()
    if not rows:
        return 0
    queries = [{"user_id": r["user_id"], "candidate_id": str(r["candidate_id"]),
                "delivery_id": r["receipt"].get("delivery_id", "")} for r in rows]
    by_key = {}
    for entry in healthboard_auth.ceipal_receipts(queries):
        key = (entry.get("user_id"), entry.get("candidate_id"))
        by_key[key] = entry if key not in by_key else None
    changed = 0
    for row, query in zip(rows, queries):
        item = by_key.get((query["user_id"], query["candidate_id"]))
        if not item or not item.get("delivery_id"):
            continue
        if query["delivery_id"]:
            if query["delivery_id"] != item["delivery_id"]:
                continue
        else:
            # Legacy jobs have no receipt ID. Require exactly one scoped
            # event inside the original delivery window for this resume.
            start = max(row["created"], row["resume_created"] or 0)
            if not start - 5 <= float(item.get("created") or 0) <= row["updated"] + 5:
                continue
        state = item.get("state")
        error = ""
        if state == "uploaded_to_ceipal" and item.get("applicant_id") and item.get("resume_submitted") is True:
            status = "uploaded"
        elif state == "already_in_ceipal" and item.get("applicant_id"):
            status = "already_in_ceipal"
        elif state in {"queued", "retrying", "verifying"}:
            status = "halo_pending"
        elif state in {"failed", "needs_review"}:
            status = "indeterminate"
            error = "Halo could not confirm delivery. Check CEIPAL before any manual action."
        else:
            continue
        receipt = {key: item[key] for key in ("delivery_id", "state", "applicant_id", "checked",
                                              "resume_submitted") if key in item}
        if status == "halo_pending" and row["status"] == status and receipt == row["receipt"]:
            # The read lease already schedules another check. Don't rewrite
            # the same route and delivery on every poll of the backlog.
            continue
        changed += int(store.save_ceipal_receipt(row, status, receipt, error))
    return changed


def _watch_receipts():
    while not _STOP.is_set():
        try:
            count = reconcile_receipts()
        except Exception as exc:
            logging.getLogger("medhunt.ceipal").warning("CEIPAL receipt check failed (%s)", type(exc).__name__)
            count = 0
        _STOP.wait(2 if count == 100 else 12)


def _run() -> None:
    while not _STOP.is_set():
        started = time.monotonic()
        try:
            processed = process_once()
        except Exception:
            logging.getLogger("medhunt.ceipal").exception("CEIPAL delivery dispatcher failed")
            processed = None
        if processed is None:
            _STOP.wait(3.0)
        else:
            logging.getLogger("medhunt.ceipal").info(
                "Ceipal delivery status=%s duration_seconds=%.2f",
                processed.get("status"), time.monotonic() - started,
            )


def start() -> None:
    global _THREADS
    if not (config.MEDHUNT_HEALTHBOARD_SERVICE_TOKEN and healthboard_auth.enabled()):
        return
    with _THREAD_LOCK:
        if any(thread.is_alive() for thread in _THREADS):
            return
        _STOP.clear()
        _THREADS = [
            threading.Thread(
                target=_run, name=f"medhunt-ceipal-delivery-{index + 1}", daemon=True,
            )
            for index in range(config.CEIPAL_DELIVERY_WORKERS)
        ]
        _THREADS.append(threading.Thread(target=_watch_receipts, name="ceipal-receipts", daemon=True))
        for thread in _THREADS:
            thread.start()


def stop(timeout: float = 5.0) -> None:
    global _THREADS
    with _THREAD_LOCK:
        threads = list(_THREADS)
        _STOP.set()
    for thread in threads:
        if thread.is_alive():
            thread.join(max(0.0, float(timeout)))
    with _THREAD_LOCK:
        if not any(thread.is_alive() for thread in threads):
            _THREADS = []

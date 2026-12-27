"""Production Medhunt lookups. Only advance to the experimental Hub on a miss or failure."""
from __future__ import annotations

import json
import os
import time

from . import apify_lookup as apify, config, healthboard_auth, quick_sourcer_client as hub
from . import resume_identity, store

JOB = "apify_primary"
HUB = "experimental_hub"


def enabled():
    # Activate only on the authenticated service with the dedicated Apify credential.
    return (healthboard_auth.enabled() and apify.configured()
            and os.getenv("MEDHUNT_APIFY_PRIMARY", "1").strip().lower() in ("1", "true", "yes", "on"))


def fallback_ready():
    return bool(config.QUICK_SOURCER_JOBS_API_KEY and config.QUICK_SOURCER_JOBS_BASE_URL)


def _usable(record, name):
    if record.get("status") != "found":
        return False
    if not resume_identity.names_match(name, record.get("name")):
        return False
    public = hub.public_lookup_result(record)
    return bool(public["phones"] or public["emails"])


def _reason(record):
    if record.get("error") == "Apify returned a different name. No contacts saved.":
        return "different_name"
    return "no_usable_contact"


def _failed(message, meta):
    return {**hub._empty("error", message), **meta}


def _hub_record(payload, name, meta):
    if not isinstance(payload, dict):
        return _failed("Invalid experimental Hub response.", meta)
    result = hub.normalize(payload)
    if result["status"] not in ("found", "not_found"):
        return _failed("Experimental Hub did not complete the lookup.", meta)
    if not _usable(result, name):
        return {**hub._empty("not_found"), **meta}
    return {**result, **meta}


def _write(candidate, result):
    """Commit only the winning record. Never overwrite good contacts on a miss."""
    cid = int(candidate["id"])
    source = result["lookup_provider"]
    metadata = {key: result[key] for key in (
        "lookup_provider", "apify_run_id", "fallback_reason", "upstream_job_id",
        "upstream_status", "hub_submitted_at", "hub_attempts",
    ) if key in result}
    if result["status"] != "found":
        return {**hub.public_lookup_result(result), **metadata}
    current = store.get_candidate(cid)
    if not current or not resume_identity.names_match(current.get("name"), result["name"]):
        return {**hub.public_lookup_result(hub._empty("error", "Candidate changed during lookup.")), **metadata}
    provider = apify.SOURCE if source == apify.SOURCE else hub.CONTACT_SOURCE
    saved = hub.apply_to_candidate(cid, result, provider=provider)
    return {**saved, "source": result.get("source") or source, **metadata}


def find(name, location, *, budget=155):
    """Synchronous candidate/details routes. Never use the ordinary /find credentials."""
    until = time.monotonic() + budget
    meta = {"lookup_provider": HUB}
    try:
        primary = apify.find(name, location, wait_seconds=min(90, budget / 2), display=False)
    except apify.LookupFailure:
        meta["fallback_reason"] = "apify_unavailable"
    else:
        if _usable(primary, name):
            return {**primary, "lookup_provider": apify.SOURCE}
        meta.update(apify_run_id=primary.get("apify_run_id"), fallback_reason=_reason(primary))
    remaining = until - time.monotonic()
    if not fallback_ready() or remaining < 1:
        return _failed("Experimental Hub unavailable or time budget exhausted.", meta)
    try:
        payload = hub._call("POST", "/find", {"name": name, "location": location},
                            jobs=True, budget=remaining)
    except Exception:
        return _failed("Experimental Hub request failed.", meta)
    return _hub_record(payload, name, meta)


def lookup(candidate):
    result = find(candidate["name"], candidate.get("location") or "", budget=55)
    return _write(candidate, result)


def public_record(name, location):
    result = find(name, location)
    visible = hub.public_lookup_result(result)
    result["emails"] = visible["emails"]
    result["phones"] = [row for row in result["phones"] if row["value"] in visible["phones"]]
    return result


def _defer(job, state, delay):
    store.finish_contact_lookup_job(int(job["id"]), "retry", state, retry_at=time.time() + delay)


def _advance_hub(job, candidate, state):
    """A pending Hub job can only be polled, never sent back to the paid provider."""
    state["lookup_provider"] = HUB
    if not fallback_ready():
        return _write(candidate, _failed("Experimental Hub not configured.", state))
    if not state.get("upstream_job_id"):
        try:
            rid = hub.submit_lookup_job(candidate["name"], candidate.get("location") or "")
        except Exception:
            return _write(candidate, _failed("Experimental Hub submission failed.", state))
        state.update(upstream_job_id=rid, hub_submitted_at=time.time(), upstream_status="queued")
        return _defer(job, state, 3)
    if time.time() - state["hub_submitted_at"] > 300:
        return _write(candidate, _failed("Experimental Hub timed out.", state))
    try:
        reply = hub.get_lookup_job(state["upstream_job_id"])
    except Exception:
        return _defer(job, state, 5)
    status = str(reply.get("status") or "").casefold()
    state.update(upstream_status=status, hub_attempts=reply.get("attempts"))
    if status in ("queued", "running"):
        return _defer(job, state, 4)
    if status != "completed":
        return _write(candidate, _failed("Experimental Hub lookup failed.", state))
    return _write(candidate, _hub_record(reply.get("result"), candidate["name"], state))


def advance(job, candidate):
    state = job.get("result") or {}
    if isinstance(state, str):
        state = json.loads(state)
    if state.get("upstream_job_id") or state.get("lookup_provider") == HUB:
        return _advance_hub(job, candidate, state)
    state["lookup_provider"] = apify.SOURCE
    rid = state.get("apify_run_id")
    if not enabled():
        reason = "primary_disabled"
    elif not rid and int(job["attempts"]) > 1:
        # A worker may have died after the paid POST but before saving the run ID.
        reason = "interrupted_submission"
    elif not rid:
        try:
            rid = apify.start(candidate["name"], candidate.get("location") or "")
        except apify.LookupFailure:
            reason = "apify_submit_failed"
        else:
            state.update(apify_run_id=rid, submitted_at=time.time())
            return _defer(job, state, 1.5)
    elif time.time() - state["submitted_at"] > 125:
        reason = "apify_timeout"
    else:
        try:
            record = apify.poll(rid, candidate["name"], display=False)
        except apify.LookupFailure:
            reason = "apify_unavailable"
        else:
            if record is None:
                return _defer(job, state, 2)
            if _usable(record, candidate["name"]):
                return _write(candidate, {**record, **state})
            reason = _reason(record)
    state["fallback_reason"] = reason
    return _advance_hub(job, candidate, state)

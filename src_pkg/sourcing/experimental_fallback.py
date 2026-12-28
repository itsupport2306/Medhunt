"""Experimental-first v57 queue path. No paid requests before the Hub finishes or fails."""
import hashlib
import json
import os
import time

from . import apify_lookup as apify, healthboard_auth, quick_sourcer_client as hub, store

PROVIDER = "apify_fallback"
HUB = "experimental_hub"


def medhunt2():
    return os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip().lower() == "medhunt2.onrender.com"


def enabled():
    default = "1" if medhunt2() else "0"
    return (os.getenv("MEDHUNT_APIFY_FALLBACK", default).strip().lower() in {"1", "yes", "true", "on"}
            and healthboard_auth.enabled() and apify.configured())


def fingerprint(candidate):
    fields = [str(candidate.get(k) or "").strip().casefold()
              for k in ("id", "name", "location", "source", "source_id")]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def empty(status, **info):
    return {"status": status, "emails": [], "phones": [], "phone_contacts": [],
            "resume_required": False, "location_match": None, **info}


def hub_result(candidate, record):
    public = hub.public_lookup_result(record)
    if public["phones"] or public["emails"]:
        return hub.apply_to_candidate(candidate["id"], record)
    # Do not look for another phone to get around a suppression.
    if record.get("phones") or record.get("emails"):
        public["suppressed"] = True
    if public["status"] == "found":
        public["status"] = "not_found"
    return public


def schedule(job, candidate, primary):
    if primary.get("phones") or primary.get("emails") or primary.get("suppressed"):
        return {**primary, "lookup_provider": HUB}
    state = {"fallback_stage": "apify", "candidate_key": fingerprint(candidate),
             "expected_attempt": int(job["attempts"]) + 1, "waiting_since": time.time(),
             "hub_outcome": "failed" if primary.get("status") == "failed" else "not_found"}
    for key in ("api_response", "upstream_job_id", "upstream_status", "hub_attempts", "hub_submitted_at"):
        if key in primary:
            state[key] = primary[key]
    # Persist the transition before any billable call. A reclaimed lease cannot repeat the POST.
    store.finish_contact_lookup_job(job["id"], "retry", state, retry_at=time.time())
    return None


def advance(job, candidate, state):
    info = {k: state[k] for k in ("hub_outcome", "api_response", "upstream_job_id",
                                "upstream_status", "hub_attempts", "apify_run_id") if k in state}
    info["lookup_provider"] = PROVIDER

    def failure(reason):
        return empty("failed", **info, apify_outcome="failed", error=reason)

    if not enabled() or fingerprint(candidate) != state["candidate_key"]:
        return failure("Fallback disabled or candidate changed.")
    rid = state.get("apify_run_id")
    now = time.time()
    if now - state.get("submitted_at", state["waiting_since"]) > (150 if rid else 90):
        return failure("Apify time limit reached.")
    if not rid:
        if int(job["attempts"]) != state["expected_attempt"]:
            return failure("Unconfirmed prior submission. No repeat charge attempted.")
        try:
            state["apify_run_id"] = apify.start(candidate["name"], candidate.get("location") or "")
        except apify.CapacityBusy as exc:
            retries = state.get("rejections", 0) + int(isinstance(exc, apify.ConcurrencyLimit))
            if retries > apify.MAX_CONCURRENCY_RETRIES:
                return failure("Apify concurrency limit reached.")
            state["rejections"] = retries
            store.defer_contact_lookup_job(job["id"], "apify_capacity", state=state,
                                           retry_at=time.time() + apify._retry_delay(retries))
            return None
        except apify.LookupFailure:
            return failure("Apify submission failed.")
        state["submitted_at"] = time.time()
    else:
        try:
            record = apify.poll(rid, candidate["name"], display=True)
        except apify.LookupFailure:
            return failure("Apify did not return a complete result.")
        if record is not None:
            current = store.get_candidate(job["candidate_id"])
            if not current or fingerprint(current) != state["candidate_key"]:
                return failure("Candidate changed while awaiting Apify.")
            display = record.get("apify_display") or {}
            info["apify_display"] = display
            if record.get("error"):
                return failure("Apify returned incomplete data.")
            public = hub.public_lookup_result(record)
            if public["emails"] or public["phones"]:
                saved = apify.apply(current, record)
                return {**saved, **info, "apify_outcome": "found"}
            return miss(info)
    store.finish_contact_lookup_job(job["id"], "retry", state, retry_at=time.time() + 2)
    return None


def miss(info):
    status = "failed" if info["hub_outcome"] == "failed" else "not_found"
    return empty(status, **info, apify_outcome="not_found")


def response_for(job):
    """Only queried by Halo after user, run and candidate scoping."""
    result = job.get("result") or {}
    response = apify.redact_contacts(result["api_response"]) if result.get("api_response") else None
    display = result.get("apify_display") or {}
    staged = result.get("lookup_provider") == PROVIDER
    pilot = job.get("job_source") == apify.JOB
    outcome = result.get("status") or job["status"]
    if outcome == "found" and not (result.get("phones") or result.get("emails")):
        outcome = "not_found"
    if not (staged or pilot):
        return {"available": response is not None, "lookup_status": outcome, "api_response": response,
                "message": "" if response is not None else "No saved experimental response."}
    clean = apify.display_record(display) if display else {}
    if clean and outcome == "not_found":
        # Old pilot rows can have a usable display payload despite a name-only rejection.
        try:
            previous = apify.parse([clean], "", display=False)
            visible = hub.public_lookup_result(previous)
            if visible["phones"] or visible["emails"]:
                outcome = "found"
        except apify.LookupFailure:
            pass
    return {"available": True, "lookup_status": outcome,
            "experimental": {"status": result.get("hub_outcome"), "response": response} if staged else None,
            "apify": {"status": result.get("apify_outcome", outcome), "record": clean}}

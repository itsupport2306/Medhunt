from __future__ import annotations

import httpx
import hashlib
import json
import logging
from collections import deque
import threading
import time

from . import (
    experimental_fallback as fallback, apify_lookup, ats_routing, ceipal_delivery, config, healthboard_auth, nexus_delivery,
    production_lookup, quick_sourcer_client, store, api12_lookup,
)


_IDLE_SECONDS = 30.0
_THREAD_LOCK = threading.Lock()
# Quick Sourcer lookups can take up to 150 seconds. Do not replay a slow or
# failed extension request from the backend; return its terminal failure so
# the user can decide whether to retry it. Halo backfill retains its retries.
_EXTENSION_MAX_ATTEMPTS = 1
_HALO_BACKFILL_MAX_ATTEMPTS = 3
_UPSTREAM_POLL_SECONDS = 5.0


def _routed_job(job):
    source = job.get("job_source")
    return source == "experimental_extension" or (
        source in {"extension", "halo_backfill"} and fallback.routes_experimental()
    )


def _use_experimental_jobs(job: dict) -> bool:
    if _routed_job(job):
        return True
    saved = job.get("result") or {}
    if isinstance(saved, str):
        try:
            saved = json.loads(saved)
        except ValueError:
            saved = {}
    if isinstance(saved, dict) and saved.get("upstream_job_id"):
        return True
    raw_user_id = str(job.get("requested_by") or "").strip()
    user_id = raw_user_id.casefold()
    identity = store.get_user_identity(raw_user_id) if raw_user_id and config.QUICK_SOURCER_JOBS_USERS else None
    email = str((identity or {}).get("email") or "").strip().casefold()
    return bool(
        config.QUICK_SOURCER_USE_JOBS or (
            (user_id in config.QUICK_SOURCER_JOBS_USERS or email in config.QUICK_SOURCER_JOBS_USERS)
            and config.QUICK_SOURCER_JOBS_BASE_URL
            and config.QUICK_SOURCER_JOBS_API_KEY
        )
    )


def _experimental_job(job: dict, candidate: dict, *, with_fallback=False) -> dict | None:
    """Advance a Hub job one step without occupying a worker while it runs."""
    saved = job.get("result") or {}
    if isinstance(saved, str):
        try:
            saved = json.loads(saved)
        except ValueError:
            saved = {}
    upstream_id = str(saved.get("upstream_job_id") or "") if isinstance(saved, dict) else ""
    submitted_at = saved.get("hub_submitted_at") if isinstance(saved, dict) else None
    # Keep v57's contact-only success rule even with the paid fallback disabled.
    require_contact = with_fallback or config.is_medhunt2()
    options = {"project": fallback.hub_result} if require_contact else {}
    if with_fallback and submitted_at and time.time() - submitted_at > 300:
        return {"status": "failed", "upstream_job_id": upstream_id, "upstream_status": "timeout"}
    had_upstream_id = bool(upstream_id)
    if not upstream_id:
        cached = quick_sourcer_client.cached_candidate_lookup(
            int(job["candidate_id"]), candidate,
            experimental_only=_routed_job(job), **options,
        )
        if cached:
            return cached
        name = str(candidate.get("name") or "").strip()
        if not name:
            return {"status": "failed", "error": "Candidate name is missing."}
        upstream_id = quick_sourcer_client.submit_lookup_job(name, str(candidate.get("location") or ""))
        submitted_at = time.time()
    else:
        try:
            upstream = quick_sourcer_client.get_lookup_job(upstream_id)
        except Exception as exc:
            # Limit consecutive transport errors, not time spent queued or running.
            # A successful poll resets the counter when the next state is saved.
            failures = int(saved.get("poll_failures") or 0) + 1
            if config.is_medhunt2() and failures >= 8:
                return {"status": "failed", "error": "Experimental job status unavailable.",
                        "upstream_job_id": upstream_id, "upstream_status": "poll_error",
                        "hub_submitted_at": submitted_at}
            store.finish_contact_lookup_job(
                int(job["id"]), "retry", {"upstream_job_id": upstream_id,
                                           "hub_submitted_at": submitted_at, "poll_failures": failures},
                error=f"poll_{type(exc).__name__}",
                retry_at=time.time() + 15,
            )
            return None
        state = str(upstream.get("status") or "").casefold()
        if state == "completed":
            payload = upstream.get("result")
            if not isinstance(payload, dict):
                return {"status": "failed", "error": "Hub completed without a result.",
                        "upstream_job_id": upstream_id, "upstream_status": state,
                        "hub_attempts": upstream.get("attempts")}
            result = quick_sourcer_client.complete_lookup_job(int(job["candidate_id"]), candidate, payload, **options)
            result["upstream_job_id"] = upstream_id
            result["upstream_status"] = state
            result["hub_attempts"] = upstream.get("attempts")
            result["hub_submitted_at"] = submitted_at
            result["hub_created_at"] = upstream.get("created_at")
            result["hub_updated_at"] = upstream.get("updated_at")
            return result
        if state == "failed":
            return {"status": "failed", "error": str(upstream.get("error") or "Hub lookup failed.")[:200],
                    "upstream_job_id": upstream_id, "upstream_status": state,
                    "hub_attempts": upstream.get("attempts"),
                    "hub_submitted_at": submitted_at,
                    "hub_created_at": upstream.get("created_at"),
                    "hub_updated_at": upstream.get("updated_at")}
        if state not in {"queued", "running"}:
            return {"status": "failed", "error": f"Hub returned unknown status: {state or 'empty'}.",
                    "upstream_job_id": upstream_id, "upstream_status": state,
                    "hub_attempts": upstream.get("attempts"),
                    "hub_submitted_at": submitted_at}
    store.finish_contact_lookup_job(
        int(job["id"]), "retry", {"upstream_job_id": upstream_id,
                                    "upstream_status": state if had_upstream_id else "queued",
                                    "hub_attempts": upstream.get("attempts") if had_upstream_id else None,
                                    "hub_submitted_at": submitted_at,
                                    "hub_created_at": upstream.get("created_at") if had_upstream_id else None},
        retry_at=time.time() + _UPSTREAM_POLL_SECONDS,
    )
    return None


def _terminal(job: dict, status: str, result: dict) -> dict:
    store.finish_contact_lookup_job(int(job["id"]), status, result)
    candidate_id = int(job["candidate_id"])
    user_id = str(job.get("requested_by") or "")
    if status != "succeeded" and user_id and str(job.get("job_source") or "") != "halo_backfill":
        route = store.get_candidate_ats_route(candidate_id, user_id)
        eligibility = dict((route or {}).get("eligibility") or {})
        if eligibility.pop("nexus_classification_pending", None):
            store.set_candidate_ats_route(candidate_id, user_id, "nexus", eligibility)
    run_id = str(job.get("run_id") or "")
    public_status = str(result.get("status") or status)
    provider = apify_lookup.SOURCE if job.get("job_source") == apify_lookup.JOB else "quick_sourcer"
    if job.get("job_source") == api12_lookup.JOB:
        provider = api12_lookup.SOURCE
    if job.get("job_source") == production_lookup.JOB:
        provider = result.get("lookup_provider") or production_lookup.JOB
    if _routed_job(job):
        provider = fallback.PROVIDER if result.get("lookup_provider") == fallback.PROVIDER else fallback.HUB
    if public_status == "found" and not (result.get("phones") or result.get("emails")):
        public_status = "not_found"
    store.record_enrichment_event(
        user_id or "local", candidate_id, public_status,
        provider=provider, run_id=run_id,
    )
    try:
        candidate = store.get_candidate(candidate_id) or {}
        identity = f"{user_id}|{run_id}|{candidate_id}|{public_status}"
        if str(job.get("job_source") or "") != "halo_backfill":
            healthboard_auth.report_enrichment_service(
                user_id=user_id,
                event_id=hashlib.sha256(identity.encode()).hexdigest()[:32],
                candidate_id=candidate_id,
                status=public_status,
                source=str(candidate.get("source") or provider),
                **({"provider": provider} if provider != "quick_sourcer" else {}),
                run_id=run_id,
            )
    except Exception as exc:
        logging.getLogger("medhunt.analytics").warning(
            "Queued enrichment reporting failed (%s).", type(exc).__name__,
        )
    return {"status": status, "job_id": int(job["id"])}


def _retry(job: dict, reason: str, result: dict | None = None) -> dict:
    attempts = max(1, int(job.get("attempts") or 1))
    max_attempts = (
        _HALO_BACKFILL_MAX_ATTEMPTS
        if str(job.get("job_source") or "") == "halo_backfill"
        else _EXTENSION_MAX_ATTEMPTS
    )
    saved = job.get("result") or {}
    paid = reason == "fallback_failed" or (isinstance(saved, dict) and saved.get("fallback_stage") == "apify")
    if paid or (config.is_medhunt2() and (result or {}).get("upstream_status") in {"failed", "poll_error"}):
        # The Hub handles its own retries. Do not resubmit a terminal job or a paid run.
        max_attempts = 1
    if attempts >= max_attempts:
        failure = dict(result or {})
        result = {
            "status": "failed", "emails": [], "phones": [],
            "phone_contacts": [], "resume_required": False,
            "location_match": None,
            "error": str(failure.get("error") or reason),
        }
        if failure.get("api_response") is not None:
            result["api_response"] = failure["api_response"]
        if _routed_job(job):
            result["lookup_provider"] = fallback.PROVIDER if paid and not config.is_medhunt2() else fallback.HUB
            for key in ("upstream_job_id", "upstream_status", "hub_attempts",
                        "hub_submitted_at", "hub_created_at", "hub_updated_at"):
                if failure.get(key) is not None:
                    result[key] = failure[key]
        if str(job.get("job_source") or "") == "halo_backfill":
            try:
                healthboard_auth.report_halo_profile_backfill(
                    profile_id=str(job.get("external_ref") or ""),
                    candidate_id=int(job["candidate_id"]), status="failed",
                    result={key: value for key, value in result.items() if key != "api_response"},
                    attempts=attempts,
                )
            except Exception:
                logging.getLogger("medhunt.lookup").warning(
                    "Could not report terminal Halo backfill failure for candidate %s.",
                    job.get("candidate_id"),
                )
        return _terminal(job, "failed", result)
    delay = 15.0 * (3 ** (attempts - 1))
    store.finish_contact_lookup_job(
        int(job["id"]), "retry", {}, error=reason,
        retry_at=time.time() + delay,
    )
    return {"status": "retry", "job_id": int(job["id"]), "retry_in": delay}


def _process_job(job: dict) -> dict:
    candidate_id = int(job["candidate_id"])
    if store.contact_lookup_paused(str(job.get("requested_by") or "")):
        store.defer_contact_lookup_job(int(job["id"]))
        return {"status": "paused", "job_id": int(job["id"])}
    api12 = job.get("job_source") == api12_lookup.JOB
    pilot = job.get("job_source") == apify_lookup.JOB
    production = job.get("job_source") == production_lookup.JOB
    state = job.get("result") or {}
    if isinstance(state, str):
        state = json.loads(state)
    paid_stage = _routed_job(job) and state.get("fallback_stage") == "apify"
    if pilot:
        if not apify_lookup.configured():
            return _retry(job, "Apify test is disabled.")
    elif _routed_job(job):
        if not paid_stage and not (config.QUICK_SOURCER_JOBS_BASE_URL and config.QUICK_SOURCER_JOBS_API_KEY):
            return _retry(job, "experimental_hub_unconfigured")
    elif not production and not api12 and not quick_sourcer_client.configured():
        return _retry(job, "lookup_provider_unavailable")
    candidate = store.get_candidate(candidate_id)
    if not candidate:
        return _terminal(job, "failed", {
            "status": "failed", "emails": [], "phones": [],
            "phone_contacts": [], "resume_required": False,
            "location_match": None,
            "error": "Candidate record is missing from Medhunt2.",
        })
    try:
        if str(job.get("job_source") or "") == "halo_backfill":
            healthboard_auth.report_halo_profile_backfill(
                profile_id=str(job.get("external_ref") or ""),
                candidate_id=candidate_id, status="processing", result={},
                attempts=int(job.get("attempts") or 0),
            )
        if api12:
            try:
                result = api12_lookup.advance(job, candidate)
            except api12_lookup.LookupFailure as exc:
                return _retry(job, str(exc))
            if result is None:
                return {"status": "pending", "job_id": int(job["id"])}
        elif production:
            result = production_lookup.advance(job, candidate)
            if result is None:
                return {"status": "pending", "job_id": int(job["id"])}
            if result.get("status") == "failed":
                return _terminal(job, "failed", result)
        elif pilot:
            try:
                result = apify_lookup.advance(job, candidate)
            except apify_lookup.LookupFailure as exc:
                return _retry(job, str(exc))
            if result is None:
                return {"status": "pending", "job_id": int(job["id"])}
        elif _routed_job(job) and config.is_medhunt2():
            # A deployment may reclaim a job between the Hub and a paid submission.
            # Keep the Hub outcome, or resume polling the same ID if it was slow.
            # Never submit a second search or replay a completed delivery.
            if paid_stage and state.get("candidate_key") != fallback.fingerprint(candidate):
                result = fallback.empty("failed", error="Candidate changed during lookup.")
            elif paid_stage and state.get("hub_outcome") == "not_found":
                info = {key: state[key] for key in ("api_response", "upstream_job_id",
                        "upstream_status", "hub_attempts", "hub_submitted_at") if key in state}
                result = fallback.empty("not_found", **info)
            elif paid_stage and not (state.get("upstream_status") == "timeout" and state.get("upstream_job_id")):
                result = fallback.empty("failed", error="Experimental lookup failed.",
                                        upstream_status=state.get("upstream_status"),
                                        upstream_job_id=state.get("upstream_job_id"))
            else:
                result = _experimental_job(job, candidate)
                if result is None:
                    return {"status": "pending", "job_id": int(job["id"])}
            result["lookup_provider"] = fallback.HUB
        elif paid_stage:
            result = fallback.advance(job, candidate, state)
            if result is None:
                return {"status": "pending", "job_id": int(job["id"])}
            if result["status"] == "failed":
                if job.get("job_source") == "halo_backfill":
                    return _retry(job, "fallback_failed", result)
                return _terminal(job, "failed", result)
        elif _routed_job(job) and fallback.enabled():
            try:
                primary = _experimental_job(job, candidate, with_fallback=True)
            except (httpx.HTTPError, ValueError, OSError):
                primary = {"status": "failed"}
            result = fallback.schedule(job, candidate, primary) if primary is not None else None
            if result is None:
                return {"status": "pending", "job_id": int(job["id"])}
        elif _use_experimental_jobs(job):
            result = _experimental_job(job, candidate)
            if result is None:
                return {"status": "pending", "job_id": int(job["id"])}
        else:
            result = quick_sourcer_client.lookup_candidate(
                candidate_id, candidate=candidate,
            )
        if result.get("status") == "failed":
            return _retry(job, "temporary_lookup_failure", result)
        if str(job.get("job_source") or "") == "halo_backfill":
            # Never include provider diagnostics in a contact callback.
            healthboard_auth.report_halo_profile_backfill(
                profile_id=str(job.get("external_ref") or ""),
                candidate_id=candidate_id,
                status=str(result.get("status") or "failed"),
                result={key: value for key, value in result.items()
                        if key not in {"api_response", "apify_display", "apify_run_id"}},
                attempts=int(job.get("attempts") or 0),
            )
            status = "succeeded" if result.get("status") == "found" else "not_found"
            return _terminal(job, status, result)
        destination = "ceipal" if str(job.get("delivery_target") or "nexus").casefold() == "ceipal" else "nexus"
        user_id = str(job.get("requested_by") or "")
        ats_routing.set_candidate_target(candidate_id, destination, user_id)
        found = result.get("status") == "found"
        if found:
            result["ats_destination"] = destination
        status = "succeeded" if result.get("status") == "found" else "not_found"
        terminal = _terminal(job, status, result)
        # Make the contact result visible to the extension before doing
        # optional ATS work. A newly enriched candidate normally has no resume
        # yet, and resume capture will queue delivery when it is saved.
        if found and destination == "nexus":
            try:
                nexus_delivery.queue_latest_resume_if_ready(candidate_id, user_id)
            except Exception as exc:
                logging.getLogger("medhunt.nexus").warning(
                    "Nexus queueing deferred for candidate %s (%s).",
                    candidate_id, type(exc).__name__,
                )
        elif found and destination == "ceipal" and result.get("resume_required"):
            try:
                ceipal_delivery.queue_saved_indeed(candidate, user_id)
            except Exception as exc:
                logging.getLogger("medhunt.ceipal").warning(
                    "Ceipal queueing deferred for candidate %s (%s).",
                    candidate_id, type(exc).__name__,
                )
        return terminal
    except Exception as exc:
        logging.getLogger("medhunt.lookup").warning(
            "Queued candidate lookup failed for id %s (%s).",
            candidate_id, type(exc).__name__,
        )
        return _retry(job, f"unexpected_{type(exc).__name__}")


def process_once() -> dict | None:
    job = store.claim_contact_lookup_job()
    return _process_job(job) if job else None


class _LookupPool:
    """One dispatcher per lifespan. Claim only as many jobs as can run now."""

    def __init__(self, limit: int):
        self.limit = limit
        self.stop = threading.Event()
        self.submitted = threading.Event()
        self.changed = threading.Condition()
        self.ready = deque()
        self.workers: set[threading.Thread] = set()
        self.busy = 0
        self.dispatcher = threading.Thread(
            target=self.dispatch, name="contact-lookup-dispatcher", daemon=True,
        )

    def run(self) -> None:
        while True:
            with self.changed:
                self.changed.wait_for(
                    lambda: self.ready or self.stop.is_set(), timeout=_IDLE_SECONDS,
                )
                if not self.ready or self.stop.is_set():
                    # Retire under the same lock used to count available workers.
                    self.workers.remove(threading.current_thread())
                    return
                job = self.ready.popleft()
                self.busy += 1
            try:
                _process_job(job)
            except Exception:
                logging.getLogger("medhunt.lookup").exception("Contact lookup queue worker failed")
            finally:
                del job
                with self.changed:
                    was_full = self.busy + len(self.ready) == self.limit
                    self.busy -= 1
                    if was_full:
                        self.changed.notify_all()

    def dispatch(self) -> None:
        while not self.stop.is_set():
            with self.changed:
                self.changed.wait_for(
                    lambda: self.stop.is_set() or self.busy + len(self.ready) < self.limit,
                )
                if self.stop.is_set():
                    return
                capacity = self.limit - self.busy - len(self.ready)
            # Clear before claiming so an enqueue that races a DB read always
            # wakes us. Retain periodic polls for retries and other processes.
            self.submitted.clear()
            try:
                jobs = store.claim_contact_lookup_jobs(capacity)
            except Exception:
                logging.getLogger("medhunt.lookup").exception("Contact lookup dispatcher failed")
                self.stop.wait(2.0)
                continue
            if not jobs:
                self.submitted.wait(1.0)
                continue
            with self.changed:
                if self.stop.is_set():
                    return
                self.ready.extend(jobs)
                del jobs
                self.changed.notify_all()
                while len(self.workers) < min(self.limit, self.busy + len(self.ready)):
                    worker = threading.Thread(target=self.run, name="contact-lookup-queue", daemon=True)
                    try:
                        worker.start()
                    except RuntimeError:
                        # Leave the dispatcher alive even if the host is briefly
                        # out of thread slots. Existing workers can drain ready.
                        logging.getLogger("medhunt.lookup").exception("Could not start lookup worker")
                        if self.workers:
                            break
                        if self.stop.wait(1.0):
                            return
                        continue
                    self.workers.add(worker)

    def close(self) -> None:
        self.stop.set()
        self.submitted.set()
        with self.changed:
            self.changed.notify_all()
            threads = [self.dispatcher, *self.workers]
        deadline = time.monotonic() + 3.0
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))


_pool: _LookupPool | None = None


def notify_submission() -> None:
    pool = _pool
    if pool:
        pool.submitted.set()


def worker_counts() -> tuple[int, int]:
    pool = _pool
    if not pool:
        return 0, 0
    with pool.changed:
        return pool.busy, len(pool.workers)


def start() -> None:
    global _pool
    with _THREAD_LOCK:
        if _pool and _pool.dispatcher.is_alive():
            return
        _pool = _LookupPool(config.CONTACT_LOOKUP_MAX_CONCURRENT)
        _pool.dispatcher.start()


def stop() -> None:
    global _pool
    with _THREAD_LOCK:
        if _pool:
            _pool.close()
            _pool = None

"""Server-only Apify adapter shared by production and the version 57 pilot."""
from __future__ import annotations

import json
import os
import random
import re
import time
import uuid
import httpx

from . import config, person_name, quick_sourcer_client as records, store
from .outbound_tls import verified_context

ACTOR = "VmfhYQ9tW4ijMWpuN"
TESTERS = frozenset({
    "lucky@radixsol.com",
    "kirti.s@radixsol.com",
    "radhekrishn1701@gmail.com",
    "shiwani.j@radixsol.com",
    "ricky@radixsol.com",
    "ashwin.b@radixsol.com",
})
SOURCE = "apify_truepeoplesearch"
JOB = "apify_extension"
FIELDS = "source,fullName,givenName,familyName,primaryPhone,phones,phoneDetails,emails,currentAddress,recordFetchedAt,scrapedAt,freePlanNote"
ROOT = "https://api.apify.com/v2/"


class LookupFailure(Exception):
    """Only constant, user-safe messages may cross the extension boundary."""


class CapacityBusy(LookupFailure):
    """No submission was made, or the provider explicitly rejected it."""


class ConcurrencyLimit(CapacityBusy):
    """Apify refused this start because the account has too many active runs."""


class StartRejected(LookupFailure):
    """A definitive client error. Free the reservation but do not retry."""


MAX_CONCURRENCY_RETRIES = 5


def _retry_delay(rejections):
    return min(30, 2 ** rejections) + random.uniform(0, 0.75)


def _token():
    # Medhunt2 is Experimental-only, including pilot endpoints and old queue entries.
    # Keep historical results readable without allowing outbound Apify requests.
    if config.is_medhunt2():
        return ""
    return os.getenv("APIFY_TEST_TOKEN", "").strip()


def configured():
    return bool(_token())


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9]{8,36}", value):
        raise LookupFailure("Invalid Apify response identifier.")
    return value


def _request(path, body=None):
    token = _token()
    if not token:
        raise LookupFailure("Apify test is disabled.")
    try:
        response = httpx.request(
            "POST" if body is not None else "GET", ROOT + path, json=body,
            headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
            timeout=15, verify=verified_context(), follow_redirects=False,
        )
        if not response.is_success:
            if body is not None and 400 <= response.status_code < 500 and response.status_code != 408:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                error = payload.get("error") if isinstance(payload, dict) else None
                if (response.status_code in (402, 429) and isinstance(error, dict)
                        and error.get("type") == "concurrent-runs-limit-exceeded"):
                    raise ConcurrencyLimit("Apify concurrent run limit reached.")
                raise StartRejected(f"Apify request failed (HTTP {response.status_code}).")
            raise LookupFailure(f"Apify request failed (HTTP {response.status_code}).")
        return response.json()
    except (httpx.HTTPError, ValueError, OSError):
        raise LookupFailure("Apify response unavailable. Check runs before retrying.") from None


def _run(response, expected=None):
    run = response.get("data") if isinstance(response, dict) else None
    if not isinstance(run, dict) or run.get("actId") != ACTOR:
        raise LookupFailure("Apify returned an unexpected actor.")
    rid = _id(run.get("id"))
    if expected is not None and rid != expected:
        raise LookupFailure("Apify run mismatch.")
    return run


def start(name, location):
    name = person_name.normalize_person_name(name) or str(name or "").strip()
    query = ", ".join(filter(None, [name, str(location or "").strip()]))
    if not name or len(query) > 500 or any(x in query for x in "\n\r"):
        raise LookupFailure("Review the candidate name and location.")
    if not configured():
        raise LookupFailure("Apify test is disabled.")
    owner = uuid.uuid4().hex
    if not store.reserve_apify_run(owner):
        raise CapacityBusy("Waiting for an Apify slot.")
    try:
        rid = _run(_request(f"actors/{ACTOR}/runs?maxTotalChargeUsd=0.05&timeout=120&memory=128", {
            "names": [query], "maxItems": 1, "maxItemsPerSearch": 1, "maxConcurrency": 1,
            "demoMode": False, "includeEmails": True, "fillMissingContacts": False,
            "compact": False, "flattenedOutput": False,
        }))["id"]
    except (StartRejected, ConcurrencyLimit):
        store.cancel_apify_reservation(owner)
        raise
    # A timeout or malformed response may hide a paid run. Keep that lease
    # until expiry and never POST again on an ambiguous outcome.
    store.bind_apify_run(owner, rid)
    return rid


def _text(x):
    return x.strip()[:250] if isinstance(x, str) else ""


def _phones(row):
    phones, inactive = {}, set()
    for item in [row.get("primaryPhone"), *(row.get("phones") or []), *(row.get("phoneDetails") or [])]:
        detail = item if isinstance(item, dict) else {}
        raw = _text(detail.get("phone") or detail.get("number") or detail.get("phoneNumber") or item)
        if not re.fullmatch(r"[\d+().\s-]+", raw):
            continue
        digits = re.sub(r"\D", "", raw)
        if len(digits) == 11 and digits.startswith("1"):
            digits = digits[1:]
        if len(digits) != 10:
            continue
        if detail.get("isInactive") is True:
            inactive.add(digits)
        phone = phones.setdefault(digits, {"value": raw, "type": "", "primary": raw == row.get("primaryPhone")})
        if detail:
            phone.update(type=_text(detail.get("type")), carrier=_text(detail.get("carrier")),
                         last_reported=_text(detail.get("lastReported")))
    return [p for n, p in phones.items() if n not in inactive]


def redact_contacts(row):
    """Apply current contact suppression when reading historical data, too."""
    blocked = store.dnc_contact_keys()

    def redact(value):
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, dict):
            return {key: redact(item) for key, item in value.items()}
        if value is not None and store.contact_key(value) in blocked:
            return "[Do not contact]"
        return value

    return redact(row)


def display_record(row):
    return redact_contacts({key: row[key] for key in FIELDS.split(",") if key in row})


def parse(rows, name, *, display=True):
    if not isinstance(rows, list) or len(rows) > 1:
        raise LookupFailure("Unexpected Apify dataset.")
    result = records._empty("not_found")
    result["source"] = SOURCE
    if not rows:
        return result
    row = rows[0]
    if not isinstance(row, dict) or str(row.get("source") or "truepeoplesearch").lower() != "truepeoplesearch":
        raise LookupFailure("Unexpected Apify profile source.")
    # Display is independent of the existing automatic candidate update rules.
    if display:
        result["apify_display"] = display_record(row)
    reported = _text(row.get("fullName")) or " ".join(_text(row.get(k)) for k in ("givenName", "familyName")).strip()
    result["name"] = reported
    if row.get("freePlanNote"):
        result["error"] = "Apify returned a limited profile."
        return result
    if any(row.get(k) is not None and not isinstance(row[k], list) for k in ("phones", "phoneDetails", "emails")):
        result["error"] = "Unrecognized contact format. Review the original fields."
        return result
    # Provider name is provenance, not the selected profile's identity.
    emails = list(dict.fromkeys(_text(x).lower() for x in row.get("emails") or []
                                if re.fullmatch(r"[^\s@*]+@[^\s@*]+\.[^\s@*]+", _text(x))))
    phones = _phones(row)
    address = row.get("currentAddress")
    address = address if isinstance(address, dict) else {}
    city = _text(address.get("addressLocality") or address.get("city"))
    state = _text(address.get("addressRegion") or address.get("state"))
    place = ", ".join(filter(None, (city, state)))
    if phones or emails:
        result.update(status="found", name=reported, phones=phones, emails=emails,
                      current_address={"address": place} if place else {},
                      addresses=[place] if place else [])
    return result


def poll(rid, name, *, display=True):
    run = _run(_request("actor-runs/" + _id(rid)), rid)
    if run.get("status") in {"READY", "RUNNING", "TIMING-OUT", "ABORTING"}:
        store.update_apify_run(rid, terminal=False)
        return None
    if run.get("status") in {"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"}:
        store.update_apify_run(rid, terminal=True)
    if run.get("status") != "SUCCEEDED":
        raise LookupFailure("Apify did not finish successfully.")
    dataset = _id(run.get("defaultDatasetId"))
    result = parse(_request(f"datasets/{dataset}/items?format=json&clean=true&limit=1&fields={FIELDS}"), name,
                   display=display)
    result["apify_run_id"] = rid
    return result


def find(name, location, *, wait_seconds=145, display=True):
    deadline = time.monotonic() + wait_seconds
    rejections = 0
    while True:
        try:
            rid = start(name, location)
            break
        except CapacityBusy as exc:
            if isinstance(exc, ConcurrencyLimit):
                rejections += 1
            delay = _retry_delay(rejections)
            if rejections > MAX_CONCURRENCY_RETRIES or time.monotonic() + delay >= deadline:
                raise
            time.sleep(delay)
    while time.monotonic() < deadline:
        result = poll(rid, name, display=display)
        if result is not None:
            return result
        time.sleep(1.5)
    raise LookupFailure("Apify timed out. Check the existing run before retrying.")


def same_candidate(current, selected):
    return bool(current) and all(current.get(k) == selected.get(k) for k in
                                 ("id", "source", "source_id", "name", "location"))


def apply(candidate, result):
    # Never clear a production record because a pilot search missed or failed.
    display = {"source": SOURCE, "apify_run_id": result.get("apify_run_id")}
    if "apify_display" in result:
        display["apify_display"] = result["apify_display"]
    public = records.public_lookup_result(result)
    if public["status"] != "found" or not (public["phones"] or public["emails"]):
        if public["status"] == "found":
            public["status"] = "not_found"
        return {**public, **display}
    cid = int(candidate["id"])
    current = store.get_candidate(cid)
    if not same_candidate(current, candidate):
        raise LookupFailure("The candidate changed during lookup. No contacts saved.")
    public = records.apply_to_candidate(cid, result, provider=SOURCE)
    return {**public, **display}


def queue_start(job, candidate, state):
    """Only undo the claim when a paid run is known not to have started."""
    if int(job["attempts"]) != 1:
        raise LookupFailure("Submission interrupted. Check Apify runs before retrying.")
    try:
        return start(candidate["name"], candidate.get("location") or "")
    except CapacityBusy as exc:
        provider_busy = isinstance(exc, ConcurrencyLimit)
        retries = state.get("concurrency_retries", 0) + int(provider_busy)
        if retries > MAX_CONCURRENCY_RETRIES:
            raise
        state["concurrency_retries"] = retries
        store.defer_contact_lookup_job(
            int(job["id"]), "apify_concurrency_limit" if provider_busy else "apify_waiting_for_slot",
            state=state,
            retry_at=time.time() + _retry_delay(retries if provider_busy else 0),
        )
        return None


def advance(job, candidate):
    """Persist a paid run ID before polling. Never repeat an accepted POST."""
    state = job.get("result") or {}
    if isinstance(state, str):
        state = json.loads(state)
    rid = state.get("apify_run_id")
    if not rid:
        rid = queue_start(job, candidate, state)
        if rid is None:
            return None
        state = {"apify_run_id": rid, "submitted_at": time.time()}
    else:
        if time.time() - float(state["submitted_at"]) > 180:
            raise LookupFailure("Apify polling timed out.")
        result = poll(rid, candidate["name"])
        if result is not None:
            return apply(candidate, result)
    store.finish_contact_lookup_job(int(job["id"]), "retry", state, retry_at=time.time() + 1.5)
    return None

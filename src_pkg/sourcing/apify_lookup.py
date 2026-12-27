"""Server-only Apify adapter shared by production and the version 57 pilot."""
from __future__ import annotations

import json
import os
import re
import time
import httpx

from . import person_name, quick_sourcer_client as records, resume_identity, store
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


def configured():
    return bool(os.getenv("APIFY_TEST_TOKEN", "").strip())


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9]{8,36}", value):
        raise LookupFailure("Invalid Apify response identifier.")
    return value


def _request(path, body=None):
    token = os.getenv("APIFY_TEST_TOKEN", "").strip()
    if not token:
        raise LookupFailure("Apify test is disabled.")
    try:
        response = httpx.request(
            "POST" if body is not None else "GET", ROOT + path, json=body,
            headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
            timeout=15, verify=verified_context(), follow_redirects=False,
        )
        if not response.is_success:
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
    return _run(_request(f"actors/{ACTOR}/runs?maxTotalChargeUsd=0.05&timeout=120&memory=128", {
        "names": [query], "maxItems": 1, "maxItemsPerSearch": 1, "maxConcurrency": 1,
        "demoMode": False, "includeEmails": True, "fillMissingContacts": False,
        "compact": False, "flattenedOutput": False,
    }))["id"]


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


def display_record(row):
    """Keep the actor's requested fields intact, including nonstandard and inactive contacts."""
    blocked = store.dnc_contact_keys()

    def redact(value):
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, dict):
            return {key: redact(item) for key, item in value.items()}
        if value is not None and store.contact_key(value) in blocked:
            return "[Do not contact]"
        return value

    return {key: redact(row[key]) for key in FIELDS.split(",") if key in row}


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
    if not resume_identity.names_match(name, reported):
        result["error"] = "Apify returned a different name. No contacts saved."
        return result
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
        return None
    if run.get("status") != "SUCCEEDED":
        raise LookupFailure("Apify did not finish successfully.")
    dataset = _id(run.get("defaultDatasetId"))
    result = parse(_request(f"datasets/{dataset}/items?format=json&clean=true&limit=1&fields={FIELDS}"), name,
                   display=display)
    result["apify_run_id"] = rid
    return result


def find(name, location, *, wait_seconds=145, display=True):
    deadline = time.monotonic() + wait_seconds
    rid = start(name, location)
    while time.monotonic() < deadline:
        result = poll(rid, name, display=display)
        if result is not None:
            return result
        time.sleep(1.5)
    raise LookupFailure("Apify timed out. Check the existing run before retrying.")


def apply(candidate, result):
    # Never clear a production record because a pilot search missed or failed.
    display = {"source": SOURCE, "apify_run_id": result.get("apify_run_id")}
    if "apify_display" in result:
        display["apify_display"] = result["apify_display"]
    if result["status"] != "found":
        return {**records.public_lookup_result(result), **display}
    cid = int(candidate["id"])
    current = store.get_candidate(cid)
    if not current or not resume_identity.names_match(current.get("name"), result["name"]):
        raise LookupFailure("The candidate changed during lookup. No contacts saved.")
    public = records.apply_to_candidate(cid, result, provider=SOURCE)
    return {**public, **display}


def advance(job, candidate):
    """Persist paid run ID before polling. Never automatically repeat the POST."""
    state = job.get("result") or {}
    if isinstance(state, str):
        state = json.loads(state)
    rid = state.get("apify_run_id")
    if not rid:
        if int(job["attempts"]) != 1:
            raise LookupFailure("Submission interrupted. Check Apify runs before retrying.")
        rid = start(candidate["name"], candidate.get("location"))
        state = {"apify_run_id": rid, "submitted_at": time.time()}
    else:
        if time.time() - float(state["submitted_at"]) > 180:
            raise LookupFailure("Apify polling timed out.")
        result = poll(rid, candidate["name"])
        if result is not None:
            return apply(candidate, result)
    store.finish_contact_lookup_job(int(job["id"]), "retry", state, retry_at=time.time() + 1.5)
    return None

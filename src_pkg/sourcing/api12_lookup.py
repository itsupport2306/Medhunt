"""Server-only Medhunt2 API12 pilot. Each queue entry owns one upstream job."""
import hashlib
import json
import os
import re
import time

import httpx

from . import config, person_name, quick_sourcer_client as contacts, store
from .outbound_tls import verified_context

JOB = "api12_extension"
SOURCE = "api12"
ROOT = "https://api12.medhunt.net/v1/"
MAX_WAIT = 30 * 60


class LookupFailure(Exception):
    """Only fixed messages may be returned to a tester."""


class PollLater(Exception):
    pass


def configured():
    return config.is_medhunt2() and bool(os.environ.get("API12_TEST_KEY", "").strip())


def _request(path, body=None):
    if not configured():
        raise LookupFailure("API12 test route is disabled.")
    try:
        response = httpx.request(
            "POST" if body is not None else "GET", ROOT + path,
            headers={"X-API-Key": os.environ["API12_TEST_KEY"].strip(), "Cache-Control": "no-cache"},
            json=body, timeout=httpx.Timeout(20, connect=6), follow_redirects=False,
            verify=verified_context(), trust_env=False,
        )
    except httpx.HTTPError:
        if body is None:
            raise PollLater() from None
        raise LookupFailure("API12 submission unconfirmed. No repeat submission attempted.") from None
    if response.status_code in (401, 403):
        raise LookupFailure("API12 rejected the server credential.")
    if body is None and (response.status_code in (408, 429) or response.status_code >= 500):
        raise PollLater()
    if response.status_code != (202 if body is not None else 200):
        raise LookupFailure(f"API12 returned HTTP {response.status_code}.")
    try:
        data = response.json()
    except ValueError:
        raise LookupFailure("Invalid API12 response.") from None
    if not isinstance(data, dict):
        raise LookupFailure("Invalid API12 response.")
    return data


def fingerprint(candidate):
    identity = [candidate.get(k) for k in ("id", "source", "source_id", "source_url", "name", "location")]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def query(candidate):
    parts = person_name.normalize_person_name(candidate.get("name") or "").split()
    if len(parts) < 2:
        raise LookupFailure("API12 needs a first and last name.")
    obj = {"firstName": parts[0], "lastName": parts[-1], "location": (candidate.get("location") or "").strip()}
    if len(parts) > 2:
        obj["middleName"] = " ".join(parts[1:-1])
    return obj


def _values(obj, field):
    values = obj.get(field) or []
    return values if isinstance(values, list) else [values]


def _text(value):
    return value.strip()[:250] if isinstance(value, str) else ""


def normalize(out, job_id):
    if not isinstance(out, dict) or type(out.get("found")) is not bool or out.get("error"):
        raise LookupFailure("Invalid API12 result.")
    site = _text(out.get("source")).lower()
    if site not in {"truepeoplesearch", "usphonebook", "familytreenow", "searchpeoplefree"}:
        site = "other" if out["found"] else ""
    record = dict(status="not_found", name="", external_id=job_id, source=site, phones=[], emails=[])
    if not out["found"]:
        return record
    details = out.get("details") or {}
    if not isinstance(details, dict):
        raise LookupFailure("Invalid API12 details.")
    profile = details.get("profile") or {}
    summary = details.get("summary") or {}
    if not isinstance(profile, dict) or not isinstance(summary, dict):
        raise LookupFailure("Invalid API12 profile.")
    names = [_text(v) for v in _values(summary, "names") if _text(v)]
    record["name"] = _text(profile.get("fullName")) or _text(out.get("name")) or next(iter(names), "")
    phones, emails, inactive = {}, {}, set()
    for obj in (details, profile, summary):
        for field in ("phones", "phoneDetails", "currentPhone"):
            for item in _values(obj, field):
                data = item if isinstance(item, dict) else {}
                raw = _text(data.get("number") or data.get("value") or data.get("phone") or item)
                digits = re.sub(r"[+() .-]", "", raw)
                if not re.fullmatch(r"1?[0-9]{10}", digits):
                    continue
                key = digits[-10:]
                if data.get("isInactive") is True:
                    inactive.add(key)
                phone = phones.setdefault(key, {"value": raw})
                for attr, dest in (("type", "type"), ("carrier", "carrier"), ("lastReported", "last_reported")):
                    if _text(data.get(attr)):
                        phone.setdefault(dest, _text(data[attr]))
                if data.get("isPrimary") is True:
                    phone["primary"] = True
        for item in _values(obj, "emails"):
            if isinstance(item, dict):
                item = item.get("email") or item.get("address") or item.get("value")
            email = _text(item)
            if "*" not in email and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                emails.setdefault(email.casefold(), email)
    record["phones"] = sorted((p for k, p in phones.items() if k not in inactive),
                              key=lambda p: not p.get("primary"))
    record["emails"] = list(emails.values())
    if phones or emails:
        record["status"] = "found"
    return record


def finish(candidate, out, job_id):
    record = normalize(out, job_id)
    public = contacts.public_lookup_result(record)
    display = {"site": record["source"], "name": record["name"], "profile_found": out["found"]}
    if public["phones"] or public["emails"]:
        # Only publish allowed contact values, including in the stored verification record.
        record["emails"] = public["emails"]
        record["phones"] = [p for p in record["phones"] if p["value"] in public["phones"]]
        public = contacts.apply_to_candidate(candidate["id"], record, provider=SOURCE,
                                             expected_profile=candidate)
    else:
        public["status"] = "not_found"
    return {**public, "lookup_provider": SOURCE, "api12_display": display, "upstream_job_id": job_id}


def advance(job, candidate):
    """A nonterminal poll releases the worker until its next check."""
    if not configured():
        raise LookupFailure("API12 test route is disabled.")
    if fingerprint(candidate) != job.get("external_ref"):
        raise LookupFailure("The selected candidate changed. No contacts saved.")
    state = job.get("result") or {}
    if isinstance(state, str):
        state = json.loads(state)
    payload = query(candidate)
    jid = state.get("upstream_job_id")
    now = time.time()
    if not jid:
        if job["attempts"] != 1:
            raise LookupFailure("The prior API12 submission was unconfirmed. No repeat attempted.")
        receipt = _request("lookups", {"records": [payload]})
        jid = receipt.get("jobId")
        if receipt.get("total") != 1 or not isinstance(jid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", jid):
            raise LookupFailure("Invalid API12 submission receipt.")
        state = {"lookup_provider": SOURCE, "upstream_job_id": jid, "submitted_at": now,
                 "upstream_status": "queued"}
    else:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", jid) or now - state["submitted_at"] > MAX_WAIT:
            raise LookupFailure("API12 job expired. No new search was submitted.")
        try:
            data = _request("lookups/" + jid)
        except PollLater:
            state["upstream_status"] = "retrying"
        else:
            if data.get("jobId") != jid or data.get("total") != 1:
                raise LookupFailure("API12 returned a different job.")
            status = data.get("status")
            if status == "done":
                rows = data.get("results")
                if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                    raise LookupFailure("Missing API12 result.")
                row = rows[0]
                if row.get("status") != "done" or row.get("error"):
                    raise LookupFailure("API12 could not finish this record.")
                echoed = row.get("input")
                if not isinstance(echoed, dict) or any(
                    _text(echoed.get(k)).casefold() != payload.get(k, "").casefold()
                    for k in ("firstName", "middleName", "lastName", "location")
                ):
                    raise LookupFailure("API12 returned a different input. No contacts saved.")
                return finish(candidate, row.get("output"), jid)
            if status not in ("queued", "running"):
                raise LookupFailure("API12 job failed.")
            state["upstream_status"] = status
    delay = 10 if state["upstream_status"] == "retrying" or now - state["submitted_at"] > 120 else 5
    store.finish_contact_lookup_job(job["id"], "retry", state, retry_at=time.time() + delay)
    return None

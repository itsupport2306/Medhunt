"""Quick Sourcer candidate lookup: the API's own answer, stored and returned.

No external request is made; the client's single HTTP call is stubbed. These
tests pin the behaviour the recruiter asked for: whatever Quick Sourcer
delivers is what the panel shows, with no identity threshold, no likelihood
floor, and no provider-trust gate in front of it. Do-not-contact suppression
still applies.
"""
from __future__ import annotations

import time

import httpx
import pytest

from sourcing import (
    config, contact_access, contact_lookup_queue, quick_sourcer_client, store,
)
import api as api_module


FOUND_PAYLOAD = {
    "found": True,
    "candidate_id": 2315,
    "name": "Joseph Michael Antario",
    "email": None,
    "phone": "(610) 217-3807",
    "address": "396 Little Creek Dr, Nazareth, PA 18064",
    "source": "familytreenow",
    "profile": {
        "age": 67,
        "born": "Jun 1959",
        "currentAddress": {
            "address": "396 Little Creek Dr, Nazareth, PA 18064",
            "county": "Northampton County",
            "dateRange": "Aug 1997 - Jul 2026",
            "propertyDetails": "$616,000 | 4 Bed",
        },
        "relatives": [{"name": "Paula M Antario", "age": 68, "relationship": "Possible Spouse"}],
    },
    "summary": {
        "names": ["Joseph Michael Antario"],
        "emails": ["joseph@example.test", "jo****1@example.test"],
        "phones": [
            {"number": "(610) 217-3807", "type": "Wireless", "carrier": "Verizon Wireless",
             "lastReported": "Jul 2026", "isPrimary": True},
            {"number": "(610) 837-8036", "type": "Landline", "carrier": "Verizon Pennsylvania",
             "lastReported": "Sep 2015", "isPrimary": False},
        ],
        "addresses": ["396 Little Creek Dr, Nazareth, PA 18064", "8 N Delaware Dr, Easton, PA 18042"],
        "education": [],
        "experience": [{"employer": "Everstream Analytics", "title": "Consultant",
                        "industry": "Transportation And Storage", "from": None, "to": None}],
    },
}


@pytest.fixture
def quick_sourcer_enabled(monkeypatch):
    monkeypatch.setattr(config, "QUICK_SOURCER_ENABLED", True)
    monkeypatch.setattr(config, "QUICK_SOURCER_API_KEY", "test-key")
    monkeypatch.setattr(config, "CONTACT_LOOKUP_PROVIDER", "quick_sourcer")


def _stub_api(monkeypatch, payload):
    calls = []

    def fake_call(method, path, body=None):
        calls.append((method, path, body))
        return payload

    monkeypatch.setattr(quick_sourcer_client, "_call", fake_call)
    return calls


def _candidate(name="Joseph Antario", location="Nazareth, Pennsylvania"):
    store.reset()
    return store.add_candidate(name, location, source="indeed", source_id=name.lower())


def test_lookup_stores_and_returns_every_delivered_contact(quick_sourcer_enabled, monkeypatch):
    calls = _stub_api(monkeypatch, FOUND_PAYLOAD)
    candidate_id = _candidate()

    result = quick_sourcer_client.lookup_candidate(candidate_id)

    assert calls[0][0] == "POST" and calls[0][1] == "/find"
    assert calls[0][2] == {"name": "Joseph Antario", "location": "Nazareth, Pennsylvania"}
    assert result["status"] == "found"
    assert result["api_response"] == {"http_status": 200, "body": FOUND_PAYLOAD}
    # The usable email is kept; the site's own masked form is not a contact.
    assert result["emails"] == ["joseph@example.test"]
    # A landline is delivered by the API, so it is shown -- no mobile-only rule.
    assert result["phones"] == ["(610) 217-3807", "(610) 837-8036"]
    assert result["phone_contacts"] == [
        {"value": "(610) 217-3807", "kind": "mobile"},
        {"value": "(610) 837-8036", "kind": "other"},
    ]
    assert result["resume_required"] is True

    stored = store.get_candidate(candidate_id)
    assert stored["enrich_status"] == "success"
    assert stored["addresses"] == [
        "396 Little Creek Dr, Nazareth, PA 18064",
        "8 N Delaware Dr, Easton, PA 18042",
    ]
    assert stored["verification"]["source"] == "quick_sourcer"
    assert stored["verification"]["record"]["current_address"]["county"] == "Northampton County"


def test_stored_record_is_projected_to_the_panel_without_a_trust_gate(
    quick_sourcer_enabled, monkeypatch,
):
    _stub_api(monkeypatch, FOUND_PAYLOAD)
    candidate_id = _candidate()
    quick_sourcer_client.lookup_candidate(candidate_id)

    projected = contact_access.project_candidate(store.get_candidate(candidate_id))
    assert projected["emails"] == ["joseph@example.test"]
    assert projected["phones"] == ["(610) 217-3807", "(610) 837-8036"]
    assert projected["contact_source"] == "quick_sourcer"
    # The values are public-record data, so they are never labelled trusted.
    assert projected["contacts_trusted"] is False


def test_administrator_can_approve_quick_sourcer_for_private_sync(
    quick_sourcer_enabled, monkeypatch,
):
    monkeypatch.setattr(config, "QUICK_SOURCER_TRUSTED_FOR_SYNC", True)
    _stub_api(monkeypatch, FOUND_PAYLOAD)
    candidate_id = _candidate()
    quick_sourcer_client.lookup_candidate(candidate_id)

    projected = contact_access.project_candidate(store.get_candidate(candidate_id))

    assert projected["contacts_trusted"] is True
    assert projected["emails"] == ["joseph@example.test"]
    assert projected["phones"][0] == "(610) 217-3807"


def test_api_queues_a_preexisting_resume_after_quick_lookup(
    quick_sourcer_enabled, monkeypatch,
):
    candidate_id = _candidate()
    calls: list[int] = []
    monkeypatch.setattr(
        api_module.quick_sourcer_client,
        "lookup_candidate",
        lambda selected_id: {"status": "found", "candidate_id": selected_id},
    )
    monkeypatch.setattr(
        api_module.nexus_delivery,
        "queue_latest_resume_if_ready",
        lambda selected_id, _user_id="local": calls.append(selected_id),
    )

    result = api_module.enrich_one(candidate_id)

    assert result["status"] == "found"
    assert calls == [candidate_id]


def test_fresh_trusted_saved_contacts_skip_quick_sourcer(
    quick_sourcer_enabled, monkeypatch,
):
    candidate_id = _candidate()
    monkeypatch.setattr(contact_access, "project_candidate", lambda candidate: {
        **candidate,
        "emails": ["joseph@example.test"],
        "phones": ["(610) 217-3807"],
        "phone_contacts": [{"value": "(610) 217-3807", "kind": "mobile"}],
        "addresses": ["Nazareth, PA"],
        "contacts_trusted": True,
    })
    monkeypatch.setattr(
        quick_sourcer_client, "find",
        lambda *args, **kwargs: pytest.fail("saved contacts should skip Quick Sourcer"),
    )

    result = quick_sourcer_client.lookup_candidate(candidate_id)

    assert result == {
        "status": "found", "cached": True, "source": "saved_contact",
        "emails": ["joseph@example.test"], "phones": ["(610) 217-3807"],
        "phone_contacts": [{"value": "(610) 217-3807", "kind": "mobile"}],
        "addresses": ["Nazareth, PA"], "resume_required": True,
        "location_match": None,
    }


def test_refresh_bypasses_saved_contact_shortcut(quick_sourcer_enabled, monkeypatch):
    candidate_id = _candidate()
    monkeypatch.setattr(contact_access, "project_candidate", lambda candidate: {
        **candidate, "emails": ["joseph@example.test"], "phones": [],
        "phone_contacts": [], "addresses": [], "contacts_trusted": True,
    })
    calls = _stub_api(monkeypatch, {"found": False})

    result = quick_sourcer_client.lookup_candidate(candidate_id, refresh=True)

    assert result["status"] == "not_found"
    assert calls and calls[0][1] == "/find"


def test_retry_keeps_fifo_priority_over_new_queue_jobs(
    quick_sourcer_enabled, monkeypatch,
):
    monkeypatch.setattr(config, "CONTACT_LOOKUP_MAX_CONCURRENT", 1)
    first = _candidate("First Nurse", "Austin, Texas")
    second = store.add_candidate(
        "Second Nurse", "Dallas, Texas", source="indeed", source_id="second",
    )
    store.enqueue_contact_lookup_jobs("first-run", [first], "user-one")
    claimed = store.claim_contact_lookup_job()
    store.finish_contact_lookup_job(
        claimed["id"], "retry", {}, retry_at=quick_sourcer_client.time.time() - 1,
    )
    before = store.list_contact_lookup_jobs("first-run", [first], "user-one")
    store.enqueue_contact_lookup_jobs("second-run", [second], "user-two")
    after = store.list_contact_lookup_jobs("first-run", [first], "user-one")

    assert before["items"][0]["position"] == 0
    assert after["items"][0]["position"] == 0
    assert store.claim_contact_lookup_job()["candidate_id"] == first


def test_dispatcher_claims_queue_in_batches_and_workers_finish(
    quick_sourcer_enabled, monkeypatch,
):
    monkeypatch.setattr(config, "CONTACT_LOOKUP_MAX_CONCURRENT", 4)
    store.reset()
    candidate_ids = [
        store.add_candidate(
            f"Nurse {index}", "Austin, Texas", source="indeed",
            source_id=f"dispatcher-{index}",
        )
        for index in range(6)
    ]
    store.enqueue_contact_lookup_jobs(
        "dispatcher-run", candidate_ids, "dispatcher-user",
        per_user_limit=10,
    )
    monkeypatch.setattr(
        contact_lookup_queue.quick_sourcer_client,
        "lookup_candidate",
        lambda candidate_id, candidate=None: {
            "status": "not_found", "emails": [], "phones": [],
            "phone_contacts": [], "resume_required": False,
            "location_match": None,
        },
    )

    contact_lookup_queue.start()
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            status = store.list_contact_lookup_jobs(
                "dispatcher-run", candidate_ids, "dispatcher-user",
            )
            if status["complete"] == len(candidate_ids):
                break
            time.sleep(0.05)
        assert status["complete"] == len(candidate_ids)
        assert all(item["status"] == "not_found" for item in status["items"])
    finally:
        contact_lookup_queue.stop()


def test_experimental_queue_submits_once_then_polls_and_saves_result(
    quick_sourcer_enabled, monkeypatch,
):
    monkeypatch.setattr(config, "QUICK_SOURCER_USE_JOBS", True)
    candidate_id = _candidate()
    store.enqueue_contact_lookup_jobs("experimental-run", [candidate_id], "tester")
    calls = []

    def fake_call(method, path, body=None, **kwargs):
        calls.append((method, path))
        if method == "POST":
            return {"job_id": "upstream-123", "status": "queued"}
        return {"job_id": "upstream-123", "status": "completed", "result": FOUND_PAYLOAD,
                "created_at": "2026-12-08T14:22:06+00:00",
                "updated_at": "2026-12-08T14:24:21+00:00"}

    monkeypatch.setattr(quick_sourcer_client, "_call", fake_call)
    assert contact_lookup_queue.process_once()["status"] == "pending"
    pending = store.list_contact_lookup_jobs("experimental-run", [candidate_id], "tester")["items"][0]
    assert pending["result"]["upstream_job_id"] == "upstream-123"

    # Make the poll due without waiting five seconds in a unit test.
    with store._conn() as connection:
        connection.execute(
            "UPDATE contact_lookup_queue SET next_attempt_at=0 WHERE candidate_id=?",
            (candidate_id,),
        )
    assert contact_lookup_queue.process_once()["status"] == "succeeded"
    assert calls == [("POST", "/jobs"), ("GET", "/jobs/upstream-123")]
    completed = store.list_contact_lookup_jobs("experimental-run", [candidate_id], "tester")["items"][0]
    assert completed["result"]["hub_submitted_at"] > 0
    assert completed["result"]["hub_created_at"] == "2026-12-08T14:22:06+00:00"
    assert completed["result"]["hub_updated_at"] == "2026-12-08T14:24:21+00:00"
    saved = store.get_candidate(candidate_id)
    assert "joseph@example.test" in saved["emails"]
    assert store.list_contact_lookup_jobs("experimental-run", [candidate_id], "tester")["items"][0]["status"] == "succeeded"


def test_ten_experimental_jobs_all_submit_to_hub_in_one_claim_batch(
    quick_sourcer_enabled, monkeypatch,
):
    monkeypatch.setattr(config, "CONTACT_LOOKUP_MAX_CONCURRENT", 10)
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_BASE_URL", "https://staging.example.test/api")
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_API_KEY", "staging-key")
    store.reset()
    candidate_ids = [
        store.add_candidate(f"Person {index}", "Austin, Texas", source="indeed",
                            source_id=f"experimental-batch-{index}")
        for index in range(10)
    ]
    store.enqueue_contact_lookup_jobs(
        "experimental-batch", candidate_ids, "tester",
        per_user_limit=10, job_source="experimental_extension",
    )
    submitted = []
    def submit(name, location):
        submitted.append(name)
        return f"hub-{len(submitted)}"
    monkeypatch.setattr(quick_sourcer_client, "submit_lookup_job", submit)

    claimed = store.claim_contact_lookup_jobs(10)
    assert len(claimed) == 10
    assert all(contact_lookup_queue._process_job(job)["status"] == "pending"
               for job in claimed)
    assert len(submitted) == 10
    pending = store.list_contact_lookup_jobs(
        "experimental-batch", candidate_ids, "tester",
    )["items"]
    assert len({item["result"]["upstream_job_id"] for item in pending}) == 10


def test_experimental_queue_states_are_invisible_to_older_medhunt_worker(monkeypatch):
    monkeypatch.setattr(config, "CONTACT_LOOKUP_MAX_CONCURRENT", 2)
    store.reset()
    experimental_id = store.add_candidate("Experimental Person", "Austin, Texas")
    ordinary_id = store.add_candidate("Ordinary Person", "Austin, Texas")
    store.enqueue_contact_lookup_jobs(
        "isolated-run", [experimental_id], "tester", job_source="experimental_extension",
    )
    store.enqueue_contact_lookup_jobs("ordinary-run", [ordinary_id], "tester")

    # Medhunt1's deployed claim predicate only recognizes queued/retry.
    with store._conn() as connection:
        old_worker_rows = connection.execute(
            """SELECT candidate_id FROM contact_lookup_queue
               WHERE status IN ('queued','retry') AND job_source<>'halo_backfill'"""
        ).fetchall()
    assert [row["candidate_id"] for row in old_worker_rows] == [ordinary_id]

    claimed = store.claim_contact_lookup_jobs(2)
    assert {job["candidate_id"] for job in claimed} == {experimental_id, ordinary_id}
    experimental = next(job for job in claimed if job["candidate_id"] == experimental_id)
    ordinary = next(job for job in claimed if job["candidate_id"] == ordinary_id)
    store.finish_contact_lookup_job(ordinary["id"], "not_found", {"status": "not_found"})
    assert store.list_contact_lookup_jobs("ordinary-run", [ordinary_id], "tester")["items"][0]["status"] == "not_found"
    assert store.contact_lookup_queue_counts()["processing"] == 1
    with store._conn() as connection:
        status = connection.execute(
            "SELECT status FROM contact_lookup_queue WHERE id=?", (experimental["id"],),
        ).fetchone()["status"]
    assert status == "experimental_processing"

    store.finish_contact_lookup_job(
        experimental["id"], "retry", {"upstream_job_id": "hub-test"}, retry_at=0,
    )
    assert store.list_contact_lookup_jobs("isolated-run", [experimental_id], "tester")["items"][0]["status"] == "retry"
    with store._conn() as connection:
        status = connection.execute(
            "SELECT status FROM contact_lookup_queue WHERE id=?", (experimental["id"],),
        ).fetchone()["status"]
    assert status == "experimental_retry"
    assert store.contact_lookup_queue_counts()["queued"] == 1
    reclaimed = store.claim_contact_lookup_jobs(2)
    assert any(job["candidate_id"] == experimental_id for job in reclaimed)
    store.defer_contact_lookup_job(experimental["id"])
    with store._conn() as connection:
        status = connection.execute(
            "SELECT status FROM contact_lookup_queue WHERE id=?", (experimental["id"],),
        ).fetchone()["status"]
    assert status == "experimental_queued"
    reclaimed = store.claim_contact_lookup_jobs(2)
    assert any(job["candidate_id"] == experimental_id for job in reclaimed)
    with store._conn() as connection:
        connection.execute(
            "UPDATE contact_lookup_queue SET lease_until=0 WHERE id=?", (experimental["id"],),
        )
    reclaimed = store.claim_contact_lookup_jobs(2)
    assert any(job["candidate_id"] == experimental_id for job in reclaimed)
    store.finish_contact_lookup_job(experimental["id"], "succeeded", {"status": "found"})
    assert store.list_contact_lookup_jobs("isolated-run", [experimental_id], "tester")["items"][0]["status"] == "succeeded"
    assert store.contact_lookup_queue_counts()["processing"] == 0


def test_experimental_poll_error_does_not_submit_duplicate(
    quick_sourcer_enabled, monkeypatch,
):
    monkeypatch.setattr(config, "QUICK_SOURCER_USE_JOBS", True)
    candidate_id = _candidate()
    store.enqueue_contact_lookup_jobs("poll-error-run", [candidate_id], "tester")
    calls = []

    def fake_call(method, path, body=None, **kwargs):
        calls.append(method)
        if method == "POST":
            return {"job_id": "upstream-123", "status": "queued"}
        raise httpx.TimeoutException("temporary poll failure")

    monkeypatch.setattr(quick_sourcer_client, "_call", fake_call)
    assert contact_lookup_queue.process_once()["status"] == "pending"
    with store._conn() as connection:
        connection.execute("UPDATE contact_lookup_queue SET next_attempt_at=0 WHERE candidate_id=?", (candidate_id,))
    assert contact_lookup_queue.process_once()["status"] == "pending"
    pending = store.list_contact_lookup_jobs("poll-error-run", [candidate_id], "tester")["items"][0]
    assert pending["result"]["upstream_job_id"] == "upstream-123"
    assert calls == ["POST", "GET"]


def test_experimental_jobs_are_limited_to_named_test_users(
    quick_sourcer_enabled, monkeypatch,
):
    store.reset()
    store.upsert_user("tester-sub", email="tester@example.test")
    store.upsert_user("regular-sub", email="regular@example.test")
    monkeypatch.setattr(config, "QUICK_SOURCER_USE_JOBS", False)
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_USERS", {"tester@example.test"})
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_BASE_URL", "https://staging-api.radixsol.net/api/quick-sourcer/external")
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_API_KEY", "staging-key")

    assert contact_lookup_queue._use_experimental_jobs({"requested_by": "tester-sub"})
    assert not contact_lookup_queue._use_experimental_jobs({"requested_by": "regular-sub"})
    assert contact_lookup_queue._use_experimental_jobs({
        "requested_by": "regular-sub", "result": '{"upstream_job_id":"already-submitted"}',
    })


def test_experimental_extension_starts_hub_job_on_cache_miss(
    quick_sourcer_enabled, monkeypatch,
):
    monkeypatch.setattr(config, "QUICK_SOURCER_USE_JOBS", False)
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_USERS", set())
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_BASE_URL", "https://staging.example.test/api")
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_API_KEY", "staging-key")
    candidate_id = _candidate()
    store.enqueue_contact_lookup_jobs(
        "forced-experiment-run", [candidate_id], "tester",
        job_source="experimental_extension",
    )
    cache_calls = []
    monkeypatch.setattr(
        quick_sourcer_client, "cached_candidate_lookup",
        lambda *args, **kwargs: cache_calls.append(kwargs) or None,
    )
    calls = []
    monkeypatch.setattr(
        quick_sourcer_client, "submit_lookup_job",
        lambda name, location: calls.append((name, location)) or "hub-test-job",
    )

    assert contact_lookup_queue.process_once()["status"] == "pending"
    job = store.list_contact_lookup_jobs(
        "forced-experiment-run", [candidate_id], "tester",
    )["items"][0]
    assert job["job_source"] == "experimental_extension"
    assert job["result"]["upstream_job_id"] == "hub-test-job"
    assert len(calls) == 1
    assert cache_calls == [{"experimental_only": True}]


@pytest.mark.parametrize("payload,expected", [
    (FOUND_PAYLOAD, "succeeded"),
    ({"found": False}, "not_found"),
])
def test_experimental_repeat_and_candidate_details_use_saved_result(
    quick_sourcer_enabled, monkeypatch, payload, expected,
):
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_BASE_URL", "https://staging.example.test/api")
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_API_KEY", "staging-key")
    candidate_id = _candidate()
    candidate = store.get_candidate(candidate_id)
    saved = quick_sourcer_client.complete_lookup_job(candidate_id, candidate, payload)
    assert saved["status"] == ("found" if expected == "succeeded" else "not_found")
    monkeypatch.setattr(
        quick_sourcer_client, "_call",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("lookup API called")),
    )
    store.enqueue_contact_lookup_jobs(
        "repeat-experiment-run", [candidate_id], "tester",
        job_source="experimental_extension",
    )

    assert contact_lookup_queue.process_once()["status"] == expected
    row = store.list_contact_lookup_jobs(
        "repeat-experiment-run", [candidate_id], "tester",
    )["items"][0]
    assert row["status"] == expected
    assert not row["result"].get("upstream_job_id")
    details = quick_sourcer_client.find(candidate["name"], candidate["location"])
    assert details["status"] == saved["status"]
    assert details["cached"] is True


def test_failed_experimental_result_is_not_cached(quick_sourcer_enabled, monkeypatch):
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_BASE_URL", "https://staging.example.test/api")
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_API_KEY", "staging-key")
    candidate_id = _candidate()
    candidate = store.get_candidate(candidate_id)
    result = quick_sourcer_client.complete_lookup_job(
        candidate_id, candidate, {"error": "Scraper timed out"},
    )
    assert result["status"] == "failed"
    assert quick_sourcer_client.cached_candidate_lookup(
        candidate_id, store.get_candidate(candidate_id), experimental_only=True,
    ) is None
    calls = []
    monkeypatch.setattr(
        quick_sourcer_client, "submit_lookup_job",
        lambda name, location: calls.append((name, location)) or "hub-retry-job",
    )
    store.enqueue_contact_lookup_jobs(
        "failed-repeat-run", [candidate_id], "tester",
        job_source="experimental_extension",
    )
    assert contact_lookup_queue.process_once()["status"] == "pending"
    assert len(calls) == 1


def test_regular_lookup_cache_does_not_bypass_experimental_hub(quick_sourcer_enabled, monkeypatch):
    candidate_id = _candidate()
    candidate = store.get_candidate(candidate_id)
    quick_sourcer_client._remember(
        quick_sourcer_client._request_key(candidate["name"], candidate["location"]),
        candidate_id, quick_sourcer_client.normalize(FOUND_PAYLOAD),
    )
    assert quick_sourcer_client.cached_candidate_lookup(
        candidate_id, candidate, experimental_only=True,
    ) is None


def test_failed_hub_payload_keeps_its_error_for_the_extension(monkeypatch):
    candidate_id = _candidate("Error Example", "Columbus, Ohio")
    result = quick_sourcer_client.complete_lookup_job(
        candidate_id,
        store.get_candidate(candidate_id),
        {"error": "Laptop browser timed out before returning a result."},
    )
    assert result["status"] == "failed"
    assert result["error"] == "Laptop browser timed out before returning a result."


def test_experimental_queue_route_marks_jobs_and_exposes_safe_debug(
    quick_sourcer_enabled, monkeypatch,
):
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_USERS", set())
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_BASE_URL", "https://staging.example.test/api")
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_API_KEY", "staging-key")
    monkeypatch.setattr(api_module, "_request_user", lambda request: {"sub": "tester"})
    monkeypatch.setattr(api_module.ats_routing, "destination_for", lambda actor: "nexus")
    monkeypatch.setattr(
        api_module.healthboard_auth, "medhunt_contact_lookup_limit", lambda user_id: 10,
    )
    captured = []
    monkeypatch.setattr(
        store, "enqueue_contact_lookup_jobs",
        lambda *args, **kwargs: captured.append(kwargs) or [],
    )
    body = api_module.ContactLookupBatchIn(
        candidate_ids=[123], run_id="debug-run", confirmed=True,
    )

    response = api_module.enqueue_experimental_contact_lookups(body, None)
    assert response["status"] == "queued"
    assert captured[0]["job_source"] == "experimental_extension"

    visible = api_module._public_contact_lookup_job({
        "id": 5, "job_key": "debug-job", "job_source": "experimental_extension",
        "run_id": "debug-run", "created": 100.0, "updated": 250.0,
        "candidate_id": 123, "status": "failed", "attempts": 2,
        "last_error": "poll_TimeoutException",
        "result": {"status": "failed", "error": "Hub find returned HTTP 502 after 3 attempts.",
                   "upstream_job_id": "hub-123", "upstream_status": "failed",
                   "hub_attempts": 3, "hub_submitted_at": 120.0,
                   "api_response": {"secret": "not public"}},
    })
    assert visible["result"]["error"] == "Hub find returned HTTP 502 after 3 attempts."
    assert visible["result"]["debug"]["hub_job_id"] == "hub-123"
    assert visible["result"]["debug"]["hub_attempts"] == 3
    assert visible["result"]["debug"]["run_id"] == "debug-run"
    assert visible["result"]["debug"]["medhunt_created_at"] == 100.0
    assert visible["result"]["debug"]["hub_submitted_at"] == 120.0
    assert "api_response" not in visible["result"]


def test_experimental_requests_use_staging_url_and_key(
    quick_sourcer_enabled, monkeypatch,
):
    monkeypatch.setattr(config, "QUICK_SOURCER_BASE_URL", "https://production.example.test/api")
    monkeypatch.setattr(config, "QUICK_SOURCER_API_KEY", "production-key")
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_BASE_URL", "https://staging.example.test/api")
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_API_KEY", "staging-key")
    captured = []

    def fake_request(method, url, **kwargs):
        captured.append((method, url, kwargs["headers"]["X-API-Key"]))
        return httpx.Response(202, json={"job_id": "test-job"}, request=httpx.Request(method, url))

    monkeypatch.setattr(quick_sourcer_client.httpx, "request", fake_request)
    assert quick_sourcer_client.submit_lookup_job("Test Person", "Reston, VA") == "test-job"
    assert captured == [("POST", "https://staging.example.test/api/jobs", "staging-key")]


def test_do_not_contact_entries_are_still_suppressed(quick_sourcer_enabled, monkeypatch):
    _stub_api(monkeypatch, FOUND_PAYLOAD)
    candidate_id = _candidate()
    store.add_dnc("joseph@example.test", "opted out")
    store.add_dnc("(610) 217-3807", "opted out")

    result = quick_sourcer_client.lookup_candidate(candidate_id)

    assert result["emails"] == []
    assert result["phones"] == ["(610) 837-8036"]
    assert result["status"] == "found"
    # A phone remains usable even though the provider's email is masked and
    # the only unmasked email was suppressed.
    assert result["resume_required"] is True


def test_email_only_result_still_requests_resume(quick_sourcer_enabled, monkeypatch):
    _stub_api(monkeypatch, FOUND_PAYLOAD)
    candidate_id = _candidate()
    store.add_dnc("(610) 217-3807", "opted out")
    store.add_dnc("(610) 837-8036", "opted out")

    result = quick_sourcer_client.lookup_candidate(candidate_id)

    assert result["emails"] == ["joseph@example.test"]
    assert result["phones"] == []
    assert result["status"] == "found"
    assert result["resume_required"] is True


def test_a_miss_is_reported_as_a_miss(quick_sourcer_enabled, monkeypatch):
    _stub_api(monkeypatch, {"found": False})
    candidate_id = _candidate()

    result = quick_sourcer_client.lookup_candidate(candidate_id)

    assert result == {
        "status": "not_found", "emails": [], "phones": [], "phone_contacts": [],
        "resume_required": False, "location_match": None,
        "api_response": {"http_status": 200, "body": {"found": False}},
    }
    assert store.get_candidate(candidate_id)["enrich_status"] == "no_match"


def test_saved_lookup_response_is_raw_and_owner_scoped(quick_sourcer_enabled, monkeypatch):
    payload = {"found": False, "provider_message": "No result on this search"}
    _stub_api(monkeypatch, payload)
    candidate_id = _candidate("Raw Response Nurse", "Columbus, Ohio")
    result = quick_sourcer_client.lookup_candidate(candidate_id)
    assert result["status"] == "not_found"
    assert result["api_response"] == {"http_status": 200, "body": payload}

    store.enqueue_contact_lookup_jobs("raw-run", [candidate_id], "recruiter-one")
    job = store.claim_contact_lookup_job()
    store.finish_contact_lookup_job(job["id"], "not_found", result)
    saved = store.list_contact_lookup_jobs("raw-run", [candidate_id], "recruiter-one")["items"][0]
    assert "api_response" not in api_module._public_contact_lookup_job(saved)["result"]

    monkeypatch.setattr(api_module, "_request_user", lambda _request: {"sub": "recruiter-one"})
    details = api_module.contact_lookup_api_response(candidate_id, "raw-run", None)
    assert details["api_response"] == {"http_status": 200, "body": payload}

    monkeypatch.setattr(api_module, "_request_user", lambda _request: {"sub": "other-recruiter"})
    with pytest.raises(api_module.HTTPException) as error:
        api_module.contact_lookup_api_response(candidate_id, "raw-run", None)
    assert error.value.status_code == 404


def test_a_transport_failure_is_reported_as_failed(quick_sourcer_enabled, monkeypatch):
    def explode(method, path, body=None):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(quick_sourcer_client, "_call", explode)
    candidate_id = _candidate()

    result = quick_sourcer_client.lookup_candidate(candidate_id)

    assert result["status"] == "failed"
    assert store.get_candidate(candidate_id)["enrich_status"] == "error"


def test_failed_http_response_body_survives_terminal_queue_result(
    quick_sourcer_enabled, monkeypatch,
):
    request = httpx.Request("POST", "https://quick-sourcer.test/find")
    response = httpx.Response(503, request=request, json={"error": "source busy"})

    def fail_call(*_args):
        raise httpx.HTTPStatusError("source busy", request=request, response=response)

    monkeypatch.setattr(quick_sourcer_client, "_call", fail_call)
    candidate_id = _candidate("Busy Source Nurse", "Columbus, Ohio")
    result = quick_sourcer_client.lookup_candidate(candidate_id)
    assert result["status"] == "failed"
    assert result["api_response"] == {
        "http_status": 503, "body": {"error": "source busy"},
    }

    store.enqueue_contact_lookup_jobs("failed-raw-run", [candidate_id], "recruiter-one")
    job = store.claim_contact_lookup_job()
    contact_lookup_queue._retry(job, "temporary_lookup_failure", result)
    saved = store.list_contact_lookup_jobs(
        "failed-raw-run", [candidate_id], "recruiter-one",
    )["items"][0]
    assert saved["result"]["api_response"] == result["api_response"]


def test_gateway_failure_retries_once_inside_one_timeout_budget(
    quick_sourcer_enabled, monkeypatch,
):
    request = httpx.Request("POST", "https://quick-sourcer.test/find")
    responses = [
        httpx.Response(504, request=request),
        httpx.Response(200, request=request, json={"found": False}),
    ]
    timeouts = []

    def fake_request(*args, **kwargs):
        timeouts.append(float(kwargs["timeout"]))
        return responses.pop(0)

    monkeypatch.setattr(config, "QUICK_SOURCER_BASE_URL", "https://quick-sourcer.test")
    monkeypatch.setattr(config, "QUICK_SOURCER_TIMEOUT", 10.0)
    monkeypatch.setattr(quick_sourcer_client.httpx, "request", fake_request)
    monkeypatch.setattr(quick_sourcer_client.time, "sleep", lambda _seconds: None)

    assert quick_sourcer_client._call("POST", "/find", {"name": "A Nurse"}) == {
        "found": False,
    }
    assert len(timeouts) == 2
    assert 0 < timeouts[1] <= timeouts[0] <= 10.0


def test_batch_isolates_lookup_and_nexus_queue_failures(
    quick_sourcer_enabled, monkeypatch,
):
    first = _candidate("First Nurse", "Austin, Texas")
    second = store.add_candidate(
        "Second Nurse", "Dallas, Texas", source="linkedin", source_id="second-nurse",
    )

    def lookup(candidate_id):
        if candidate_id == first:
            raise ValueError("bad upstream row")
        return {
            "status": "found", "emails": ["second@example.test"], "phones": [],
            "phone_contacts": [], "resume_required": False, "location_match": None,
        }

    monkeypatch.setattr(api_module.quick_sourcer_client, "lookup_candidate", lookup)
    monkeypatch.setattr(
        api_module.nexus_delivery,
        "queue_latest_resume_if_ready",
        lambda _candidate_id, _user_id="local": (_ for _ in ()).throw(RuntimeError("queue offline")),
    )
    monkeypatch.setattr(
        api_module.ats_routing,
        "check_after_enrichment",
        lambda _candidate_id, destination, _user_id="local": {
            "state": "clear", "blocked": False, "target": destination,
        },
    )

    result = api_module._quick_sourcer_lookup_batch(api_module.ContactLookupBatchIn(
        candidate_ids=[first, second], run_id="linkedin-retry-run", confirmed=True,
    ), {"sub": "local", "delivery_targets": {"nexus": True}})

    assert result["results"][str(first)]["status"] == "failed"
    assert result["results"][str(second)]["status"] == "found"
    assert result["processed"] == 2
    assert result["matched"] == 1


def test_provider_found_response_is_not_rejected_by_identity_checks(quick_sourcer_enabled, monkeypatch):
    _stub_api(monkeypatch, {
        "found": True,
        "candidate_id": 2321,
        "name": "Accessibility",
        "source": "searchpeoplefree",
        "profile": {},
        "summary": {"emails": [], "phones": [], "addresses": ["404 - Not Found"]},
    })
    candidate_id = _candidate()

    result = quick_sourcer_client.lookup_candidate(candidate_id)

    assert result["status"] == "found"
    assert store.get_candidate(candidate_id)["addresses"] == []

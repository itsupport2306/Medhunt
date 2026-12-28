"""Pilot regression tests. No paid requests or real uploads."""
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

import api
from sourcing import (apify_lookup as adapter, config, contact_access, contact_lookup_queue as queue,
                      healthboard_auth, nexus_delivery, quick_sourcer_client, resume_identity, store)

ROW = {
    "source": "truepeoplesearch", "fullName": "Alice J Example",
    "phones": ["2025550111", "2025550123", "2025550124"],
    "primaryPhone": "202-555-0111",
    "phoneDetails": [{"phone": "+1 (202) 555-0111", "type": "Wireless"},
                     {"phone": "2025550123", "isInactive": True}],
    "emails": ["alice@example.test", "ALICE@example.test", "a***@example.test"],
    "currentAddress": {"addressLocality": "Other City", "addressRegion": "TX"},
}
REAL_NEXUS_QUEUE = nexus_delivery.queue_latest_resume_if_ready


@pytest.fixture
def pilot(monkeypatch):
    monkeypatch.setenv("APIFY_TEST_TOKEN", "local-test-only")
    monkeypatch.setattr(healthboard_auth, "enabled", lambda: True)
    monkeypatch.setattr(healthboard_auth, "medhunt_contact_lookup_limit", lambda *a: 10)
    monkeypatch.setattr(healthboard_auth, "report_enrichment_service", lambda **k: True)
    monkeypatch.setattr(healthboard_auth, "report_enrichment", lambda *a, **k: True)
    monkeypatch.setattr(queue, "notify_submission", lambda: None)
    monkeypatch.setattr(config, "QUICK_SOURCER_TRUSTED_FOR_SYNC", True)
    monkeypatch.setattr(quick_sourcer_client, "_call", lambda *a, **k: pytest.fail("Hub used"))
    store.reset()
    cid = store.add_candidate("Alice Example", "Boston, MA", source="indeed", source_id="pilot")
    calls = []
    deliveries = []
    monkeypatch.setattr(nexus_delivery, "queue_latest_resume_if_ready", lambda *a: deliveries.append(a))

    def service(method, url, **kwargs):
        assert url.startswith(adapter.ROOT)
        assert "local-test-only" not in url
        assert kwargs["headers"]["Authorization"] == "Bearer local-test-only"
        assert kwargs["follow_redirects"] is False
        calls.append(method)
        if method == "POST":
            assert url.startswith(adapter.ROOT + "actors/" + adapter.ACTOR + "/runs?maxTotalChargeUsd=0.05&")
            data = kwargs["json"]
            assert data["names"] == ["Alice Example, Boston, MA"]
            assert data["maxItems"] == 1 and data["includeEmails"] and not data["demoMode"]
            return httpx.Response(201, json={"data": {"actId": adapter.ACTOR, "id": "run987654321"}})
        if "actor-runs/" in url:
            return httpx.Response(200, json={"data": {"actId": adapter.ACTOR, "id": "run987654321",
                                                     "status": "SUCCEEDED", "defaultDatasetId": "dataset98765"}})
        assert "datasets/dataset98765/items" in url
        return httpx.Response(200, json=[ROW])

    monkeypatch.setattr(httpx, "request", service)
    user = dict(sub="tester", email="LUCKY@RADIXSOL.COM")
    state = SimpleNamespace(user=user, healthboard_extension_token="signed-by-middleware")
    req = SimpleNamespace(state=state)
    return cid, req, calls, deliveries


@pytest.mark.parametrize("problem", ["other", "disabled", "missing", "anonymous"])
def test_restricted(pilot, problem, monkeypatch):
    cid, req, calls, _ = pilot
    if problem == "other":
        req.state.user["email"] = "other@example.test"
    elif problem == "disabled":
        monkeypatch.delenv("APIFY_TEST_TOKEN")
    elif problem == "anonymous":
        monkeypatch.setattr(healthboard_auth, "enabled", lambda: False)
    else:
        req.state.healthboard_extension_token = ""
    for call in (api.pilot_ready, lambda r: api.pilot_candidate(cid, r),
                 lambda r: api.pilot_queue(None, r), lambda r: api.pilot_records(None, r)):
        with pytest.raises(HTTPException) as exc:
            call(req)
        assert exc.value.status_code == (503 if problem == "disabled" else 403)
    assert not calls


@pytest.mark.parametrize("destination", ["nexus", "ceipal"])
@pytest.mark.parametrize("email", [
    "lucky@radixsol.com", "kirti.s@radixsol.com",
    "radhekrishn1701@gmail.com", "shiwani.j@radixsol.com",
    "ricky@radixsol.com", "ashwin.b@radixsol.com",
])
def test_queue_to_ats(pilot, destination, email, monkeypatch):
    cid, req, calls, deliveries = pilot
    req.state.user["email"] = email
    req.state.user["delivery_targets"] = {destination: True}
    assert api.pilot_ready(req)["enabled"]
    store.add_dnc("2025550124")
    batch = api.ContactLookupBatchIn(run_id="paid-pilot-0001", candidate_ids=[cid], confirmed=True)
    api.pilot_queue(batch, req)
    api.pilot_queue(batch, req)
    first = store.claim_contact_lookup_job()
    assert first["job_source"] == "apify_extension"
    assert queue._process_job(first)["status"] == "pending"
    now = store.time.time()
    monkeypatch.setattr(store.time, "time", lambda: now + 4)
    second = store.claim_contact_lookup_job()
    assert queue._process_job(second)["status"] == "succeeded"
    assert calls == ["POST", "GET", "GET"]
    assert not store.claim_contact_lookup_job()
    output = api.contact_lookup_queue_status(batch, req)["items"][0]["result"]
    assert output["phones"] == ["202-555-0111"]
    assert output["phone_contacts"][0]["kind"] == "mobile"
    assert output["emails"] == ["alice@example.test"]
    assert output["resume_required"] and output["ats_destination"] == destination
    assert deliveries == ([(cid, "tester")] if destination == "nexus" else [])
    saved = store.get_candidate(cid)
    assert resume_identity.api_name(saved) == ROW["fullName"]
    assert contact_access.project_candidate(saved)["contacts_trusted"]
    assert contact_access.project_candidate(saved)["contact_source"] == adapter.SOURCE
    parsed = {"status": "extracted", "fields": {"full_name": "Alice K Example"}, "confidence": {"full_name": 1}}
    # The API's middle initial does not determine who owns an Indeed PDF.
    assert not resume_identity.reason(saved, parsed)
    parsed["fields"]["full_name"] = "Alice J Example"
    assert not resume_identity.reason(saved, parsed)
    assert not quick_sourcer_client.cached_candidate_lookup(cid, saved)


def test_single_and_records(pilot):
    cid, req, calls, deliveries = pilot
    assert api.pilot_candidate(cid, req)["source"] == adapter.SOURCE
    assert deliveries == [(cid, "tester")]
    store.add_dnc("alice@example.test")
    body = api.QuickSourcerFindIn(name="Alice Example", candidate_id=cid)
    assert api.pilot_records(body, req)["emails"] == []
    assert calls.count("POST") == 2


def test_no_match_does_not_erase_existing(pilot):
    cid, req, calls, _ = pilot
    api.pilot_candidate(cid, req)
    before = store.get_candidate(cid)["phones"]
    for rows in [[], [dict(ROW, fullName="Other Example", phones=[], primaryPhone=None, phoneDetails=[], emails=[])]]:
        out = adapter.apply(store.get_candidate(cid), adapter.parse(rows, "Alice Example"))
        assert out["status"] == "not_found"
        assert store.get_candidate(cid)["phones"] == before


def test_wrong_actor_or_dataset(pilot):
    with pytest.raises(adapter.LookupFailure):
        adapter._run({"data": {"actId": "otherActor", "id": "123456789"}})
    with pytest.raises(adapter.LookupFailure):
        adapter.parse([dict(ROW, source="other")], "Alice Example")


@pytest.mark.parametrize("change", [
    {"freePlanNote": "free"}, {"phones": "nonstandard"},
    {"phones": ["short"], "phoneDetails": [], "primaryPhone": None, "emails": ["masked***@example.test"]},
])
def test_display_is_independent_of_contact_storage(pilot, change):
    cid, req, _, deliveries = pilot
    item = dict(ROW, **change)
    result = adapter.parse([item], "Alice Example")
    out = adapter.apply(store.get_candidate(cid), result)
    assert out["apify_display"] == item
    assert not out["resume_required"] and not out["phones"] and not out["emails"]
    assert not store.get_candidate(cid)["phones"] and not deliveries
    assert "apify_display" not in adapter.parse([], "Alice Example")


def test_review_record_includes_inactive_and_masked_but_observes_suppression(pilot):
    cid, req, _, _ = pilot
    store.add_dnc("202-555-0111")
    store.add_dnc("alice@example.test")
    out = api.pilot_candidate(cid, req)
    row = out["apify_display"]
    assert row["primaryPhone"] == row["phones"][0] == row["phoneDetails"][0]["phone"] == "[Do not contact]"
    assert row["emails"] == ["[Do not contact]", "[Do not contact]", "a***@example.test"]
    assert row["phoneDetails"][1]["isInactive"] is True
    assert "2025550123" in row["phones"] and "2025550123" not in out["phones"]
    assert "apify_display" not in store.get_candidate(cid)["verification"]


def test_mismatched_batch_visible_only_to_requesting_user(pilot, monkeypatch):
    cid, req, _, deliveries = pilot
    monkeypatch.setitem(ROW, "fullName", "Alice Different")
    batch = api.ContactLookupBatchIn(run_id="pilot-review-001", candidate_ids=[cid], confirmed=True)
    api.pilot_queue(batch, req)
    queue._process_job(store.claim_contact_lookup_job())
    now = store.time.time()
    monkeypatch.setattr(store.time, "time", lambda: now + 4)
    queue._process_job(store.claim_contact_lookup_job())
    outcome = api.contact_lookup_queue_status(batch, req)["items"][0]["result"]
    assert outcome["apify_display"] == ROW and outcome["apify_run_id"] == "run987654321"
    assert outcome["status"] == "found" and outcome["resume_required"]
    assert outcome["phones"] and outcome["emails"] and deliveries
    assert store.get_candidate(cid)["name"] == "Alice Example"
    assert resume_identity.api_name(store.get_candidate(cid)) == "Alice Different"
    req.state.user["sub"] = "another-user"
    assert not api.contact_lookup_queue_status(batch, req)["items"]


def test_no_second_post_after_interrupted_run(pilot):
    cid, req, calls, _ = pilot
    with pytest.raises(adapter.LookupFailure):
        adapter.advance({"attempts": 2, "result": "{}"}, store.get_candidate(cid))
    assert calls == []


def test_no_secrets_in_error(pilot, monkeypatch):
    cid, req, _, _ = pilot
    monkeypatch.setattr(httpx, "request", lambda *a, **kw: httpx.Response(403, text="local-test-only"))
    with pytest.raises(HTTPException) as exc:
        api.pilot_candidate(cid, req)
    assert "403" in exc.value.detail and "local-test-only" not in exc.value.detail


@pytest.mark.parametrize("target", ["nexus", "ceipal"])
def test_saved_resume_enters_only_assigned_outbox(pilot, target):
    from io import BytesIO
    from reportlab.pdfgen import canvas
    from sourcing import ceipal_delivery
    cid, req, _, _ = pilot
    req.state.user["delivery_targets"] = {target: True}
    api.pilot_candidate(cid, req)
    stream = BytesIO()
    doc = canvas.Canvas(stream)
    doc.drawString(72, 720, "Alice J Example")
    doc.save()
    parsed = {"status": "extracted", "fields": {"full_name": "Alice J Example"}, "confidence": {"full_name": 1}}
    resume = store.attach_resume(cid, "test.pdf", stream.getvalue(), extraction=parsed)
    if target == "nexus":
        store.set_candidate_ats_route(cid, "tester", target, {"nexus_classification": {
            "offering": "Nursing", "profession": "RN", "specialty": "ICU",
        }})
    nexus = REAL_NEXUS_QUEUE(cid, "tester", enabled=True)
    ceipal = ceipal_delivery.queue_resume(cid, resume["id"], "tester")
    assert bool(nexus) == (target == "nexus")
    assert ceipal == ("queued" if target == "ceipal" else "disabled")
    assert bool(store.get_ceipal_delivery(cid, "tester")) == (target == "ceipal")

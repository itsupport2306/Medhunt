"""Public lookup summaries hide candidate data; saved responses remain private."""
import json
import asyncio
from types import SimpleNamespace

import httpx
import pytest

import api
from sourcing import config, quick_sourcer_client, store


def _request(role):
    return SimpleNamespace(state=SimpleNamespace(user={"sub": "test-user", "role": role}))


def test_experimental_lookup_diagnostics_hide_raw_list_and_protect_detail(monkeypatch):
    monkeypatch.setattr(api.healthboard_auth, "enabled", lambda: True)
    store.reset()
    candidate_id = store.add_candidate("Example Person", "Austin, TX", source="indeed")
    store.enqueue_contact_lookup_jobs(
        "diagnostics-run", [candidate_id], "test-user", job_source="experimental_extension",
    )
    job = store.claim_contact_lookup_job()
    assert job is not None
    store.finish_contact_lookup_job(job["id"], "succeeded", {
        "status": "found", "upstream_job_id": "hub-example", "hub_attempts": 1,
        "api_response": {"http_status": 200, "body": {
            "source": "usphonebook", "email": "private@example.test",
        }},
    })

    with pytest.raises(api.HTTPException) as denied_detail:
        api.diagnostics_lookup_detail(job["id"], _request("recruiter"))
    assert denied_detail.value.status_code == 403

    listing = json.loads(api.diagnostics_lookups(_request("recruiter")).body)
    assert len(listing["items"]) == 1
    item = listing["items"][0]
    assert item["source"] == "usphonebook"
    assert item["status"] == "succeeded"
    assert "private@example.test" not in json.dumps(listing)
    assert "requested_by" not in item
    assert "candidate_id" not in item
    assert "result" not in item

    detail = json.loads(api.diagnostics_lookup_detail(job["id"], _request("admin")).body)
    assert detail["result"]["api_response"]["body"]["email"] == "private@example.test"
    older = json.loads(api.diagnostics_lookups(_request("admin"), before_id=job["id"]).body)
    assert older["items"] == []


def test_temporary_lookup_details_show_saved_extension_result_without_raw_body(monkeypatch):
    monkeypatch.setattr(api.healthboard_auth, "enabled", lambda: True)
    store.reset()
    candidate_id = store.add_candidate("Example Person", "Austin, TX", source="indeed")
    store.enqueue_contact_lookup_jobs(
        "diagnostics-run", [candidate_id], "test-user", job_source="experimental_extension",
    )
    job = store.claim_contact_lookup_job()
    store.finish_contact_lookup_job(job["id"], "succeeded", {
        "status": "found", "emails": ["private@example.test"], "phones": ["5550100"],
        "api_response": {"body": {"source": "usphonebook", "secret": "raw-private-value"}},
    })
    details = json.loads(api.diagnostics_lookup_details().body)
    item = details["items"][0]
    assert item["candidate_name"] == "Example Person"
    assert item["location"] == "Austin, TX"
    assert item["output"]["emails"] == ["private@example.test"]
    assert item["output"]["phones"] == ["5550100"]
    assert "raw-private-value" not in json.dumps(details)
    public = json.loads(api.diagnostics_lookups(_request("admin")).body)
    assert "Example Person" not in json.dumps(public)
    assert "private@example.test" not in json.dumps(public)


def test_public_lookup_error_does_not_echo_untrusted_text():
    item = api._public_diagnostic_lookup_item({
        "id": 7, "job_key": "job", "status": "failed", "created": 1,
        "updated": 2, "last_error": "private@example.test reason=scraper_timeout endpoint=Staging api11",
        "requested_by": "private@example.test", "candidate_id": 123,
        "result": {"source": "private@example.test", "upstream_job_id": "private@example.test"},
    })
    assert item["error"] == "scraper_timeout (Staging api11)"
    assert item["source"] == ""
    assert item["hub_job_id"] == ""
    assert "private@example.test" not in json.dumps(item)


def test_activity_snapshot_and_ceipal_error_category():
    store.reset()
    candidate_id = store.add_candidate("Example Person", "Austin, TX", source="indeed")
    store.set_candidate_ats_route(candidate_id, "test-user", "ceipal", {
        "ceipal_upload": {"error": "State id should be numerical/integer"},
    })
    store.enqueue_ceipal_delivery(candidate_id, 1, "test-user")
    snapshot = store.diagnostics_activity_snapshot(limit=5)
    assert set(snapshot) == {"ceipal", "nexus", "api_requests", "active", "measured_at"}
    assert snapshot["active"]["hub_http_calls"] == 0
    assert len(snapshot["ceipal"]) == 1
    assert api._diagnostic_delivery_item(snapshot["ceipal"][0], "ceipal", snapshot["measured_at"])["error"] == "invalid_state_id"
    item = api._diagnostic_delivery_item({
        "id": 8, "candidate_id": 42, "status": "indeterminate",
        "created": 100, "updated": 112, "last_error": "",
        "eligibility": json.dumps({"ceipal_upload": {
            "error": "private@example.test: State id should be numerical/integer"
        }}),
    }, "ceipal", 120)
    assert item["error"] == "invalid_state_id"
    assert item["elapsed_seconds"] == 12
    assert "private@example.test" not in json.dumps(item)


def test_overview_shows_measured_activity_without_raw_details(monkeypatch):
    monkeypatch.setattr(api.healthboard_auth, "enabled", lambda: True)
    store.reset()
    candidate_id = store.add_candidate("Example Person", "Austin, TX", source="indeed")
    store.enqueue_contact_lookup_jobs(
        "diagnostics-run", [candidate_id], "private@example.test",
        job_source="experimental_extension",
    )
    activity_id = store.begin_api_request("quick_sourcer", "GET /api/quick-sourcer/external/jobs/test")
    overview = json.loads(api.diagnostics_overview().body)
    assert overview["running"]["lookup_queued"] == 1
    assert overview["running"]["hub_http_calls"] == 1
    assert overview["analytics"]["lookups"]["sample_size"] == 1
    assert overview["hub_http_calls"][0]["operation"] == "Poll Hub job"
    assert "private@example.test" not in json.dumps(overview)
    store.finish_api_request(activity_id)


def test_hub_api_input_output_are_saved_without_candidate_values(monkeypatch):
    store.reset()
    monkeypatch.setattr(config, "QUICK_SOURCER_BASE_URL", "https://hub.test")
    request = httpx.Request("POST", "https://hub.test/find")
    monkeypatch.setattr(quick_sourcer_client.httpx, "request", lambda *_args, **_kwargs:
                        httpx.Response(200, request=request, json={
                            "found": False, "source": "usphonebook",
                            "name": "Private Person", "email": "private@example.test",
                        }))
    quick_sourcer_client._call("POST", "/find", {
        "name": "Private Person", "state": "TX", "api_key": "secret-key",
    })
    row = store.diagnostics_activity_snapshot(limit=1)["api_requests"][0]
    public = api._diagnostic_api_item(row, float(row["finished"]))
    assert public["input"] == {"method": "POST", "purpose": "Find contact",
                               "fields_present": ["name", "state"]}
    assert public["output"] == {"status": "completed", "http_status": 200,
                                "found": False, "source": "usphonebook"}
    assert "Private Person" not in json.dumps(row)
    assert "private@example.test" not in json.dumps(row)
    assert "secret-key" not in json.dumps(row)


def test_diagnostics_list_only_experimental_jobs(monkeypatch):
    monkeypatch.setattr(api.healthboard_auth, "enabled", lambda: True)
    store.reset()
    candidate_id = store.add_candidate("Another Person", "Dallas, TX", source="indeed")
    store.enqueue_contact_lookup_jobs("ordinary-run", [candidate_id], "test-user")
    listing = json.loads(api.diagnostics_lookups(_request("admin")).body)
    assert listing["items"] == []


def test_diagnostics_http_public_summary_private_detail(monkeypatch):
    monkeypatch.setattr(api.healthboard_auth, "enabled", lambda: True)
    monkeypatch.setattr(
        api.healthboard_auth, "verify_extension_token",
        lambda token: {"user_id": "test-user", "role": token},
    )
    store.reset()
    async def check():
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(transport=transport, base_url="https://medhunt2.test") as client:
            assert (await client.get("/diagnostics")).status_code == 200
            assert (await client.get("/diagnostics/lookups")).status_code == 200
            assert (await client.get("/diagnostics/overview")).status_code == 200
            assert (await client.get("/diagnostics/lookup-details")).status_code == 200
            assert (await client.get("/diagnostics/private-lookups")).status_code == 401
            assert (await client.get(
                "/diagnostics/lookups", headers={"X-HealthBoard-Extension-Token": "recruiter"},
            )).status_code == 200
            assert (await client.get(
                "/diagnostics/lookups", headers={"X-HealthBoard-Extension-Token": "admin"},
            )).status_code == 200
            assert (await client.get("/diagnostics/lookups/1")).status_code == 401
            assert (await client.get(
                "/diagnostics/lookups/1", headers={"X-HealthBoard-Extension-Token": "recruiter"},
            )).status_code == 403
    asyncio.run(check())


def test_ceipal_awaiting_receipt_is_visible_and_not_complete():
    store.reset()
    cid = store.add_candidate("Test User", "Boston, MA")
    store.set_candidate_ats_route(cid, "test-user", "ceipal")
    store.enqueue_ceipal_delivery(cid, 1, "test-user")
    row = store.claim_ceipal_delivery()
    assert store.mark_ceipal_delivery_writing(row["id"], row["lease_until"])
    assert store.finish_ceipal_delivery(row["id"], row["lease_until"], "halo_pending")
    snapshot = store.diagnostics_activity_snapshot(limit=5)
    assert snapshot["active"]["ceipal"] == {"halo_pending": 1}
    item = api._diagnostic_delivery_item(snapshot["ceipal"][0], "ceipal", row["created"] + 100)
    assert item["elapsed_seconds"] == 100
    assert api._diagnostic_sample_stats([item], {"uploaded"})["completed"] == 0

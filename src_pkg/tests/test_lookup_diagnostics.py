"""Administrator lookup diagnostics keep raw responses out of list results."""
import json
import asyncio
from types import SimpleNamespace

import httpx
import pytest

import api
from sourcing import store


def _request(role):
    return SimpleNamespace(state=SimpleNamespace(user={"sub": "test-user", "role": role}))


def test_experimental_lookup_diagnostics_require_admin_and_hide_raw_list(monkeypatch):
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

    with pytest.raises(api.HTTPException) as denied:
        api.diagnostics_lookups(_request("recruiter"))
    assert denied.value.status_code == 403
    with pytest.raises(api.HTTPException) as denied_detail:
        api.diagnostics_lookup_detail(job["id"], _request("recruiter"))
    assert denied_detail.value.status_code == 403

    listing = json.loads(api.diagnostics_lookups(_request("admin")).body)
    assert len(listing["items"]) == 1
    item = listing["items"][0]
    assert item["source"] == "usphonebook"
    assert item["hub_job_id"] == "hub-example"
    assert item["status"] == "succeeded"
    assert item["response_available"] is True
    assert "private@example.test" not in json.dumps(listing)

    detail = json.loads(api.diagnostics_lookup_detail(job["id"], _request("admin")).body)
    assert detail["result"]["api_response"]["body"]["email"] == "private@example.test"
    older = json.loads(api.diagnostics_lookups(_request("admin"), before_id=job["id"]).body)
    assert older["items"] == []


def test_diagnostics_list_only_experimental_jobs(monkeypatch):
    monkeypatch.setattr(api.healthboard_auth, "enabled", lambda: True)
    store.reset()
    candidate_id = store.add_candidate("Another Person", "Dallas, TX", source="indeed")
    store.enqueue_contact_lookup_jobs("ordinary-run", [candidate_id], "test-user")
    listing = json.loads(api.diagnostics_lookups(_request("admin")).body)
    assert listing["items"] == []


def test_diagnostics_http_requires_admin_session(monkeypatch):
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
            assert (await client.get("/diagnostics/lookups")).status_code == 401
            assert (await client.get(
                "/diagnostics/lookups", headers={"X-HealthBoard-Extension-Token": "recruiter"},
            )).status_code == 403
            assert (await client.get(
                "/diagnostics/lookups", headers={"X-HealthBoard-Extension-Token": "admin"},
            )).status_code == 200
    asyncio.run(check())

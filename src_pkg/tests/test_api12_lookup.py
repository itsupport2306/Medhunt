"""API12 integration tests use the SQLite test database and intercepted HTTP/ATS."""
from types import SimpleNamespace

import pytest
import httpx
from fastapi import HTTPException
import api
from sourcing import (api12_lookup as adapter, apify_lookup, config, contact_access,
                      contact_lookup_queue as queue, healthboard_auth, quick_sourcer_client, store)

QUERY = {"firstName": "Ava", "middleName": "J", "lastName": "Example", "location": "Boston, MA"}
OUTPUT = {"found": True, "source": "truepeoplesearch", "details": {
    "profile": {"fullName": "Ava Examples", "phones": ["(202) 555-0101"]},
    "summary": {"emails": ["Ava@example.test", "a***@example.test", "not-email"]},
    "phoneDetails": [{"number": "2025550101", "type": "Wireless"}, {"number": "2025550102"}],
    "emails": ["ava@example.test"],
}}


@pytest.fixture
def pilot(monkeypatch):
    store.reset()
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "medhunt2.onrender.com")
    monkeypatch.setenv("API12_TEST_KEY", "test-dummy-key")
    monkeypatch.setattr(config, "QUICK_SOURCER_TRUSTED_FOR_SYNC", True)
    monkeypatch.setattr(healthboard_auth, "enabled", lambda: True)
    monkeypatch.setattr(healthboard_auth, "medhunt_contact_lookup_limit", lambda *a: 10)
    monkeypatch.setattr(healthboard_auth, "report_enrichment_service", lambda **k: True)
    monkeypatch.setattr(queue, "notify_submission", lambda: None)
    for module, attribute in [(quick_sourcer_client, "_call"), (apify_lookup, "advance")]:
        monkeypatch.setattr(module, attribute, lambda *a, **k: pytest.fail("wrong provider"))
    cid = store.add_candidate("Ava J Example", "Boston, MA", source="indeed", source_id="selected")
    calls, ats = [], []
    monkeypatch.setattr(queue.nexus_delivery, "queue_latest_resume_if_ready", lambda cid, uid: ats.append(("nexus", cid)))
    monkeypatch.setattr(queue.ceipal_delivery, "queue_saved_indeed", lambda c, uid: ats.append(("ceipal", c["id"])))
    user = dict(sub="test-12", email="LUCKY@RADIXSOL.COM")
    req = SimpleNamespace(state=SimpleNamespace(user=user, healthboard_extension_token="auth"))
    batch = api.ContactLookupBatchIn(run_id="api12-test-100", candidate_ids=[cid], confirmed=True)
    row = {"status": "done", "input": QUERY.copy(), "output": OUTPUT}
    p = SimpleNamespace(cid=cid, req=req, calls=calls, ats=ats, batch=batch, row=row, responses=[])

    def fake(method, url, **kw):
        calls.append(method)
        assert kw["headers"]["X-API-Key"] == "test-dummy-key"
        assert not kw["follow_redirects"] and not kw["trust_env"]
        if method == "POST":
            assert url == adapter.ROOT + "lookups"
            assert kw["json"] == {"records": [QUERY]}
            return httpx.Response(202, json={"jobId": "one", "total": 1})
        assert url == adapter.ROOT + "lookups/one"
        if p.responses:
            return p.responses.pop(0)
        return httpx.Response(200, json={"jobId": "one", "total": 1, "status": "done", "results": [row]})
    monkeypatch.setattr(httpx, "request", fake)
    return p


def step(monkeypatch):
    now = store.time.time()
    monkeypatch.setattr(store.time, "time", lambda: now + 12)
    return queue.process_once()["status"]


@pytest.mark.parametrize("target", ["nexus", "ceipal"])
def test_persistence_and_route(pilot, monkeypatch, target):
    p = pilot
    p.req.state.user["delivery_targets"] = {target: True}
    store.add_dnc("2025550102")
    assert api.api12_ready(p.req)["enabled"]
    assert not apify_lookup.configured()
    api.api12_queue(p.batch, p.req)
    api.api12_queue(p.batch, p.req)
    p.responses = [httpx.Response(503), httpx.Response(200, json={"jobId": "one", "total": 1, "status": "running"})]
    assert [step(monkeypatch) for _ in range(4)] == ["pending"] * 3 + ["succeeded"]
    assert p.calls == ["POST", "GET", "GET", "GET"]
    assert p.ats == [(target, p.cid)]
    assert not queue.process_once()
    saved = store.get_candidate(p.cid)
    assert saved["name"] == "Ava J Example" and saved["verification"]["source"] == "api12"
    assert saved["verification"]["record"]["source_site"] == "truepeoplesearch"
    assert saved["phones"] == ["2025550101"] and saved["emails"] == ["ava@example.test"]
    projected = contact_access.project_candidate(saved)
    assert projected["contacts_trusted"] and projected["phone_contacts"][0]["kind"] == "mobile"
    result = api.contact_lookup_queue_status(p.batch, p.req)["items"][0]["result"]
    assert result["api12_display"]["name"] == "Ava Examples" and result["resume_required"]
    assert "test-dummy-key" not in str(result) and "upstream_job_id" not in result
    p.req.state.user["sub"] = "other"
    assert api.contact_lookup_queue_status(p.batch, p.req)["items"] == []


@pytest.mark.parametrize("case", ["empty", "not_found", "changed", "wrong_input", "bad_id", "invalid", "suppressed", "timeout"])
def test_do_not_erase_contacts(pilot, monkeypatch, case):
    p = pilot
    store.update_candidate(p.cid, phones=["2025550199"], emails=["old@example.test"])
    api.api12_queue(p.batch, p.req)
    assert step(monkeypatch) == "pending"
    expected = "failed"
    if case == "empty":
        p.row["output"] = {"found": True, "details": {"emails": ["a***@example.test"]}}
        expected = "not_found"
    elif case == "not_found":
        p.row["output"] = {"found": False}
        expected = "not_found"
    elif case == "changed":
        store.update_candidate(p.cid, source_id="different")
    elif case == "wrong_input":
        p.row["input"]["firstName"] = "Alex"
    elif case == "bad_id":
        p.responses = [httpx.Response(200, json={"jobId": "two", "total": 1, "status": "done"})]
    elif case == "invalid":
        p.row["output"] = {}
    elif case == "suppressed":
        for val in ("2025550101", "2025550102", "ava@example.test"):
            store.add_dnc(val)
        expected = "not_found"
    elif case == "timeout":
        monkeypatch.setattr(adapter, "MAX_WAIT", 1)
    assert step(monkeypatch) == expected
    assert not p.ats and not queue.process_once()
    saved = store.get_candidate(p.cid)
    assert saved["emails"] == ["old@example.test"] and saved["phones"] == ["2025550199"]


@pytest.mark.parametrize("case", ["wrong_user", "no_token", "no_key", "wrong_service"])
def test_disabled(pilot, monkeypatch, case):
    p = pilot
    if case == "wrong_user":
        p.req.state.user["email"] = "unauthorized@example.test"
    elif case == "no_token":
        p.req.state.healthboard_extension_token = ""
    elif case == "no_key":
        monkeypatch.delenv("API12_TEST_KEY")
    else:
        monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "another.onrender.com")
    with pytest.raises(HTTPException) as exc:
        api.api12_queue(p.batch, p.req)
    assert exc.value.status_code in (403, 503)
    assert not p.calls and not queue.process_once()

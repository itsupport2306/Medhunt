"""Production extension regression tests. All network and delivery calls are fakes."""
import time
from types import SimpleNamespace

import httpx
import pytest

import api
from sourcing import (apify_lookup, config, contact_lookup_queue as queue, healthboard_auth,
                      nexus_delivery, production_lookup as prod, store, contact_access)


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setenv("APIFY_TEST_TOKEN", "fake-apify-key")
    monkeypatch.setenv("MEDHUNT_APIFY_PRIMARY", "1")
    monkeypatch.setattr(healthboard_auth, "enabled", lambda: True)
    monkeypatch.setattr(healthboard_auth, "medhunt_contact_lookup_limit", lambda uid: 10)
    monkeypatch.setattr(healthboard_auth, "report_enrichment", lambda *args, **kwargs: True)
    monkeypatch.setattr(healthboard_auth, "report_enrichment_service", lambda **kwargs: True)
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_BASE_URL", "https://experimental.test")
    monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_API_KEY", "fake-experimental-key")
    monkeypatch.setattr(config, "QUICK_SOURCER_BASE_URL", "https://old.test")
    monkeypatch.setattr(config, "QUICK_SOURCER_API_KEY", "unused")
    monkeypatch.setattr(config, "QUICK_SOURCER_TRUSTED_FOR_SYNC", True)
    monkeypatch.setattr(queue, "notify_submission", lambda: None)
    store.reset()
    cid = store.add_candidate("Alex Example", "Boston, MA", source="indeed", source_id="prod_test")
    s = SimpleNamespace(
        cid=cid, hits=[], deliveries=[], apify_status="SUCCEEDED", hub_status="completed",
        apify_code=201, hub_code=202, poll_error=False,
        primary=[{"fullName": "Alex Example", "phones": ["2025550111"], "emails": ["a@example.test"]}],
        fallback={"found": True, "name": "Alex Example", "phone": "2025550122", "source": "usphonebook"},
        request=SimpleNamespace(state=SimpleNamespace(
            user={"sub": "user", "email": "regular@example.test"}, healthboard_extension_token="signed")),
        batch=api.ContactLookupBatchIn(run_id="unique-prod-run", candidate_ids=[cid], confirmed=True),
    )
    monkeypatch.setattr(nexus_delivery, "queue_latest_resume_if_ready", lambda *args: s.deliveries.append(args))

    def http(method, url, **opts):
        req = httpx.Request(method, url)
        assert "fake-" not in url
        def response(body, code=200):
            return httpx.Response(code, json=body, request=req)
        if url.startswith(apify_lookup.ROOT):
            assert opts["headers"]["Authorization"] == "Bearer fake-apify-key"
            run = {"id": "testApifyRun", "actId": apify_lookup.ACTOR}
            if method == "POST":
                assert opts["json"]["names"] == ["Alex Example, Boston, MA"]
                assert "maxTotalChargeUsd=0.05" in url and opts["json"]["maxItems"] == 1
                s.hits.append("apify")
                return response({"data": run}, s.apify_code)
            if "actor-runs" in url:
                s.hits.append("poll")
                return response({"data": dict(run, status=s.apify_status, defaultDatasetId="testdataset")})
            assert "datasets/testdataset/items" in url
            s.hits.append("items")
            return response(s.primary)
        if not url.startswith("https://experimental.test/"):
            pytest.fail("Unexpected request outside the two test providers")
        assert opts["headers"]["X-API-Key"] == "fake-experimental-key"
        assert "Authorization" not in opts["headers"]
        if url.endswith("/find"):
            s.hits.append("direct")
            return response(s.fallback, 200 if s.hub_code == 202 else s.hub_code)
        if url.endswith("/jobs"):
            s.hits.append("hub")
            return response({"job_id": "hub1"}, s.hub_code)
        assert url.endswith("/jobs/hub1")
        s.hits.append("hub_poll")
        if s.poll_error:
            raise httpx.TimeoutException("timeout")
        return response({"status": s.hub_status, "result": s.fallback})

    monkeypatch.setattr(httpx, "request", http)
    original = time.time
    clock = [original()]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def tick(seconds=6):
        clock[0] += seconds
        job = store.claim_contact_lookup_job()
        assert job and job["job_source"] == getattr(s, "expected_source", prod.JOB)
        return queue._process_job(job)["status"]
    s.tick = tick
    s.read = lambda: api.contact_lookup_queue_status(s.batch, s.request)["items"][0]["result"]
    return s


def test_pilot_token_does_not_enable_apify_for_regular_users(service, monkeypatch):
    s = service
    monkeypatch.delenv("MEDHUNT_APIFY_PRIMARY", raising=False)
    assert api.health()["pilot_ready"] and not api.health()["primary_active"]
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    job = store.claim_contact_lookup_job()
    assert job["job_source"] == "experimental_extension"
    assert queue._process_job(job)["status"] == "pending"
    assert s.hits == ["hub"]
    api.enqueue_contact_lookups(api.ContactLookupBatchIn(
        run_id="ordinary", candidate_ids=[s.cid], confirmed=True), s.request)
    assert store.claim_contact_lookup_job()["job_source"] == "extension"


def test_previously_queued_primary_switches_to_hub_when_disabled(service, monkeypatch):
    s = service
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    monkeypatch.delenv("MEDHUNT_APIFY_PRIMARY", raising=False)
    assert s.tick() == "pending"
    assert s.tick() == "succeeded"
    assert s.hits == ["hub", "hub_poll"]


@pytest.mark.parametrize("submit", [api.enqueue_experimental_contact_lookups, api.enqueue_contact_lookups])
def test_production_routes_are_primary_first(service, submit):
    s = service
    assert api.health()["primary_active"] and api.health()["fallback_configured"]
    with pytest.raises(api.HTTPException):
        api.pilot_ready(s.request)
    submit(s.batch, s.request)
    submit(s.batch, s.request)
    assert s.tick() == "pending"
    s.apify_status = "RUNNING"
    assert s.tick() == "pending"
    s.apify_status = "SUCCEEDED"
    assert s.tick() == "succeeded"
    assert s.hits == ["apify", "poll", "poll", "items"]
    assert s.read()["phones"] == ["2025550111"]
    assert "apify_display" not in s.read()
    assert s.read()["lookup_provider"] == apify_lookup.SOURCE
    assert s.deliveries == [(s.cid, "user")]
    assert not store.claim_contact_lookup_job()


@pytest.mark.parametrize("scenario", ["no_record", "different_name", "limited", "empty", "dnc",
                                      "credit", "throttle", "failed", "timeout", "invalid"])
def test_hub_fallback_once(service, scenario):
    s = service
    if scenario == "no_record":
        s.primary = []
    if scenario == "different_name":
        s.primary[0]["fullName"] = "Alex Different"
    if scenario == "limited":
        s.primary[0]["freePlanNote"] = "summary"
    if scenario == "empty":
        s.primary = [{"fullName": "Alex Example"}]
    if scenario == "invalid":
        s.primary = {"bad": "data"}
    if scenario == "dnc":
        store.add_dnc("2025550111")
        store.add_dnc("a@example.test")
    if scenario in ("credit", "throttle"):
        s.apify_code = 402 if scenario == "credit" else 429
    if scenario == "failed":
        s.apify_status = "FAILED"
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    assert s.tick() == "pending"
    if "hub" not in s.hits:
        assert s.tick(130 if scenario == "timeout" else 6) == ("succeeded" if scenario == "different_name" else "pending")
    if scenario == "different_name":
        assert s.hits == ["apify","poll","items"]
        assert s.read()["phones"] == ["2025550111"]
        assert store.get_candidate(s.cid)["name"] == "Alex Example"
        return
    assert s.hits[-1] == "hub" and not s.deliveries
    s.hub_status = "running"
    assert s.tick() == "pending"
    s.poll_error = True
    assert s.tick() == "pending"
    s.poll_error = False
    s.hub_status = "completed"
    assert s.tick() == "succeeded"
    assert s.hits[0] == "apify" and s.hits.count("apify") == s.hits.count("hub") == 1
    public = s.read()
    assert public["phones"] == ["2025550122"] and not public["emails"]
    assert public["lookup_provider"] == prod.HUB and public["fallback_reason"]
    assert public["upstream_job_id"] == "hub1" and public["source"] == "usphonebook"
    assert store.get_candidate(s.cid)["phones"] == ["2025550122"]
    assert s.deliveries == [(s.cid, "user")]


@pytest.mark.parametrize("mode", ["failed", "missing", "empty", "different_name", "deadline", "busy"])
def test_failed_pair_preserves_existing_candidate(service, monkeypatch, mode):
    s = service
    store.update_candidate(s.cid, phones=["2025550199"])
    s.primary = []
    if mode == "missing":
        monkeypatch.setattr(config, "QUICK_SOURCER_JOBS_API_KEY", "")
    if mode == "failed":
        s.hub_status = "failed"
    if mode == "empty":
        s.fallback = {"found": False}
    if mode == "different_name":
        s.fallback["name"] = "Someone Else"
    if mode == "busy":
        s.hub_code = 503
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    s.tick()
    terminal = s.tick()
    if terminal == "pending":
        terminal = s.tick(305 if mode == "deadline" else 6)
    if mode == "different_name":
        assert terminal == "succeeded" and s.read()["phones"] == ["2025550122"]
        assert s.read()["lookup_provider"] == prod.HUB
        return
    assert terminal == ("not_found" if mode == "empty" else "failed")
    assert s.hits.count("hub") <= 1 and not s.deliveries
    assert store.get_candidate(s.cid)["phones"] == ["2025550199"]
    assert not store.claim_contact_lookup_job()


@pytest.mark.parametrize("path", ["candidate", "records", "batch"])
@pytest.mark.parametrize("primary", [True, False])
def test_sync_routes(service, path, primary):
    s = service
    if not primary:
        s.primary = []
    if path == "records":
        result = api.records_find(api.QuickSourcerFindIn(name="Alex Example", location="Boston, MA"))
        assert not store.get_candidate(s.cid)["phones"]
    elif path == "candidate":
        result = api.enrich_one(s.cid, s.request)
    else:
        result = api.contact_lookup_batch(s.batch, s.request)["results"][str(s.cid)]
    assert result["status"] == "found"
    assert "apify_display" not in result
    assert result["lookup_provider"] == (apify_lookup.SOURCE if primary else prod.HUB)
    assert s.hits == ["apify", "poll", "items"] + ([] if primary else ["direct"])


def test_no_repeat_after_crash_and_rollback(service, monkeypatch):
    s = service
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    assert store.claim_contact_lookup_job()
    assert s.tick(250) == "pending"
    assert s.hits == ["hub"]
    assert s.tick() == "succeeded"
    monkeypatch.setenv("MEDHUNT_APIFY_PRIMARY", "0")
    assert not api.health()["primary_active"]
    s.batch.run_id = "after-rollback"
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    assert store.claim_contact_lookup_job()["job_source"] == "experimental_extension"


def test_ceipal_preserved_with_phone_only(service):
    s = service
    s.request.state.user["delivery_targets"] = {"ceipal": True}
    s.primary[0]["emails"] = []
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    assert s.tick() == "pending" and s.tick() == "succeeded"
    assert s.read()["ats_destination"] == "ceipal" and s.read()["resume_required"]
    assert contact_access.project_candidate(store.get_candidate(s.cid))["contacts_trusted"]
    assert not s.deliveries and "hub" not in s.hits

@pytest.mark.parametrize("case,outcome", [
    ("hub", "found"), ("empty_record", "found"), ("miss", "not_found"),
    ("failure", "failed"), ("mismatch", "found"), ("both_failed", "failed"),
    ("apify_failed", "failed"), ("hub_failed", "found"), ("submit_failed", "found"),
    ("suppression", "not_found"), ("busy", "found"), ("changed", "failed"),
])
def test_experimental_first(service, monkeypatch, case, outcome):
    s = service
    s.expected_source = "experimental_extension"
    monkeypatch.delenv("MEDHUNT_APIFY_PRIMARY")
    monkeypatch.setenv("MEDHUNT_APIFY_FALLBACK","1")
    events=[]
    monkeypatch.setattr(healthboard_auth,"report_enrichment_service",lambda **kw:events.append(kw))
    if case not in ("hub","suppression"):
        s.fallback = ({"found":True,"name":"Alex Example"} if case=="empty_record" else {"found":False})
    if case=="suppression":
        store.add_dnc("2025550122")
    if case in ("failure","both_failed","hub_failed"):
        s.hub_status="failed"
    if case=="submit_failed":
        s.hub_code=503
    if case in ("failure","miss"):
        s.primary=[]
    if case in ("both_failed","apify_failed"):
        s.apify_status="FAILED"
    if case=="mismatch":
        s.primary[0]["fullName"]="Someone Else"
    if case=="busy":
        real=apify_lookup.start
        first=[True]
        def once(*a):
            if first and first.pop():
                raise apify_lookup.ConcurrencyLimit()
            return real(*a)
        monkeypatch.setattr(apify_lookup,"start",once)
    api.enqueue_experimental_contact_lookups(s.batch,s.request)
    for i in range(8):
        status=s.tick(12)
        if case=="changed" and i==1:
            monkeypatch.setattr(queue.fallback,"fingerprint",lambda c:"changed")
        if status!="pending":
            break
    assert s.hits[0]=="hub"
    assert s.hits.count("apify")==int(case not in ("hub","suppression","changed"))
    assert len(events)==1 and events[0]["status"]==outcome
    assert events[0]["provider"]==("experimental_hub" if case in ("hub","suppression") else "apify_fallback")
    assert bool(s.deliveries)==(outcome=="found")
    body=api.HaloLookupResponseIn(user_id="user",run_id=s.batch.run_id,candidate_id=s.cid)
    response=api.halo_lookup_response(body)
    assert response["lookup_status"]==outcome
    if case=="mismatch":
        assert response["apify"]["record"]["fullName"]=="Someone Else"
        assert response["apify"]["status"] == "found"
        assert s.read()["phones"] == ["2025550111"] and "apify_display" not in s.read()
        assert store.get_candidate(s.cid)["phones"] == ["2025550111"]
        assert store.get_candidate(s.cid)["name"] == "Alex Example"
        store.add_dnc("2025550111")
        assert "2025550111" not in str(api.halo_lookup_response(body))
    if case=="empty_record":
        assert response["experimental"]["status"]=="not_found"
        assert response["apify"]["status"]=="found"
    with pytest.raises(api.HTTPException) as err:
        api.halo_lookup_response(api.HaloLookupResponseIn(user_id="other",run_id=s.batch.run_id,candidate_id=s.cid))
    assert err.value.status_code==404


def test_medhunt2_defaults_and_kill_switch(service, monkeypatch):
    monkeypatch.delenv("MEDHUNT_APIFY_FALLBACK", raising=False)
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "medhunt2.onrender.com")
    health = api.health()
    assert health["experimental_primary"] and not health["apify_fallback_active"]
    assert not health["pilot_ready"]
    assert not health["primary_active"] and health["apify_max_concurrent"] == 25
    monkeypatch.setenv("MEDHUNT_APIFY_FALLBACK", "0")
    assert api.health()["experimental_primary"] and not api.health()["apify_fallback_active"]
    monkeypatch.delenv("MEDHUNT_APIFY_FALLBACK")
    monkeypatch.delenv("APIFY_TEST_TOKEN")
    assert api.health()["experimental_primary"] and not api.health()["apify_fallback_active"]
    monkeypatch.setenv("APIFY_TEST_TOKEN", "fake")
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "medhunt1.onrender.com")
    assert not api.health()["apify_fallback_active"]


@pytest.mark.parametrize("path", ["candidate", "records", "refresh", "batch", "halo"])
@pytest.mark.parametrize("scenario", ["hit", "miss", "error"])
def test_opt_in_fallback_other_routes(service, monkeypatch, path, scenario):
    from sourcing import quick_sourcer_client as hub
    monkeypatch.setenv("MEDHUNT_APIFY_FALLBACK", "1")
    monkeypatch.setattr(config, "QUICK_SOURCER_API_KEY", "")
    s = service
    if scenario == "miss":
        s.fallback = {"found": False}
    if scenario == "error":
        s.hub_status = "failed"
    body = api.QuickSourcerFindIn(name="Alex Example", location="Boston, MA")
    if path == "candidate":
        result = api.enrich_one(s.cid, s.request)
    elif path == "records":
        result = api.records_find(body)
    elif path == "refresh":
        store.save_provider_lookup("quick_sourcer", "prior", s.cid, hub._external_key(17), "found", {})
        result = api.records_candidate(17, refresh=True)
    elif path == "batch":
        result = api.contact_lookup_batch(s.batch, s.request)["results"][str(s.cid)]
    else:
        result = api.halo_experimental_record(body)
        assert result["found"] and not s.deliveries
    assert result.get("lookup_provider", result.get("source")) == (
        "experimental_hub" if scenario == "hit" else "apify_fallback")
    assert ("2025550122" if scenario == "hit" else "2025550111") in str(result)
    assert s.hits == ["hub", "hub_poll"] + ([] if scenario == "hit" else ["apify", "poll", "items"])


@pytest.mark.parametrize("path", ["enqueue", "extension", "halo_backfill"])
def test_opt_in_fallback_remaining_queue_routes(service, monkeypatch, path):
    monkeypatch.setenv("MEDHUNT_APIFY_FALLBACK", "1")
    monkeypatch.setattr(healthboard_auth, "report_halo_profile_backfill", lambda **kw: True)
    s = service
    s.fallback = {"found": False}
    if path == "enqueue":
        s.expected_source = "experimental_extension"
        api.enqueue_contact_lookups(s.batch, s.request)
    else:
        s.expected_source = path
        store.enqueue_contact_lookup_jobs(s.batch.run_id, [s.cid], "user", job_source=path)
    for _ in range(6):
        if s.tick() == "succeeded":
            break
    assert s.hits == ["hub", "hub_poll", "apify", "poll", "items"]
    assert store.get_candidate(s.cid)["phones"] == ["2025550111"]


def test_medhunt2_direct_dnc(service, monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "medhunt2.onrender.com")
    store.add_dnc("2025550122")
    body = api.QuickSourcerFindIn(name="Alex Example", location="Boston, MA")
    result = api.halo_experimental_record(body)
    assert not result["found"] and "2025550122" not in str(result)
    assert service.hits == ["hub", "hub_poll"]


def test_medhunt2_monitor_and_disabled_fallback(service, monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "medhunt2.onrender.com")
    monkeypatch.setenv("MEDHUNT_APIFY_FALLBACK", "0")
    assert api.halo_api_monitor()["service"] == "medhunt2"
    service.fallback = {"found": False}
    result = api.records_find(api.QuickSourcerFindIn(name="Alex Example", location="Boston, MA"))
    assert result["lookup_provider"] == "experimental_hub" and result["status"] == "not_found"
    assert service.hits == ["hub", "hub_poll"]

@pytest.fixture
def hub_only(service, monkeypatch):
    # Simulate the deployed service with the old token and switches still present.
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "medhunt2.onrender.com")
    monkeypatch.setenv("MEDHUNT_APIFY_FALLBACK", "1")
    monkeypatch.setenv("MEDHUNT_APIFY_PRIMARY", "1")
    service.expected_source = "experimental_extension"
    service.events = []
    monkeypatch.setattr(healthboard_auth, "report_enrichment_service",
                        lambda **kw: service.events.append(kw))
    return service


@pytest.mark.parametrize("path", ["v57", "enqueue", "extension", "halo_backfill"])
@pytest.mark.parametrize("scenario", ["hit", "empty", "miss", "failed", "slow", "suppressed"])
def test_experimental_only_queue(hub_only, monkeypatch, path, scenario):
    s = hub_only
    monkeypatch.setattr(healthboard_auth, "report_halo_profile_backfill", lambda **kw: True)
    if scenario == "empty":
        s.fallback = {"found": True, "name": "Alex Example", "source": "usphonebook"}
    if scenario == "miss":
        s.fallback = {"found": False}
    if scenario == "failed":
        s.hub_status = "failed"
    if scenario == "suppressed":
        store.add_dnc("2025550122")
    if path == "v57":
        api.enqueue_experimental_contact_lookups(s.batch, s.request)
    elif path == "enqueue":
        api.enqueue_contact_lookups(s.batch, s.request)
    else:
        s.expected_source = path
        store.enqueue_contact_lookup_jobs(s.batch.run_id, [s.cid], "user", job_source=path)
    assert s.tick() == "pending"
    if scenario == "slow":
        s.hub_status = "running"
        assert s.tick(315) == "pending"
        s.hub_status = "completed"
    status = s.tick()
    success = scenario in {"hit", "slow"}
    assert status == ("succeeded" if success else "failed" if scenario == "failed" else "not_found")
    assert s.hits[0] == "hub" and set(s.hits) <= {"hub", "hub_poll"}
    assert s.hits.count("hub") == 1
    if path != "halo_backfill":
        assert s.read()["lookup_provider"] == "experimental_hub"
        assert bool(s.deliveries) == success
        assert len(s.events) == 1 and s.events[0]["provider"] == "experimental_hub"
        assert s.events[0]["status"] == ("found" if success else status)
    assert bool(store.get_candidate(s.cid)["phones"]) == success


@pytest.mark.parametrize("path", ["candidate", "records", "batch", "halo"])
def test_experimental_only_sync_miss(hub_only, path):
    s = hub_only
    s.fallback = {"found": True, "name": "Alex Example"}
    body = api.QuickSourcerFindIn(name="Alex Example", location="Boston, MA")
    if path == "candidate":
        result = api.enrich_one(s.cid, s.request)
    elif path == "records":
        result = api.records_find(body)
    elif path == "batch":
        result = api.contact_lookup_batch(s.batch, s.request)["results"][str(s.cid)]
    else:
        result = api.halo_experimental_record(body)
    assert not s.deliveries and s.hits == ["hub", "hub_poll"]
    if path == "halo":
        assert not result["found"] and result["source"] == "experimental_hub"
    else:
        assert result["status"] == "not_found" and result["lookup_provider"] == "experimental_hub"


def test_disabled_even_for_test_accounts(hub_only):
    s = hub_only
    health = api.health()
    assert health["experimental_primary"]
    assert not any(health[k] for k in ("primary_active", "pilot_ready", "apify_fallback_active"))
    s.request.state.user["email"] = next(iter(apify_lookup.TESTERS))
    with pytest.raises(api.HTTPException) as exc:
        api.pilot_queue(s.batch, s.request)
    assert exc.value.status_code == 503
    with pytest.raises(apify_lookup.LookupFailure):
        apify_lookup.start("Alex Example", "Boston, MA")
    with pytest.raises(apify_lookup.LookupFailure):
        apify_lookup._request("actors/test/runs", {})
    assert s.hits == []


@pytest.mark.parametrize("prior,outcome", [("timeout", "succeeded"), ("completed", "not_found"), ("failed", "failed")])
def test_deploy_between_hub_and_fallback(hub_only, prior, outcome):
    s = hub_only
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    job = store.claim_contact_lookup_job()
    state = {"fallback_stage": "apify", "candidate_key": queue.fallback.fingerprint(store.get_candidate(s.cid)),
             "upstream_job_id": "hub1", "upstream_status": prior, "hub_submitted_at": time.time()-330,
             "hub_outcome": "not_found" if prior == "completed" else "failed"}
    store.finish_contact_lookup_job(job["id"], "retry", state, retry_at=time.time())
    assert s.tick() == outcome
    assert s.hits == (["hub_poll"] if prior == "timeout" else [])
    assert len(s.events) == 1 and s.events[0]["provider"] == "experimental_hub"


def test_experimental_only_ceipal(hub_only):
    s = hub_only
    s.request.state.user["delivery_targets"] = {"ceipal": True}
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    assert s.tick() == "pending" and s.tick() == "succeeded"
    assert s.read()["ats_destination"] == "ceipal" and s.read()["resume_required"]
    assert contact_access.project_candidate(store.get_candidate(s.cid))["contacts_trusted"]
    assert s.hits == ["hub","hub_poll"] and not s.deliveries

@pytest.mark.parametrize("recovers", [True, False])
def test_experimental_only_poll_transport(hub_only, recovers):
    s = hub_only
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    assert s.tick() == "pending"
    s.poll_error = True
    for _ in range(7):
        assert s.tick(16) == "pending"
    if recovers:
        s.poll_error = False
        s.hub_status = "queued"
        assert s.tick(220) == "pending"
        s.poll_error = True
        assert s.tick(16) == "pending"
        s.poll_error = False
        s.hub_status = "completed"
    assert s.tick(16) == ("succeeded" if recovers else "failed")
    assert s.hits.count("hub") == 1 and "apify" not in s.hits
    assert s.read()["lookup_provider"] == "experimental_hub"


def _next_run(s, run_id):
    s.batch = api.ContactLookupBatchIn(run_id=run_id, candidate_ids=[s.cid], confirmed=True)
    api.enqueue_experimental_contact_lookups(s.batch, s.request)


@pytest.mark.parametrize("empty", [
    {"found": False},
    {"found": True, "source": "usphonebook", "profile": {"fullPhoneAndAddressGated": True}},
    {"found": True, "source": "searchpeoplefree", "email": "a***@example.test"},
])
def test_v57_ignores_legacy_empty_and_caches_retry_hit(hub_only, empty):
    s = hub_only
    hub = queue.quick_sourcer_client
    key = hub._experimental_key("Alex Example", "Boston, MA")
    old = hub.normalize(empty)
    store.save_provider_lookup("quick_sourcer", "external", s.cid, key, old["status"], old)
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    assert s.tick() == "pending"
    # A repeat submit of the same run or a status read must not start a new job.
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    api.contact_lookup_queue_status(s.batch, s.request)
    assert s.tick() == "succeeded"
    assert s.read()["phones"] == ["2025550122"]
    _next_run(s, "hit-again")
    assert s.tick() == "succeeded"
    assert s.read()["phones"] == ["2025550122"]
    assert s.hits == ["hub", "hub_poll"]
    assert len(s.events) == 2


@pytest.mark.parametrize("empty", [
    {"found": False},
    {"found": True, "name": "Alex Example", "candidate_id": 678, "phones": [], "email": ""},
    {"found": True, "candidate_id": 678, "summary": {"emails": ["a***@example.test"]}},
])
def test_v57_new_miss_does_not_block_next_run(hub_only, empty):
    s = hub_only
    hub = queue.quick_sourcer_client
    s.fallback = empty
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    assert s.tick() == "pending" and s.tick() == "not_found"
    assert not s.deliveries
    assert s.read()["status"] == "not_found"
    assert store.get_provider_lookup("quick_sourcer", hub._experimental_key("Alex Example", "Boston, MA")) is None
    assert store.get_provider_lookup("quick_sourcer", hub._external_key(678)) is None
    s.fallback = {"found": True, "summary": {"emails": ["new@example.test"]}}
    _next_run(s, "retry-after-empty")
    assert s.tick() == "pending" and s.tick() == "succeeded"
    _next_run(s, "reuse-email")
    assert s.tick() == "succeeded"
    assert s.read()["emails"] == ["new@example.test"]
    assert s.hits == ["hub","hub_poll"] * 2


def test_medhunt2_direct_cache_preserves_success_and_ttl(hub_only, monkeypatch):
    s = hub_only
    hub = queue.quick_sourcer_client
    monkeypatch.setattr(config, "QUICK_SOURCER_CACHE_TTL_SECONDS", 30*86400)
    name, location = "Alex Example", "Boston, MA"
    s.fallback = {"found": False}
    assert hub.find(name, location)["status"] == "not_found"
    s.fallback = {"found": True, "profile": {"phones": [{"number": "2025550122"}]}}
    assert hub.find(name, location)["status"] == "found"
    s.fallback = {"found": True, "name": name}
    assert hub.find(name, location, refresh=True)["status"] == "not_found"
    clock = time.time()
    monkeypatch.setattr(time, "time", lambda: clock + 29*86400)
    assert hub.find(name, location)["cached"]
    assert s.hits == ["hub","hub_poll"] * 3
    monkeypatch.setattr(time, "time", lambda: clock + 31*86400)
    assert hub.find(name, location)["status"] == "not_found"
    assert s.hits == ["hub","hub_poll"] * 4


def test_v57_cached_phone_rechecks_suppression(hub_only):
    s = hub_only
    api.enqueue_experimental_contact_lookups(s.batch, s.request)
    assert s.tick() == "pending" and s.tick() == "succeeded"
    store.add_dnc("2025550122")
    s.deliveries.clear()
    _next_run(s, "blocked-after-hit")
    assert s.tick() == "not_found"
    assert not s.read()["phones"] and not s.deliveries
    assert s.hits == ["hub","hub_poll"]

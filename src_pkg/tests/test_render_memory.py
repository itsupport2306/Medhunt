"""Regression checks for a small Render instance. No live providers or DB."""
from concurrent.futures import ThreadPoolExecutor
import gc
import ssl
import threading
import time
from types import SimpleNamespace
import weakref

import pytest

import api
from sourcing import contact_lookup_queue as queue, healthboard_auth, memory_monitor
from sourcing import outbound_tls, resume_extraction


def wait_until(predicate, seconds=4):
    until = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < until
        time.sleep(0.01)


def test_pool_grows_to_limit_releases_jobs_and_shrinks(monkeypatch):
    class Job(dict):
        pass

    size = 12
    pool = queue._LookupPool(size)
    monkeypatch.setattr(queue, "_IDLE_SECONDS", 0.12)
    claimed, finished, refs = [], [], []
    release = threading.Event()
    arrived = threading.Event()
    lock = threading.Lock()

    def claim(limit):
        with lock:
            ids = list(range(len(claimed), min(len(claimed) + limit, size + 1)))
            claimed.extend(ids)
        return [Job(id=i) for i in ids]

    def run(job):
        with lock:
            refs.append(weakref.ref(job))
            if len(refs) == size:
                arrived.set()
        release.wait(4)
        with lock:
            finished.append(job["id"])
        if job["id"] == 0:
            raise ValueError("synthetic worker failure")

    monkeypatch.setattr(queue.store, "claim_contact_lookup_jobs", claim)
    monkeypatch.setattr(queue, "_process_job", run)
    # Do not let pytest retain exception tracebacks and the synthetic job.
    monkeypatch.setattr(queue.logging.getLogger("medhunt.lookup"), "exception", lambda *a: None)
    assert not pool.workers
    pool.dispatcher.start()
    try:
        assert arrived.wait(3)
        assert len(claimed) == pool.busy == len(pool.workers) == size
        release.set()
        wait_until(lambda: len(finished) == size + 1 and pool.busy == 0)
        gc.collect()
        assert all(ref() is None for ref in refs)
        assert sorted(finished) == list(range(size + 1))
        wait_until(lambda: not pool.workers)
    finally:
        release.set()
        pool.close()
    assert not pool.dispatcher.is_alive()


def test_pool_survives_idle_then_burst_and_stop(monkeypatch):
    pending = []
    finished = []
    pool = queue._LookupPool(2)
    monkeypatch.setattr(queue, "_IDLE_SECONDS", 0.05)
    monkeypatch.setattr(queue.store, "claim_contact_lookup_jobs",
                        lambda limit: [pending.pop()] if pending else [])
    monkeypatch.setattr(queue, "_process_job", finished.append)
    pool.dispatcher.start()
    try:
        for i in range(2):
            pending.append({"id": i})
            wait_until(lambda: len(finished) == i + 1 and not pool.workers)
    finally:
        pool.close()
    assert finished == [{"id": 0}, {"id": 1}]


def test_enqueue_during_empty_read_wakes_dispatcher(monkeypatch):
    pool = queue._LookupPool(1)
    monkeypatch.setattr(queue, "_pool", pool)
    first = threading.Event()
    done = threading.Event()

    def claim(limit):
        if not first.is_set():
            first.set()
            queue.notify_submission()
            return []
        return [] if done.is_set() else [{"id": 1}]

    monkeypatch.setattr(queue.store, "claim_contact_lookup_jobs", claim)
    monkeypatch.setattr(queue, "_process_job", lambda job: done.set())
    pool.dispatcher.start()
    try:
        assert done.wait(0.75)
    finally:
        pool.close()


def test_one_verified_tls_context_for_concurrent_calls(monkeypatch):
    monkeypatch.setattr(outbound_tls, "_context", None)
    with ThreadPoolExecutor(max_workers=12) as threads:
        contexts = list(threads.map(lambda _: outbound_tls.verified_context(), range(60)))
    assert all(ctx is contexts[0] for ctx in contexts)
    assert contexts[0].check_hostname and contexts[0].verify_mode == ssl.CERT_REQUIRED


def test_auth_cache_is_bounded_and_refresh_keeps_latest(monkeypatch):
    monkeypatch.setattr(healthboard_auth, "_CACHE_MAX_ENTRIES", 2)
    data = {}
    for i, key in enumerate(["a", "b", "a", "c"]):
        healthboard_auth._remember(data, key, i)
    assert data == {"a": 2, "c": 3}


def test_ceipal_poll_skips_resolved_and_preserves_projection(monkeypatch):
    calls = []
    monkeypatch.setattr(api, "_request_user", lambda request: {"sub": "test"})
    monkeypatch.setattr(api.ats_routing, "destination_for", lambda actor: "ceipal")
    rows = {i: {"destination": "ceipal", "status": "uploaded"} for i in range(1, 101)}
    monkeypatch.setattr(api.store, "get_ceipal_delivery_summary_rows", lambda ids, owner: rows)
    monkeypatch.setattr(api.store, "get_candidates", lambda ids: calls.append(ids) or
                        [{"id": i} for i in ids])
    monkeypatch.setattr(api.contact_access, "project_candidates",
                        lambda candidates: [dict(c, contacts_trusted=False, phones=["test"])
                                            for c in candidates])
    body = api.NexusDeliverySummaryIn(candidate_ids=list(rows))
    assert api.ceipal_delivery_summary(body, None)["uploaded"] == 100
    assert calls == []
    rows[15]["status"] = None
    result = api.ceipal_delivery_summary(body, None)
    assert calls == [[15]]
    assert result["not_sent"] == 1 and result["uploaded"] == 99
    assert result["items"][14]["group"] == "not_sent"


@pytest.mark.parametrize("rss,busy,trim", [(200, 0, False), (440, 2, False), (420, 0, True)])
def test_memory_maintenance_avoids_live_lookups(monkeypatch, rss, busy, trim):
    called = []
    monkeypatch.setattr(queue, "worker_counts", lambda: (busy, 7))
    monkeypatch.setattr(memory_monitor, "_rss_mib", lambda: rss)
    monkeypatch.setattr(memory_monitor, "_trim_idle_heap", lambda: called.append(True))
    memory_monitor._sample()
    assert bool(called) == trim


def test_ocr_caps_huge_pages_and_releases_native_buffers_on_error():
    closed = []
    def render(scale):
        assert 0 < scale < 0.1
        def fail(*args, **kwargs):
            raise ValueError("synthetic image error")
        image = SimpleNamespace(close=lambda: closed.append("image"), save=fail)
        return SimpleNamespace(close=lambda: closed.append("bitmap"), to_pil=lambda: image)
    page = SimpleNamespace(get_size=lambda: (50000, 50000), render=render)
    with pytest.raises(ValueError, match="synthetic image"):
        resume_extraction._page_png(page, 3)
    assert closed == ["image", "bitmap"]

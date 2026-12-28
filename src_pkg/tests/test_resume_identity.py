"""Exercise the capture, storage, download and both ATS worker boundaries offline."""
import base64
import hashlib
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen.canvas import Canvas

import api
from sourcing import (
    ceipal_delivery, config, contact_access, healthboard_auth, nexus_delivery,
    quick_sourcer_client, resume_enrichment, resume_identity, store,
)

OWNER = "recruiter-1"


def pdf(name="Anna Reed", city="Boston, MA", company="Meridian Ridge Hospital"):
    stream = BytesIO()
    canvas = Canvas(stream)
    for index, line in enumerate((name, city, "Registered Nurse", "Work Experience",
                                  "Registered Nurse", company, "Albany, NY", "May 2020 to Present")):
        canvas.drawString(60, 740 - index * 24, line)
    canvas.save()
    return stream.getvalue()


def project(c):
    return dict(c, contacts_trusted=True, emails=[f"user{c['id']}@example.test"],
                phones=["(404) 555-0199"],
                phone_contacts=[{"value": "(404) 555-0199", "kind": "mobile"}])


@pytest.fixture
def sent(monkeypatch):
    store.reset()
    calls = []
    monkeypatch.setattr(contact_access, "project_candidate", project)
    monkeypatch.setattr(config, "NEXUS_SYNC_ENABLED", True)
    monkeypatch.setattr(nexus_delivery, "enabled_for", lambda user: True)
    monkeypatch.setattr(nexus_delivery.license_discovery, "discover_with_diagnostics",
                        lambda c: ([], {}))
    monkeypatch.setattr(healthboard_auth, "organization_ats_configuration", lambda *a: {})

    def nexus(payload, resume_pdf, *, before_write, **kwargs):
        before_write("candidate_creation")
        calls.append(("nexus", resume_pdf, payload["resume"]["checksum_sha256"]))
        return {"action": "candidate_created", "nexus_candidate_id": 1234}

    def halo(*, user_id, candidate):
        assert user_id == OWNER
        calls.append(("ceipal", base64.b64decode(candidate["resume_content_base64"]),
                      candidate["resume_sha256"]))
        return {"state": "uploaded_to_ceipal", "applicant_id": "1234", "resume_submitted": True}

    monkeypatch.setattr(nexus_delivery.nexus_sync, "process_delivery", nexus)
    monkeypatch.setattr(healthboard_auth, "medhunt_ceipal_candidate", halo)
    return calls


def candidate(destination, name="Anna Reed", source_id="a", city="Boston, MA"):
    cid = store.add_candidate(name, city, source="indeed", source_id=source_id,
                              notes="Employer: Meridian Ridge Hospital")
    set_api_record(cid, name)
    store.set_candidate_ats_route(cid, OWNER, destination, {
        "nexus_classification": {"offering": "Nursing", "profession": "RN", "specialty": "ICU"},
    })
    return cid


def set_api_record(cid, name):
    quick_sourcer_client.apply_to_candidate(cid, {
        "status": "found", "name": name, "emails": [f"user{cid}@example.test"],
        "current_address": {"city": "Seattle", "state": "WA"},
    })


def batch(ids, destination, owner=OWNER):
    store.enqueue_contact_lookup_jobs("batch-1", ids, requested_by=owner,
                                     delivery_target=destination, job_source="experimental_extension",
                                     bypass_user_limit=True)
    for job in store.claim_contact_lookup_jobs(len(ids)):
        store.finish_contact_lookup_job(job["id"], "succeeded", {"status": "found"})


def rejected(cid, data, **kw):
    with pytest.raises(HTTPException) as error:
        api._store_resume_pdf(cid, "anna.pdf", data, OWNER, **kw)
    assert error.value.status_code == 409


def check_delivery(dest, cid, sent):
    if dest == "nexus":
        assert nexus_delivery.process_once()["status"] == "succeeded"
    else:
        assert ceipal_delivery.process_once()["status"] == "uploaded"
    assert len(sent) == 1
    target, data, digest = sent[0]
    assert target == dest
    assert hashlib.sha256(data).hexdigest() == digest
    pages = PdfReader(BytesIO(data)).pages
    assert len(pages) == 2
    assert f"user{cid}@example.test" in pages[0].extract_text()
    assert all("Anna Reed" in page.extract_text() for page in pages)
    assert not any("Linda Cooper" in page.extract_text() for page in pages)


@pytest.mark.parametrize("dest", ["nexus", "ceipal"])
@pytest.mark.parametrize("recover", [False, True])
def test_correct_contact_and_source_pages(sent, dest, recover):
    cid = candidate(dest)
    if recover:
        wrong = candidate(dest, "Linda Cooper", "b", "Chicago, IL")
        batch([wrong, cid], dest)
        bad, embedded = resume_enrichment.add_contact_sheet(pdf(), project(store.get_candidate(wrong)))
        assert embedded
        rejected(wrong, bad)
        assert not store.list_resumes(wrong)
    else:
        api._store_resume_pdf(cid, "anna.pdf", pdf(), OWNER)
    saved, = store.eligible_resumes(cid)
    assert api.get_resume(cid, saved["id"]).status_code == 200
    check_delivery(dest, cid, sent)


@pytest.mark.parametrize("dest", ["nexus", "ceipal"])
def test_legacy_mismatch_never_downloaded_or_sent(sent, dest):
    cid = candidate(dest, "Linda Cooper", "b", "Chicago, IL")
    person = store.get_candidate(cid)
    data = pdf()
    _, parsed = resume_identity.original(data, person)
    legacy, _ = resume_enrichment.add_contact_sheet(data, project(person))
    old = store.attach_resume(cid, "old.pdf", legacy, extraction=parsed,
                              queue_nexus=dest == "nexus", requested_by=OWNER)
    assert not store.eligible_resumes(cid)
    assert not store.nexus_delivery_summary([cid])["items"][0]["resume_saved"]
    with pytest.raises(HTTPException) as error:
        api.get_resume(cid, old["id"])
    assert error.value.status_code == 409
    if dest == "ceipal":
        store.enqueue_ceipal_delivery(cid, old["id"], OWNER)
        assert ceipal_delivery.process_once()["status"] == "failed"
    else:
        assert nexus_delivery.process_once()["status"] == "review"
    assert not sent


@pytest.mark.parametrize("case", ["different_recruiter", "missing_api", "duplicate",
                                  "existing", "different_route"])
def test_never_guess_a_replacement(sent, case):
    wrong = candidate("nexus", "Linda Cooper", "b", "Chicago, IL")
    dest = "ceipal" if case == "different_route" else "nexus"
    cid = candidate(dest)
    ids = [wrong, cid]
    if case == "duplicate":
        ids.append(candidate("nexus", source_id="c"))
    batch(ids, "nexus", "another" if case == "different_recruiter" else OWNER)
    if case == "existing":
        store.attach_resume(cid, "prior.pdf", pdf())
    if case == "missing_api":
        store.update_candidate(cid, verification={})
    rejected(wrong, pdf())
    assert sum(len(store.list_resumes(i)) for i in ids) == int(case == "existing")
    assert not nexus_delivery.process_once() and not ceipal_delivery.process_once()
    assert not sent


def test_bad_capture_cannot_modify_profile_or_use_generated_page_as_proof(sent):
    cid = candidate("ceipal")
    person = store.get_candidate(cid)
    profile = api.ProfileImportIn(source="indeed", name="Anna Reed", location="Boston, MA",
                                  source_id="a", notes="Wrong notes")
    rejected(cid, pdf("Linda Cooper"), profile=profile)
    assert store.get_candidate(cid)["notes"] == person["notes"]
    rejected(cid, b"%PDF-broken")
    blank = PdfWriter()
    blank.add_blank_page(width=612, height=792)
    output = BytesIO()
    blank.write(output)
    rejected(cid, output.getvalue())
    inner, _ = resume_enrichment.add_contact_sheet(pdf("Linda Cooper"), project(person))
    nested, _ = resume_enrichment.add_contact_sheet(inner, project(person))
    rejected(cid, nested)
    assert not store.list_resumes(cid)
    assert not store.get_ceipal_delivery(cid, OWNER)


def test_work_city_does_not_conflict_with_home(sent):
    cid = candidate("ceipal")
    api._store_resume_pdf(cid, "anna.pdf", pdf(city=""), OWNER)
    check_delivery("ceipal", cid, sent)


@pytest.mark.parametrize("dest", ["nexus", "ceipal"])
@pytest.mark.parametrize("recover", [False, True])
def test_location_and_history_do_not_gate_matching_names(sent, dest, recover):
    cid = candidate(dest)
    data = pdf(city="Denver, CO", company="Other Company")
    if recover:
        wrong = candidate(dest, "Linda Cooper", "b", "Denver, CO")
        batch([wrong, cid], dest)
        rejected(wrong, data)
        assert not store.list_resumes(wrong)
    else:
        api._store_resume_pdf(cid, "anna.pdf", data, OWNER)
    saved, = store.eligible_resumes(cid)
    parsed = store.get_resume_extraction(saved["id"], cid)["extraction"]
    assert "location" in parsed["conflicts"]
    assert "city" not in parsed["accepted"]
    assert store.get_candidate(cid)["location"] == "Boston, MA"
    assert api.get_resume(cid, saved["id"]).status_code == 200
    check_delivery(dest, cid, sent)


@pytest.mark.parametrize("name", ["Linda Cooper", "Anna Jane Reed", "", "Unknown"])
def test_api_name_does_not_decide_pdf_identity(sent, name):
    cid = candidate("ceipal")
    set_api_record(cid, name)
    original = pdf("Anna Rose Reed")
    saved = api._store_resume_pdf(cid, "anna.pdf", original, OWNER)
    assert saved["contact_sheet_embedded"]
    assert ceipal_delivery.process_once()["status"] == "uploaded"
    for data in (api.get_resume(cid, saved["id"]).body, sent[0][1]):
        cover, body = PdfReader(BytesIO(data)).pages
        assert "Anna Reed" in cover.extract_text()
        assert f"user{cid}@example.test" in cover.extract_text()
        assert "Anna Rose Reed" in body.extract_text()


@pytest.mark.parametrize("dest", ["nexus", "ceipal"])
def test_changed_api_name_does_not_block_download_or_queued_upload(sent, dest):
    cid = candidate(dest)
    saved = api._store_resume_pdf(cid, "anna.pdf", pdf(), OWNER)
    set_api_record(cid, "Linda Cooper")
    assert store.eligible_resumes(cid)
    assert api.get_resume(cid, saved["id"]).status_code == 200
    check_delivery(dest, cid, sent)


def test_browser_capture_preserves_source_id_and_tenant_nexus_queue(sent, monkeypatch):
    monkeypatch.setattr(config, "NEXUS_SYNC_ENABLED", False)
    monkeypatch.setattr(nexus_delivery, "worker_enabled", lambda: True)
    cid = candidate("nexus", source_id="")
    profile = api.ProfileImportIn(source="indeed", name="Anna Reed", location="Boston, MA",
                                  source_id="browser-123")
    saved = api._store_resume_pdf(cid, "anna.pdf", pdf(), OWNER, profile=profile)
    assert store.get_candidate(cid)["source_id"] == "browser-123"
    assert store.get_nexus_delivery_for_resume(saved["id"])["status"] == "pending"
    check_delivery("nexus", cid, sent)


def test_wrong_profile_identifiers_and_middle_names_are_rejected(sent):
    cid = candidate("ceipal", name="Anna Rose Reed")
    for name, identifier in [("Anna R Reed", "wrong"), ("Anna Jane Reed", "a")]:
        profile = api.ProfileImportIn(source="indeed", name=name, location="Boston, MA",
                                      source_id=identifier)
        rejected(cid, pdf("Anna Rose Reed"), profile=profile)
    rejected(cid, pdf("Anna Jane Reed"))
    assert not store.list_resumes(cid)
    assert not store.get_ceipal_delivery(cid, OWNER)


def test_replaced_object_and_changed_identity_rejected(sent):
    cid = candidate("ceipal")
    saved = api._store_resume_pdf(cid, "anna.pdf", pdf(), OWNER)
    row = store.get_resume(cid, saved["id"])
    parsed = store.get_resume_extraction(saved["id"], cid)["extraction"]
    with pytest.raises(resume_identity.IdentityHold, match="checksum"):
        resume_identity.verify_stored(pdf("Linda Cooper"), store.get_candidate(cid), row, parsed)
    store.update_candidate(cid, name="Linda Cooper")
    assert ceipal_delivery.process_once()["status"] == "failed"
    assert not sent


def test_two_swapped_captures_route_independently_and_retries_do_not_duplicate(sent):
    a = candidate("ceipal")
    b = candidate("ceipal", "Linda Cooper", "b", "Chicago, IL")
    batch([a, b], "ceipal")
    first = pdf("Linda Cooper", "Chicago, IL")
    rejected(a, first)
    rejected(b, pdf())
    rejected(a, first)
    for cid in (a, b):
        saved, = store.list_resumes(cid)
        row = store.get_resume_extraction(saved["id"], cid)
        assert row["extraction"]["recovered_from_candidate_id"] == (b if cid == a else a)
        assert ceipal_delivery.process_once()["status"] == "uploaded"
    assert not ceipal_delivery.process_once()
    assert len(sent) == 2
    for (_, data, _), cid in zip(sent, (b, a)):
        pages = PdfReader(BytesIO(data)).pages
        assert f"user{cid}@example.test" in pages[0].extract_text()
        assert store.get_candidate(cid)["name"] in pages[1].extract_text()


def test_recovery_cannot_use_untrusted_contacts(sent, monkeypatch):
    a = candidate("nexus")
    b = candidate("nexus", "Linda Cooper", "b", "Chicago, IL")
    batch([a, b], "nexus")
    monkeypatch.setattr(contact_access, "project_candidate", lambda c: dict(c, contacts_trusted=False))
    rejected(b, pdf())
    assert not store.list_resumes(a) and not store.list_resumes(b)
    assert not sent


@pytest.mark.parametrize("dest", ["nexus", "ceipal"])
def test_original_no_public_link_or_ats(sent, monkeypatch, dest):
    cid = candidate(dest)
    set_api_record(cid, "Other Person")
    marked, _ = resume_enrichment.add_contact_sheet(pdf(city="202-555-0181"), project(store.get_candidate(cid)))
    monkeypatch.setattr(api.storage, "enabled", lambda: True)
    monkeypatch.setattr(api.storage, "upload_resume", lambda *a: pytest.fail("published original"))
    saved = api._store_resume_pdf(cid, "profile.pdf", marked, OWNER)
    duplicate = api._store_resume_pdf(cid, "profile.pdf", marked, OWNER)
    assert duplicate["id"] == saved["id"]
    assert len(store.list_resumes(cid)) == 1 and not store.eligible_resumes(cid)
    item, = store.eligible_resumes(cid, include_originals=True)
    assert item["contact_review_required"] and not item["contact_sheet_embedded"]
    assert not item["public_url"] and item["storage_provider"] == "database"
    assert not nexus_delivery.queue_latest_resume_if_ready(cid, OWNER)
    assert not nexus_delivery.process_once() and not ceipal_delivery.process_once()
    page, = PdfReader(BytesIO(api.get_resume(cid, saved["id"]).body)).pages
    assert "Anna Reed" in page.extract_text() and "example.test" not in page.extract_text()
    assert not sent


@pytest.mark.parametrize("dest", ["nexus", "ceipal"])
@pytest.mark.parametrize("channel", ["phone", "email"])
def test_alias_allows_only_corroborated_contacts(sent, monkeypatch, dest, channel):
    cid = candidate(dest)
    set_api_record(cid, "Different Surname")
    email = f"user{cid}@example.test"
    phone = "(404) 555-0199"
    matched, other = (phone, email) if channel == "phone" else (email, phone)
    captured = []
    if dest == "ceipal":
        send = healthboard_auth.medhunt_ceipal_candidate
        def forward(**kwargs):
            captured.append(kwargs["candidate"])
            return send(**kwargs)
        monkeypatch.setattr(healthboard_auth, "medhunt_ceipal_candidate", forward)
    else:
        send = nexus_delivery.nexus_sync.process_delivery
        def forward(payload, *args, **kwargs):
            captured.append(payload["candidate"])
            return send(payload, *args, **kwargs)
        monkeypatch.setattr(nexus_delivery.nexus_sync, "process_delivery", forward)
    saved = api._store_resume_pdf(cid, "anna.pdf", pdf(city=matched), OWNER)
    assert saved["contact_sheet_embedded"]
    assert api._public_resume(store.eligible_resumes(cid)[0])["contact_sheet_embedded"]
    worker = ceipal_delivery if dest == "ceipal" else nexus_delivery
    assert worker.process_once()["status"] in {"uploaded", "succeeded"}
    assert captured[0]["phones"] == ([phone] if channel == "phone" else [])
    assert captured[0]["emails"] == ([email] if channel == "email" else [])
    assert not captured[0].get("wireless_phones") or channel == "phone"
    for body in (api.get_resume(cid, saved["id"]).body, sent[0][1]):
        cover, original = PdfReader(BytesIO(body)).pages
        assert matched in cover.extract_text() and other not in cover.extract_text()
        assert "Anna Reed" in original.extract_text()


@pytest.mark.parametrize("dest", ["nexus", "ceipal"])
def test_stale_corroboration_does_not_authorize_new_contacts(sent, monkeypatch, dest):
    cid = candidate(dest)
    set_api_record(cid, "Other Person")
    saved = api._store_resume_pdf(cid, "anna.pdf", pdf(city=f"user{cid}@example.test"), OWNER)
    assert saved["contact_sheet_embedded"]
    monkeypatch.setattr(contact_access, "project_candidate",
                        lambda c: dict(project(c), emails=["replacement@example.test"]))
    worker = ceipal_delivery if dest == "ceipal" else nexus_delivery
    assert worker.process_once()["status"] in {"review", "failed"}
    assert not sent
    assert len(PdfReader(BytesIO(api.get_resume(cid, saved["id"]).body)).pages) == 1


@pytest.mark.parametrize("header", ["Reed, Anna", "anna reed", "Anna Reed  (404) 555-0199"])
def test_formatted_header_without_candidate_guessing(sent, header):
    cid = candidate("nexus")
    result = api._store_resume_pdf(cid, "anna.pdf", pdf(header), OWNER)
    assert result["contact_sheet_embedded"]
    rejected(cid, pdf("Cooper, Linda"))


def test_reference_email_is_not_corroboration(sent):
    cid = candidate("ceipal")
    set_api_record(cid, "Other Person")
    saved = api._store_resume_pdf(cid, "anna.pdf", pdf(city="202-555-0181", company=f"user{cid}@example.test"), OWNER)
    assert saved["contact_review_required"] and not sent


def test_legacy_cover_flag_available_to_unmodified_57(sent):
    cid = candidate("ceipal")
    original, parsed = resume_identity.original(pdf(), store.get_candidate(cid))
    data, _ = resume_enrichment.add_contact_sheet(original, project(store.get_candidate(cid)))
    store.attach_resume(cid, "anna - enriched.pdf", data, extraction=parsed)
    assert api._public_resume(store.eligible_resumes(cid)[0])["contact_sheet_embedded"]


def test_pdf_font_splits_do_not_relax_other_identity_checks(sent):
    cid = candidate("ceipal")
    saved = api._store_resume_pdf(cid, "split.pdf", pdf("An na Re ed"), OWNER)
    assert saved["contact_sheet_embedded"]
    assert ceipal_delivery.process_once()["status"] == "uploaded"
    assert not resume_identity.pdf_name_matches("Anna Reed", "Ann Aree D")
    assert not resume_identity.pdf_name_matches("Anna Reed", "An na Re ad")
    assert not resume_identity.pdf_name_matches("Anna Reed", "An na Re ed Jr")
    assert not resume_identity.names_match("Anna Reed", "An na Re ed")


def test_ocr_retries_only_unidentified_first_page(sent, monkeypatch):
    extract = resume_identity.resume_extraction
    monkeypatch.setattr(config, "RESUME_OCR_ENABLED", True)
    monkeypatch.setattr(config, "RESUME_OCR_MIN_PAGE_CHARS", 2)
    monkeypatch.setattr(extract, "_text_pages", lambda _: ["Summary\n" + "z" * 200, "Linda Cooper"])
    attempted = []
    def retry(data, indexes):
        attempted.append(indexes)
        return {0: "Anna Reed\nRegistered Nurse"}
    monkeypatch.setattr(extract, "_ocr_pages", retry)
    cid = candidate("nexus")
    result = api._store_resume_pdf(cid, "anna.pdf", pdf(), OWNER)
    assert result["contact_sheet_embedded"]
    assert attempted == [[0]]


def test_existing_verified_file_goes_to_ceipal_without_recapture(sent):
    cid = candidate("ceipal")
    original, parsed = resume_identity.original(pdf(), store.get_candidate(cid))
    data, _ = resume_enrichment.add_contact_sheet(original, project(store.get_candidate(cid)))
    store.attach_resume(cid, "anna - enriched.pdf", data, extraction=parsed)
    actor = {"sub": OWNER, "delivery_targets": {"ceipal": True}}
    result = {"status": "found", "resume_required": True}
    api._route_enriched_lookup(cid, result, actor)
    check_delivery("ceipal", cid, sent)
    api._route_enriched_lookup(cid, result, actor)
    assert not ceipal_delivery.process_once() and len(sent) == 1


def test_matching_name_does_not_override_conflicting_phone(sent):
    cid = candidate("nexus")
    saved = api._store_resume_pdf(cid, "anna.pdf", pdf(city="202-555-0181"), OWNER)
    assert saved["contact_review_required"]
    assert not nexus_delivery.process_once() and not sent


@pytest.mark.parametrize("dest", ["nexus", "ceipal"])
@pytest.mark.parametrize("profile_present", [True, False])
def test_missing_pdf_name_keeps_requested_profile_and_upload(sent, dest, profile_present):
    cid = candidate(dest, source_id="" if profile_present else "a")
    set_api_record(cid, "Completely Different")
    profile = (api.ProfileImportIn(source="indeed", name="Anna Reed", source_id="a",
                                   location="Denver, CO") if profile_present else None)
    raw = pdf("Work Experience")
    actor = {"sub": OWNER, "delivery_targets": {dest: True}}
    response = api.attach_captured_resume(
        cid, api.ResumeCaptureIn(content_base64=base64.b64encode(raw).decode(), profile=profile),
        SimpleNamespace(state=SimpleNamespace(user=actor)),
    )
    assert response["attached"] and response["candidate"]["emails"] == [f"user{cid}@example.test"]
    saved = response["resume"]
    row, = store.eligible_resumes(cid)
    assert row["id"] == saved["id"] and row["contact_sheet_embedded"]
    info = store.get_resume_extraction(row["id"], cid)["extraction"]
    assert info["name_unconfirmed"] and info["capture_binding"]["source_id"] == "a"
    worker = nexus_delivery if dest == "nexus" else ceipal_delivery
    assert worker.process_once()["status"] in ("succeeded", "uploaded")
    for data in (api.get_resume(cid, row["id"]).body, sent[0][1]):
        cover, original = PdfReader(BytesIO(data)).pages
        assert "Anna Reed" in cover.extract_text()
        assert "Completely Different" not in cover.extract_text()
        assert f"user{cid}@example.test" in cover.extract_text()
        assert "Work Experience" in original.extract_text()
    store.update_candidate(cid, name="Other Person")
    assert not store.eligible_resumes(cid)
    with pytest.raises(HTTPException):
        api.get_resume(cid, row["id"])


def test_no_name_cannot_reuse_same_batch_pdf_or_foreign_cover(sent):
    a = candidate("ceipal")
    b = candidate("ceipal", "Linda Cooper", "b", "Chicago, IL")
    batch([a, b], "ceipal")
    raw = pdf("Work Experience")
    saved = api._store_resume_pdf(a, "test.pdf", raw, OWNER)
    rejected(b, raw)
    store.enqueue_contact_lookup_jobs("another-run", [b], requested_by=OWNER,
                                      delivery_target="ceipal", job_source="experimental_extension",
                                      bypass_user_limit=True)
    rejected(b, raw)
    rejected(b, api.get_resume(a, saved["id"]).body)
    assert not store.list_resumes(b)
    assert ceipal_delivery.process_once()["status"] == "uploaded"
    assert not ceipal_delivery.process_once()


@pytest.mark.parametrize("dest", ["nexus", "ceipal"])
def test_batch_swap_uses_indeed_name_even_if_api_points_to_other_peer(sent, dest):
    a = candidate(dest)
    b = candidate(dest, "Linda Cooper", "b", "Chicago, IL")
    batch([a, b], dest)
    set_api_record(a, "Linda Cooper")
    rejected(b, pdf())
    assert not store.list_resumes(b)
    check_delivery(dest, a, sent)


def test_low_confidence_peer_name_never_reassigns_or_sends(sent, monkeypatch):
    a = candidate("nexus")
    b = candidate("nexus", "Linda Cooper", "b")
    batch([a, b], "nexus")
    monkeypatch.setattr(resume_identity.resume_extraction, "extract", lambda *args, **kw: {
        "status": "extracted", "fields": {"full_name": "Linda Cooper"},
        "confidence": {"full_name": 0.55},
    })
    rejected(a, pdf("Linda Cooper"))
    assert not store.list_resumes(a) and not store.list_resumes(b)
    assert not nexus_delivery.process_once() and not sent


def test_historical_nameless_files_are_not_automatically_released(sent):
    cid = candidate("ceipal")
    data = pdf("Work Experience")
    _, parsed = resume_identity.original(data, store.get_candidate(cid))
    saved = store.attach_resume(cid, "old.pdf", data, extraction=parsed)
    assert not store.eligible_resumes(cid)
    with pytest.raises(HTTPException) as exc:
        api.get_resume(cid, saved["id"])
    assert exc.value.status_code == 409
    assert not ceipal_delivery.process_once() and not sent

import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from shutil import which
from threading import Event
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from pypdf.generic import RectangleObject

from paper_library import api
from paper_library.migration import (
    MendeleyError, OAuthSession, build_preview, convert_annotation, verify_attachment,
)
from paper_library.store import commit_id, new_id, operation, stable_id
from test_pdfs import signed_pdf
from verify_latex_collection import collection_bibliography


WRITE = {"X-Paper-Library": "1"}
MIGRATION = "/api/v1/migration"


def write_pdf(path, title):
    writer = PdfWriter()
    page = writer.add_blank_page(450, 600)
    page.cropbox = RectangleObject((20, 30, 400, 510))
    page.rotate(90)
    writer.add_metadata({"/Title": title})
    writer.write(path)
    return path


def position(x1, y1, x2, y2, page=1):
    return {"page": page, "top_left": {"x": x1, "y": y1}, "bottom_right": {"x": x2, "y": y2}}


def test_preview_joins_exact_attachments_and_reports_doi_candidates(tmp_path):
    exact = write_pdf(tmp_path / "exact.pdf", "Exact file")
    candidate = write_pdf(tmp_path / "candidate.pdf", "Possible alternative")
    digest = hashlib.sha1(exact.read_bytes(), usedforsecurity=False).hexdigest()
    file_id = "5bb5dff2-6d3a-4493-9e41-d63910266637"
    snapshot = {
        "documents": [
            {"id": "article-a", "title": "Article A", "source": "Journal", "citation_key": "MyKey",
             "authors": [{"first_name": "A.", "last_name": "Ábel"}], "year": 2024,
             "starred": True, "read": False},
            {"id": "article-b", "title": "Article B", "identifiers": {"doi": "10.1234/Example"}},
            {"id": "metadata-only", "title": "Metadata only"},
        ],
        "files": [
            {"id": file_id, "document_id": "article-a", "mime_type": "application/pdf",
             "filehash": digest, "size": exact.stat().st_size},
            {"id": "file-b", "document_id": "article-b", "mime_type": "application/pdf",
             "filehash": "1" * 40},
        ],
        "folders": [{"id": "parent", "name": "Parent"},
                    {"id": "child", "name": "Child", "parent_id": "parent"}],
        "memberships": {"parent": ["article-a"], "child": ["article-a", "article-b"]},
        "annotations": [
            {"id": "highlight", "document_id": "article-a", "filehash": digest, "type": "highlight",
             "positions": [position(35, 90, 78, 70), position(35, 65, 78, 45)]},
            {"id": "note", "document_id": "article-a", "filehash": digest, "type": "sticky_note",
             "positions": [position(390, 495, 390, 495)], "text": "Remember",
             "color": {"r": 250, "g": 180, "b": 0}},
            {"id": "file-id-is-not-a-hash", "document_id": "article-a", "filehash": file_id,
             "positions": [position(90, 195, 90, 195)], "text": "Review this source note"},
            {"id": "underline", "document_id": "article-a", "filehash": digest, "type": "underline",
             "positions": [position(35, 110, 78, 100)], "text": "Keep underlined"},
            {"id": "wrong-file", "document_id": "article-b", "filehash": digest,
             "positions": [position(35, 90, 78, 70)]},
        ],
    }
    preview = build_preview(
        snapshot, tmp_path,
        lambda path: {"metadata": {"doi": "https://doi.org/10.1234/example"}}
        if path == candidate else {},
    )
    first, second, metadata_only = preview["articles"]
    assert first["metadata"]["authors"] == ["Ábel, A."]
    assert first["metadata"]["citation_key"] == "MyKey"
    assert first["metadata"]["favorite"] is True and first["metadata"]["read"] is False
    assert first["collection_ids"] == ["parent", "child"]
    assert preview["collections"][1]["parent_id"] == "parent"
    assert metadata_only["attachments"] == []
    selected = first["attachments"][0]
    assert selected["match"] == "exact"
    assert verify_attachment(tmp_path, selected) == exact
    highlight, note = selected["annotations"]
    assert highlight["quads"] == [35, 90, 78, 90, 35, 70, 78, 70, 35, 65, 78, 65, 35, 45, 78, 45]
    assert note["rect"] == [382, 492, 400, 510]
    assert note["type"] == "note"
    assert note["text"] == "Remember"
    assert second["attachments"][0]["match"] == "doi"
    assert second["attachments"][0]["path"] is None
    assert second["attachments"][0]["candidates"][0]["path"] == str(candidate)
    assert second["attachments"][0]["annotations"] == []
    assert preview["unmatched_pdfs"] == [str(candidate)]
    assert any("wrong-file" in warning for warning in preview["warnings"])
    assert any("file-id-is-not-a-hash" in warning and "Review this source note" in warning
               for warning in preview["warnings"])
    assert any("annotation type underline" in warning and "Keep underlined" in warning
               for warning in preview["warnings"])
    write_pdf(exact, "Modified since preview")
    with pytest.raises(ValueError, match="changed since"):
        verify_attachment(tmp_path, selected)


def test_invalid_legacy_location_leaves_annotation_unmigrated(tmp_path):
    pdf = write_pdf(tmp_path / "sample.pdf", "Test")
    reader = PdfReader(pdf)
    for bad_position in (position(0, 100, 25, 50), position(30, 100, 40, 50, 2)):
        with pytest.raises(ValueError, match="outside"):
            convert_annotation({"id": "test", "positions": [bad_position]}, reader)
    with pytest.raises(ValueError, match="document-level note"):
        convert_annotation({"id": "doc-note", "type": "note", "text": "General note"}, reader)
    with pytest.raises(ValueError, match="zero-area"):
        convert_annotation({"id": "bad-highlight", "type": "highlight",
                            "positions": [position(35, 90, 35, 90)]}, reader)
    area, = convert_annotation({"id": "area", "type": "highlight_rectangle",
                                "positions": [position(35, 90, 78, 70)]}, reader)
    assert area["type"] == "highlight" and area["rect"] == [35, 70, 78, 90]


@pytest.mark.parametrize("bottom_right", [(78, 90), (35, 70), (78, 70)])
def test_sticky_note_must_have_a_point_position(tmp_path, bottom_right):
    pdf = write_pdf(tmp_path / "sample.pdf", "Sticky note fixture")
    with pytest.raises(ValueError, match="point"):
        convert_annotation({"id": "not-a-point", "type": "sticky_note",
                            "positions": [position(35, 90, *bottom_right)]}, PdfReader(pdf))


def test_exact_signed_pdf_imports_intact_without_claiming_its_note_is_eligible(tmp_path):
    openssl = which("openssl")
    if not openssl:
        pytest.skip("OpenSSL is needed for the signed PDF fixture")
    archive = tmp_path / "archive"
    archive.mkdir()
    original = signed_pdf(archive, openssl)
    content = original.read_bytes()
    filehash = hashlib.sha1(content, usedforsecurity=False).hexdigest()
    preview = build_preview({
        "documents": [{"id": "signed-paper", "title": "Signed reference"}],
        "files": [{"id": "signed-pdf", "document_id": "signed-paper", "filehash": filehash,
                   "mime_type": "application/pdf", "size": len(content)}],
        "annotations": [{"id": "legacy-note", "document_id": "signed-paper", "filehash": filehash,
                         "type": "sticky_note", "text": "A legacy note on the signature fixture",
                         "positions": [position(65, 75, 65, 75)]}],
    }, archive, None)
    article, = preview["articles"]
    attachment, = article["attachments"]
    assert attachment["match"] == "exact" and not attachment["annotations"]
    assert any("legacy-note" in warning and "signed" in warning for warning in preview["warnings"])

    library = api.create_app(tmp_path / "device", run_worker=False).state.library
    with closing(library.store.db):
        report = api.apply_mendeley(library, preview, {})
        assert report["errors"] == [] and report["articles"] == report["attachments"] == 1
        assert report["annotations"] == 0
        attached, = library.store.entities("attachment")
        assert library.projected_path(attached["id"]).read_bytes() == original.read_bytes() == content


def test_oauth_state_and_same_origin_pagination_are_enforced():
    requests = []

    def serve(request):
        requests.append(request)
        if request.url.path == "/oauth/token":
            assert request.method == "POST"
            assert request.headers["Authorization"].startswith("Basic ")
            assert parse_qs(request.content.decode())["code"] == ["returned-code"]
            return httpx.Response(200, json={"access_token": "fixture-token", "expires_in": 3600})
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer fixture-token"
        return httpx.Response(200, json=[{"id": "a"}], headers={
            "Link": "<https://unrelated.example/documents?marker=x>; rel=\"next\"",
        })

    session = OAuthSession("client", "secret", "http://127.0.0.1:8765/oauth/callback",
                           transport=httpx.MockTransport(serve))
    parameters = parse_qs(urlsplit(session.authorization_url()).query)
    assert parameters["scope"] == ["all"]
    assert "secret" not in parameters
    with pytest.raises(MendeleyError, match="does not match"):
        session.authorize("returned-code", "wrong")
    assert requests == []
    session.authorize("returned-code", parameters["state"][0])
    with pytest.raises(MendeleyError, match="does not match"):
        session.authorize("returned-code", parameters["state"][0])
    with pytest.raises(MendeleyError, match="pagination link"):
        session.snapshot()
    assert [request.url.path for request in requests] == ["/oauth/token", "/documents"]
    session.disconnect()
    assert not session.connected
    with pytest.raises(MendeleyError, match="new Mendeley migration"):
        session.authorization_url()


def test_snapshot_fetches_all_pages_and_does_not_follow_redirects():
    def serve(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "fixture-token"})
        documents_page_one = request.url.path == "/documents" and "marker" not in request.url.params
        if documents_page_one:
            assert request.url.params["view"] == "all"
            return httpx.Response(200, json=[{"id": "a"}], headers={
                "Link": "<?view=all&marker=page-two>; rel=\"next\"",
            })
        responses = {
            "/documents": [{"id": "b"}], "/folders": [{"id": "f"}],
            "/folders/f/documents": [{"id": "a"}, {"id": "b"}],
            "/files": [{"id": "file", "document_id": "a"}],
            "/annotations": [],
        }
        return httpx.Response(200, json=responses[request.url.path])

    session = OAuthSession("client", "secret", "http://localhost:8765/oauth/callback",
                           transport=httpx.MockTransport(serve))
    state = parse_qs(urlsplit(session.authorization_url()).query)["state"][0]
    session.authorize("code", state)
    payload = session.snapshot()
    assert [document["id"] for document in payload["documents"]] == ["a", "b"]
    assert payload["memberships"] == {"f": ["a", "b"]}
    assert payload["files"][0]["id"] == "file"

    def redirect(request):
        return httpx.Response(302, headers={"Location": "https://unrelated.example/"})

    session._transport = httpx.MockTransport(redirect)
    with pytest.raises(MendeleyError, match="HTTP 302"):
        session.snapshot()


@pytest.mark.parametrize("scope", ["pilot", "full"])
def test_http_migration_restores_pilot_key_and_embeds_legacy_note(tmp_path, monkeypatch, scope):
    archive = tmp_path / "archive"
    archive.mkdir()
    pdf = write_pdf(archive / "pilot.pdf", "Pilot source")
    original = pdf.read_bytes()
    sha1 = hashlib.sha1(original, usedforsecurity=False).hexdigest()
    sha256 = hashlib.sha256(original).hexdigest()
    document_id = "pilot-article"
    article_id = stable_id("mendeley-document", document_id)
    collection_id = stable_id("mendeley-folder", "folder-a")
    app = api.create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    collection = {"mendeley_id": "folder-a", "name": "Collection", "parent_id": None}
    old_attachment = {"mendeley_file_id": "pilot-local-id", "match": "exact",
                      "path": str(pdf), "sha1": sha1, "sha256": sha256, "annotations": []}
    pilot = {"mendeley_id": document_id, "metadata": {"title": "Pilot title", "authors": ["Author, A."], "year": 2000},
             "collection_ids": ["folder-a"], "attachments": [old_attachment]}
    api.apply_mendeley(library, {"archive_root": str(archive), "articles": [pilot], "collections": [collection]}, {})
    unrelated = write_pdf(tmp_path / "unrelated.pdf", "Unrelated local object")
    library.store_file(unrelated)
    fallback = library.store.entity("article", article_id)["citation_key"]
    attachment_id = library.store.entities("attachment")[0]["id"]
    library.patch_article(article_id, {"title": "Edited title", "authors": ["Changed, A."], "year": 2001,
                                       "favorite": True})
    export = collection_bibliography(library, collection_id)
    assert fallback in export.read_text(encoding="utf-8")
    requests = []

    def serve(request):
        requests.append((request.method, request.url.path))
        if request.url.path == "/oauth/token":
            assert request.method == "POST"
            assert parse_qs(request.content.decode())["redirect_uri"] == [api.CALLBACK]
            return httpx.Response(200, json={"access_token": "fixture-token", "expires_in": 3600})
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer fixture-token"
        resources = {
            "/documents": [{"id": document_id, "title": "Provider title", "citation_key": "OriginalMendeleyKey",
                            "starred": False, "read": True}],
            "/folders": [{"id": "folder-a", "name": "Collection"}],
            "/folders/folder-a/documents": [{"id": document_id}],
            "/files": [{"id": "real-cloud-id", "document_id": document_id, "mime_type": "application/pdf",
                        "filehash": sha1, "size": len(original)}],
            "/annotations": [{"id": "cloud-note", "document_id": document_id, "filehash": sha1,
                              "positions": [position(90, 110, 90, 110)], "text": "Restored note"}],
        }
        if scope == "pilot":
            if request.url.path == f"/documents/{document_id}":
                assert request.url.params["view"] == "all"
                return httpx.Response(200, json=resources["/documents"][0])
            assert request.url.path in {"/files", "/annotations"}
            assert request.url.params["document_id"] == document_id
            if request.url.path == "/files" and "marker" not in request.url.params:
                return httpx.Response(200, json=[], headers={
                    "Link": f'<?document_id={document_id}&marker=page-two>; rel="next"',
                })
        return httpx.Response(200, json=resources[request.url.path])

    sessions = []

    def session(*args):
        instance = OAuthSession(*args, transport=httpx.MockTransport(serve))
        sessions.append(instance)
        return instance

    monkeypatch.setattr(api, "OAuthSession", session)
    with TestClient(app) as client:
        assert client.get(MIGRATION + "/status").json()["pilot_count"] == 1
        assert client.get(MIGRATION + "/status").json()["pilot_limit"] == 25

        def authorize_and_preview():
            response = client.post(MIGRATION + "/connect", headers=WRITE,
                                   json={"client_id": "fixture-app", "client_secret": "fixture-password"})
            assert response.status_code == 200
            query = parse_qs(urlsplit(response.json()["authorization_url"]).query)
            callback = client.get(MIGRATION + "/callback", params={"state": query["state"][0], "code": "fixture-code"})
            assert callback.status_code == 200
            assert client.get(MIGRATION + "/status").json()["connected"]
            body = {} if scope == "pilot" else {"scope": "full", "archive_root": str(archive)}
            response = client.post(MIGRATION + "/preview", headers=WRITE, json=body)
            assert response.status_code == 200
            return response.json()

        preview = authorize_and_preview()
        assert preview["scope"] == scope
        if scope == "pilot":
            assert preview["pilot_count"] == 1
            assert preview["collections"] == preview["unmatched_pdfs"] == []
        assert preview["citation_key_changes"] == [{
            "document_id": document_id, "title": "Provider title", "current": fallback,
            "proposed": "OriginalMendeleyKey", "action": "restore", "reason": "",
        }]
        assert client.get("/api/v1/library").json()["articles"][0]["citation_key"] == fallback
        stale = client.post(MIGRATION + "/apply", headers=WRITE, json={"preview_id": "stale"})
        assert stale.status_code == 409
        assert client.get("/api/v1/library").json()["articles"][0]["citation_key"] == fallback
        applied = client.post(MIGRATION + "/apply", headers=WRITE, json={"preview_id": preview["preview_id"]}).json()
        assert applied["citation_keys_restored"] == applied["annotations"] == 1
        assert applied["articles"] == applied["attachments"] == 0
        assert applied["errors"] == applied["warnings"] == []
        assert client.get(MIGRATION + "/status").json() == {"connected": False, "sign_in_pending": False,
                                                           "has_preview": False, "pilot_count": 1, "pilot_limit": 25,
                                                           "redirect_uri": api.CALLBACK}
        assert not sessions[0].connected
        with pytest.raises(MendeleyError, match="new Mendeley migration"):
            sessions[0].authorization_url()
        restored = client.get("/api/v1/library").json()["articles"][0]
        assert restored["title"] == "Edited title"
        assert restored["favorite"] is True and restored["read"] is True
        assert restored["attachments"][0]["id"] == attachment_id
        assert collection_id in library.memberships()
        assert "OriginalMendeleyKey," in export.read_text(encoding="utf-8")
        managed_pdf, = (tmp_path / "device" / "Papers").rglob("*.pdf")
        note, = PdfReader(managed_pdf).pages[0]["/Annots"]
        assert note.get_object()["/Contents"] == "Restored note"
        assert list(note.get_object()["/Rect"]) == [90, 110, 108, 128]
        assert pdf.read_bytes() == original

        annotations_url = f"/api/v1/attachments/{attachment_id}/annotations"
        original_annotations = client.get(annotations_url).raise_for_status().json()
        stored_note, = original_annotations["annotations"]
        annotation_id = stored_note["id"]
        assert annotation_id == stable_id("mendeley-annotation", f"{attachment_id}:cloud-note")
        assert stored_note["source_id"] == "cloud-note"
        edited = client.patch(
            annotations_url + f"/{annotation_id}", headers=WRITE,
            json=dict(stored_note, revision=original_annotations["revision"], text="Edited after migration",
                      source_id="request cannot change provenance"),
        ).raise_for_status().json()
        edited_note, = edited["annotations"]
        assert edited_note["source_id"] == "cloud-note"

        if scope == "pilot":
            stored_data = library.store.entity("annotation", annotation_id)["data"].copy()
            del stored_data["source_id"]
            library.store.commit([operation("annotation", annotation_id, "data", stored_data)])

        repeated_preview = authorize_and_preview()
        assert repeated_preview["citation_key_changes"] == []
        repeated = client.post(MIGRATION + "/apply", headers=WRITE,
                               json={"preview_id": repeated_preview["preview_id"]}).json()
        assert repeated["citation_keys_restored"] == repeated["annotations"] == 0
        resumed_note, = client.get(annotations_url).raise_for_status().json()["annotations"]
        assert resumed_note["id"] == annotation_id and resumed_note["source_id"] == "cloud-note"
        edited_pdf_note, = PdfReader(managed_pdf).pages[0]["/Annots"]
        assert edited_pdf_note.get_object()["/Contents"] == "Edited after migration"
        assert set(method for method, _ in requests) == {"GET", "POST"}
        if scope == "pilot":
            assert {path for method, path in requests if method == "GET"} == {
                f"/documents/{document_id}", "/files", "/annotations",
            }


def test_pilot_collection_apply_requires_preview_opt_in_and_preserves_local_edits(tmp_path):
    app = api.create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    store = library.store
    document = {"mendeley_id": "pilot", "metadata": {"title": "Pilot paper", "citation_key": "StablePilot"},
                "attachments": [], "collection_ids": []}
    parent = {"mendeley_id": "parent", "name": "Mendeley parent", "parent_id": None}
    child = {"mendeley_id": "child", "name": "Nested reading", "parent_id": "parent"}
    archive = {"archive_root": str(tmp_path)}
    article_id = stable_id("mendeley-document", "pilot")
    parent_id, child_id = (stable_id("mendeley-folder", value) for value in ("parent", "child"))
    with closing(store.db):
        api.apply_mendeley(library, {**archive, "articles": [document], "collections": [parent]}, {})
        library.set_collection(parent_id, "Local rename", None)
        preview = {**archive, "scope": "pilot", "articles": [dict(document, collection_ids=["child"])],
                   "collections": [parent, child]}
        before = store.commits()
        with pytest.raises(ValueError, match="Preview pilot collections"):
            api.apply_mendeley(library, preview, {})

        preview["include_collections"] = True
        with pytest.raises(ValueError, match="only update existing Mendeley papers"):
            api.apply_mendeley(library, {**preview, "articles": [dict(document, mendeley_id="outsider")]}, {})
        assert store.commits() == before

        report = api.apply_mendeley(library, preview, {})
        assert report["errors"] == [] and report["collections"] == 1 and report["articles"] == 0
        assert store.entity("collection", parent_id)["name"] == "Local rename"
        assert store.entity("collection", child_id)["parent_id"] == parent_id
        assert library.memberships() == {child_id: {article_id}}
        assert library.collection_contents(library.collections(), library.memberships())[parent_id] == {article_id}
        export = collection_bibliography(library, parent_id)
        assert "StablePilot," in export.read_text(encoding="utf-8")

        applied = store.commits()
        assert api.apply_mendeley(library, preview, {})["collections"] == 0
        assert store.commits() == applied
        library.member(child_id, article_id, False)
        removed = store.commits()
        assert api.apply_mendeley(library, preview, {})["collections"] == 0
        assert library.memberships() == {} and store.commits() == removed


@pytest.mark.parametrize("bad_response, expected", [
    ("next page without scope", "pagination left"),
    ("next page with different scope", "pagination left"),
    ("different document", "different document"),
    ("different file owner", "different pilot paper"),
])
def test_pilot_snapshot_rejects_responses_outside_record_scope(bad_response, expected):
    observed = []

    def serve(request):
        observed.append(str(request.url))
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "fixture-token"})
        if request.url.path == "/documents/pilot-record":
            return httpx.Response(200, json={"id": "unrelated" if bad_response == "different document" else "pilot-record"})
        if request.url.path == "/files" and request.url.params.get("document_id") == "pilot-record":
            if bad_response == "different file owner":
                return httpx.Response(200, json=[{"id": "foreign", "document_id": "unrelated"}])
            query = "document_id=unrelated&marker=next" if bad_response == "next page with different scope" else "marker=next"
            return httpx.Response(200, json=[], headers={"Link": f'<?{query}>; rel="next"'})
        pytest.fail(f"Unexpected pilot request {request.url}")

    session = OAuthSession("client", "secret", api.CALLBACK, transport=httpx.MockTransport(serve))
    state = parse_qs(urlsplit(session.authorization_url()).query)["state"][0]
    session.authorize("code", state)
    with pytest.raises(MendeleyError, match="between 1 and 25"):
        session.snapshot(document_ids=tuple(f"record-{i}" for i in range(26)))
    assert len(observed) == 1
    with pytest.raises(MendeleyError, match=expected):
        session.snapshot(document_ids=("pilot-record",))
    assert len(observed) == (2 if bad_response == "different document" else 3)


@pytest.mark.parametrize("use_archive", [False, True])
def test_pilot_rechecks_managed_bytes_before_embedding_legacy_note(tmp_path, use_archive):
    archive = tmp_path / "archive"
    archive.mkdir()
    source = write_pdf(archive / "paper.pdf", "Original attachment")
    original = source.read_bytes()
    sha1 = hashlib.sha1(original, usedforsecurity=False).hexdigest()
    sha256 = hashlib.sha256(original).hexdigest()
    snapshot = {
        "documents": [{"id": "pilot-paper", "title": "Pilot paper"}],
        "files": [{"id": "pilot-file", "document_id": "pilot-paper", "filehash": sha1}],
    }
    library = api.create_app(tmp_path / "device", run_worker=False).state.library
    with closing(library.store.db):
        assert not api.apply_mendeley(library, build_preview(snapshot, archive, None), {})["errors"]
        attachment, = library.store.entities("attachment")
        base = library.store.blob(sha256)
        projection = library.projected_path(attachment["id"])
        projected_bytes = projection.read_bytes()
        snapshot["annotations"] = [{"id": "legacy-note", "document_id": "pilot-paper", "filehash": sha1,
                                    "type": "sticky_note", "text": "Migrated note",
                                    "positions": [position(90, 110, 90, 110)]}]
        preview = (build_preview(snapshot, archive, None) if use_archive
                   else build_preview(snapshot, base.parent, None, archive_paths=(base,)))
        preview["scope"] = "pilot"
        matched, = preview["articles"][0]["attachments"]
        assert matched["match"] == "exact" and len(matched["annotations"]) == 1

        write_pdf(base, "Different attachment")
        altered = base.read_bytes()
        assert altered != original
        rejected = api.apply_mendeley(library, preview, {})
        assert rejected["annotations"] == 0 and len(rejected["errors"]) == 1
        assert "changed since the migration preview" in rejected["errors"][0]
        assert not library.store.entities("annotation")
        assert base.read_bytes() == altered
        assert source.read_bytes() == original
        assert projection.read_bytes() == projected_bytes

        base.write_bytes(original)
        retried = api.apply_mendeley(library, preview, {})
        assert not retried["errors"] and retried["annotations"] == 1
        repeated = api.apply_mendeley(library, preview, {})
        assert not repeated["errors"] and repeated["annotations"] == 0
        rendered = PdfReader(projection)
        assert rendered.metadata.title == "Original attachment"
        note, = rendered.pages[0]["/Annots"]
        assert note.get_object()["/Contents"] == "Migrated note"
        assert list(note.get_object()["/Rect"]) == [90, 110, 108, 128]


@pytest.mark.parametrize("match", ["exact", "doi"])
def test_migration_retry_preserves_main_and_supplement_roles(tmp_path, match):
    archive = tmp_path / "archive"
    archive.mkdir()
    primary = write_pdf(archive / "paper.pdf", "Original paper fixture")
    supplement = write_pdf(archive / "supplement.pdf", "Supplement fixture")
    original = primary.read_bytes()
    doi = "10.1234/paired-paper"
    remote = "paired-paper"
    paths = {"paper": primary, "appendix": supplement}
    files = [{"id": key, "document_id": remote, "file_name": path.name} for key, path in paths.items()]
    if match == "exact":
        for row in files:
            row["filehash"] = hashlib.sha1(paths[row["id"]].read_bytes(), usedforsecurity=False).hexdigest()
    snapshot = {
        "documents": [{"id": remote, "title": "Paired paper", "identifiers": {"doi": doi}}],
        "files": files,
    }
    preview = build_preview(snapshot, archive, lambda _: {"metadata": {"doi": doi}})
    attachments = preview["articles"][0]["attachments"]
    assert [attachment["match"] for attachment in attachments] == [match, match]
    selections = {}
    if match == "doi":
        assert all({candidate["path"] for candidate in row["candidates"]} == {str(primary), str(supplement)}
                   for row in attachments)
        selections = {"paper": str(primary), "appendix": str(supplement)}

    library = api.create_app(tmp_path / "device", run_worker=False).state.library
    article_id = stable_id("mendeley-document", remote)
    with closing(library.store.db):
        write_pdf(primary, "Changed after preview")
        partial = api.apply_mendeley(library, preview, selections)
        assert partial["articles"] == partial["attachments"] == len(partial["errors"]) == 1
        stored_supplement, = library.article(article_id)["attachments"]
        assert stored_supplement["name"] == "supplement.pdf" and stored_supplement["role"] == "supplement"
        assert "paper.pdf" in partial["errors"][0] and "changed since the migration preview" in partial["errors"][0]
        physical_supplement = library.projected_path(stored_supplement["id"])
        assert physical_supplement.read_bytes() == supplement.read_bytes()

        primary.write_bytes(original)
        resumed = api.apply_mendeley(library, preview, selections)
        assert not resumed["errors"] and resumed["attachments"] == 1 and resumed["articles"] == 0
        main, retained_supplement = library.article(article_id)["attachments"]
        assert main["name"] == "paper.pdf" and main["role"] == "main"
        assert library.projected_path(main["id"]).read_bytes() == original
        assert retained_supplement == stored_supplement
        assert library.projected_path(retained_supplement["id"]) == physical_supplement

        repeated = api.apply_mendeley(library, preview, selections)
        assert not repeated["errors"] and repeated["attachments"] == repeated["articles"] == 0
        assert library.article(article_id)["attachments"] == [main, retained_supplement]


def test_migration_keeps_exact_pdf_and_doi_selection_scoped_to_their_papers(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    exact = write_pdf(archive / "exact.pdf", "Exact paper bytes")
    suggested = write_pdf(archive / "suggested.pdf", "Suggested paper bytes")
    exact_sha1 = hashlib.sha1(exact.read_bytes(), usedforsecurity=False).hexdigest()
    doi = "10.1234/selection"
    snapshot = {
        "documents": [{"id": "first", "title": "Exact paper"},
                      {"id": "second", "title": "Suggested paper", "identifiers": {"doi": doi}}],
        "files": [{"id": "shared-id", "document_id": "first", "filehash": exact_sha1},
                  {"id": "shared-id", "document_id": "second"}],
        "annotations": [{"id": "first-note", "document_id": "first", "filehash": exact_sha1,
                         "type": "sticky_note", "positions": [position(90, 110, 90, 110)], "text": "First paper note"}],
    }
    preview = build_preview(snapshot, archive, lambda _: {"metadata": {"doi": doi}})
    first, second = preview["articles"]
    exact_row, = first["attachments"]
    suggested_row, = second["attachments"]
    assert exact_row["selection_id"] != suggested_row["selection_id"]
    library = api.create_app(tmp_path / "device", run_worker=False).state.library
    with closing(library.store.db):
        before = library.store.commits()
        with pytest.raises(ValueError, match="stale or ambiguous"):
            api.apply_mendeley(library, preview, {"shared-id": str(suggested)})
        with pytest.raises(ValueError, match="suggested PDF"):
            api.apply_mendeley(library, preview, {exact_row["selection_id"]: str(suggested)})
        assert library.store.commits() == before

        selections = {suggested_row["selection_id"]: str(suggested)}
        applied = api.apply_mendeley(library, preview, selections)
        assert applied["articles"] == applied["attachments"] == 2
        assert applied["annotations"] == 1 and not applied["errors"]
        first_pdf, = library.article(stable_id("mendeley-document", "first"))["attachments"]
        second_pdf, = library.article(stable_id("mendeley-document", "second"))["attachments"]
        assert first_pdf["base"] == hashlib.sha256(exact.read_bytes()).hexdigest()
        assert library.projected_path(second_pdf["id"]).read_bytes() == suggested.read_bytes()
        rendered = PdfReader(library.projected_path(first_pdf["id"]))
        note, = rendered.pages[0]["/Annots"]
        assert rendered.metadata.title == "Exact paper bytes"
        assert note.get_object()["/Contents"] == "First paper note"
        applied_changes = library.store.commits()
        rerun = api.apply_mendeley(library, preview, selections)
        assert rerun["attachments"] == rerun["annotations"] == 0 and not rerun["errors"]
        assert library.store.commits() == applied_changes


@pytest.mark.parametrize("reassign_during_apply", [False, True])
def test_migration_stops_a_note_when_the_exact_attachment_belongs_to_another_paper(
    tmp_path, monkeypatch, reassign_during_apply,
):
    archive = tmp_path / "archive"
    archive.mkdir()
    pdf = write_pdf(archive / "paper.pdf", "Unchanged attachment bytes")
    sha1 = hashlib.sha1(pdf.read_bytes(), usedforsecurity=False).hexdigest()
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    snapshot = {
        "documents": [{"id": "first", "title": "Original owner"}, {"id": "second", "title": "Other owner"}],
        "files": [{"id": "remote-file", "document_id": "first", "filehash": sha1}],
    }
    library = api.create_app(tmp_path / "device", run_worker=False).state.library
    store = library.store
    attachment_id = stable_id("mendeley-file", "first:remote-file")
    new_owner = stable_id("mendeley-document", "second")
    with closing(store.db):
        initial = api.apply_mendeley(library, build_preview(snapshot, archive, None), {})
        assert initial["attachments"] == 1 and not initial["errors"]
        managed = library.projected_path(attachment_id)
        snapshot["annotations"] = [
            {"id": "legacy-note", "document_id": "first", "filehash": sha1, "type": "sticky_note",
             "positions": [position(90, 110, 90, 110)], "text": "Original owner's note"},
        ]
        preview = build_preview(snapshot, archive, None)

        def reassign():
            store.commit([operation("attachment", attachment_id, "article", new_owner)])

        if reassign_during_apply:
            original_verify = api.verify_attachment
            verified, resume = Event(), Event()

            def wait_after_verification(root, candidate):
                result = original_verify(root, candidate)
                if result == store.blob(digest):
                    verified.set()
                    assert resume.wait(10)
                return result

            monkeypatch.setattr(api, "verify_attachment", wait_after_verification)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(api.apply_mendeley, library, preview, {})
                try:
                    assert verified.wait(10)
                    reassign()
                finally:
                    resume.set()
                result = pending.result(timeout=10)
        else:
            reassign()
            result = api.apply_mendeley(library, preview, {})

        assert result["attachments"] == result["annotations"] == 0
        assert any("no longer belongs to this paper" in error for error in result["errors"])
        assert store.entity("attachment", attachment_id)["article"] == new_owner
        assert not store.entities("annotation")
        assert managed.read_bytes() == pdf.read_bytes()


def test_migration_copy_does_not_replace_a_concurrently_linked_attachment(tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    archive.mkdir()
    pdf = write_pdf(archive / "paper.pdf", "Copy interrupted by an attachment change")
    sha1 = hashlib.sha1(pdf.read_bytes(), usedforsecurity=False).hexdigest()
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    snapshot = {
        "documents": [{"id": "first", "title": "Expected owner"}, {"id": "second", "title": "Other owner"}],
        "files": [{"id": "remote-file", "document_id": "first", "filehash": sha1}],
        "annotations": [{"id": "legacy-note", "document_id": "first", "filehash": sha1,
                         "type": "sticky_note", "positions": [position(90, 110, 90, 110)], "text": "First owner's note"}],
    }
    preview = build_preview(snapshot, archive, None)
    library = api.create_app(tmp_path / "device", run_worker=False).state.library
    store = library.store
    attachment_id = stable_id("mendeley-file", "first:remote-file")
    unrelated_owner = stable_id("mendeley-document", "second")
    original_copy = library.store_file
    copied, resume = Event(), Event()

    def wait_after_copy(path, expected):
        result = original_copy(path, expected)
        copied.set()
        assert resume.wait(10)
        return result

    with closing(store.db):
        # A concurrent local or sync operation already has both papers available to it.
        seed = build_preview({"documents": snapshot["documents"]}, archive, None)
        assert api.apply_mendeley(library, seed, {})["articles"] == 2
        monkeypatch.setattr(library, "store_file", wait_after_copy)
        with ThreadPoolExecutor(max_workers=1) as pool:
            applying = pool.submit(api.apply_mendeley, library, preview, {})
            try:
                assert copied.wait(10)
                store.commit([operation("attachment", attachment_id, key, value) for key, value in
                              {"article": unrelated_owner, "name": "existing.pdf", "base": digest, "role": "main"}.items()])
            finally:
                resume.set()
            report = applying.result(timeout=10)

        assert report["articles"] == report["attachments"] == report["annotations"] == 0
        assert any("no longer belongs to this paper" in error for error in report["errors"])
        attachment = store.entity("attachment", attachment_id)
        assert attachment["article"] == unrelated_owner and attachment["name"] == "existing.pdf"
        assert not store.entities("annotation")
        assert not list((store.root / "Papers").rglob("*.pdf"))


def test_citation_restore_keeps_edits_conflicts_and_duplicate_targets(tmp_path):
    library = api.create_app(tmp_path / "device", run_worker=False).state.library
    docs = [{"mendeley_id": item, "metadata": {"title": item}, "attachments": [], "collection_ids": ["folder"]}
            for item in ["edited", "conflict", "duplicate-1", "duplicate-2", "stale",
                         "case-local", "case-conflict", "restore"]]
    preview = {"archive_root": str(tmp_path), "articles": docs,
               "collections": [{"mendeley_id": "folder", "name": "Collection", "parent_id": None}]}
    api.apply_mendeley(library, preview, {})
    store = library.store
    ids = {doc["mendeley_id"]: stable_id("mendeley-document", doc["mendeley_id"]) for doc in docs}
    fallback = {key: store.entity("article", article)["citation_key"] for key, article in ids.items()}
    fork = sorted(store.heads)
    library.patch_article(ids["edited"], {"citation_key": "ManualKey"})
    library.patch_article(ids["conflict"], {"citation_key": "LocalKey"})
    incoming = {"library": store.library_id, "actor": new_id(), "seq": 1, "parents": fork,
                "ops": [operation("article", ids["conflict"], "citation_key", "ConcurrentKey")]}
    store.ingest(dict(incoming, id=commit_id(incoming)))
    keys = ["OriginalEdited", "OriginalConflict", "SameSourceKey", "samesourcekey", "OriginalStale",
            "manualkey", "ConcurrentKEY", "RestoredExactSpelling"]
    for doc, key in zip(docs, keys):
        doc["metadata"]["citation_key"] = key
    preview["citation_key_changes"] = api.mendeley_citation_key_changes(library, docs)
    assert [entry["action"] for entry in preview["citation_key_changes"]] == [
        "keep", "keep", "review", "review", "restore", "review", "review", "restore",
    ]
    assert [entry["proposed"] for entry in preview["citation_key_changes"]] == keys
    library.patch_article(ids["stale"], {"citation_key": "ChangedAfterPreview"})
    applied = api.apply_mendeley(library, preview, {})
    assert applied["citation_keys_restored"] == 1
    assert len(applied["warnings"]) == 7
    assert store.entity("article", ids["edited"])["citation_key"] == "ManualKey"
    assert store.entity("article", ids["stale"])["citation_key"] == "ChangedAfterPreview"
    collision_titles = ["duplicate-1", "duplicate-2", "case-local", "case-conflict"]
    assert all(store.entity("article", ids[doc])["citation_key"] == fallback[doc] for doc in collision_titles)
    assert store.entity("article", ids["restore"])["citation_key"] == "RestoredExactSpelling"
    assert "citation_key" in store.entity("article", ids["conflict"])["conflicts"]
    export = collection_bibliography(library, stable_id("mendeley-folder", "folder"))
    exported = export.read_text(encoding="utf-8")
    assert "samesourcekey" not in exported.casefold()
    assert "RestoredExactSpelling" in exported
    previous_export = export.read_bytes()
    # Preserve supplied keys for new documents, and keep the last valid export for review.
    new_docs = [{"mendeley_id": item, "metadata": {"title": item, "citation_key": key},
                 "attachments": [], "collection_ids": ["folder"]}
                for item, key in [("new-1", "ImportedSharedKey"), ("new-2", "importedsharedkey")]]
    new_preview = dict(preview, articles=new_docs, citation_key_changes=api.mendeley_citation_key_changes(library, new_docs))
    duplicate_import = api.apply_mendeley(library, new_preview, {})
    assert duplicate_import["articles"] == len(duplicate_import["warnings"]) == 2
    assert all(store.entity("article", stable_id("mendeley-document", doc["mendeley_id"]))["citation_key"]
               == doc["metadata"]["citation_key"] for doc in new_docs)
    assert export.read_bytes() == previous_export

"""Verify the Mendeley browser handoff against a synthetic provider and library."""

import argparse
import hashlib
from base64 import b64encode
from collections import Counter
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Text

from paper_library import api
from paper_library.migration import API_ORIGIN, OAuthSession
from verify_pdf_reader_browser import add_browser_options, isolated_app, write_text_pdf


MIGRATION = "/api/v1/migration"
DOCUMENT_ID = "fixture-pilot"
OTHER_DOCUMENT_ID = "fixture-other"
TITLE = "Mendeley migration fixture"
ORIGINAL_KEY = "ProviderOriginalKey"
NOTE = "Restored fixture note"
CLIENT_ID = "1001"
CLIENT_SECRET = "fixture-application-secret"
ACCESS_TOKEN = "fixture-access-token"
REFRESH_TOKEN = "fixture-refresh-token"
EXACT_TITLE = "Synthetic attachment study"
DOI_TITLE = "Synthetic DOI study"
METADATA_TITLE = "Synthetic reference without a PDF"
PARENT = "Migration fixture parent"
CHILD = "Migration fixture child"
DOI = "10.98765/elementley-rehearsal"
EMBEDDED_NOTE = "Note already present in the archive"
EXACT_NOTE = "Legacy note on the exact main file"
EXACT_HIGHLIGHT = "Legacy highlight on the exact supplement"
SKIPPED_NOTE = "Legacy note on an unavailable attachment revision"
SHARED_FILE_ID = "shared-provider-file-id"
PILOT_PARENT = "Pilot parent collection"
PILOT_CHILD = "Pilot child collection"
PILOT_SIBLING = "Non-pilot sibling collection"
LOCAL_COLLECTION = "User-created collection"
RENAMED_CHILD = "Locally renamed pilot child"


class FixtureProvider:
    def __init__(self, base_url, source):
        self.base_url = base_url
        self.filehash = hashlib.sha1(source, usedforsecurity=False).hexdigest()
        self.file_size = len(source)
        self.pilot_update = False
        self.missing_pilot_parent = False
        self.requests = []
        self.sessions = []

    def session(self, *args):
        session = OAuthSession(*args, transport=httpx.MockTransport(self.api_request))
        self.sessions.append(session)
        return session

    def api_request(self, request):
        assert str(request.url).startswith(API_ORIGIN + "/")
        path = request.url.path
        self.requests.append((request.method, path, request.url.params.get("document_id")))
        if path == "/oauth/token":
            assert request.method == "POST"
            credentials = b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
            assert request.headers["Authorization"] == f"Basic {credentials}"
            assert parse_qs(request.content.decode()) == {
                "grant_type": ["authorization_code"], "redirect_uri": [api.CALLBACK], "code": ["fixture-code"],
            }
            return httpx.Response(200, json={"access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN})

        assert request.method == "GET"
        assert request.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
        return httpx.Response(200, json=self.provider_data(path))

    def provider_data(self, path):
        document = {"id": DOCUMENT_ID, "title": TITLE, "authors": [{"first_name": "Ava", "last_name": "Lin"}],
                    "starred": not self.pilot_update, "read": self.pilot_update}
        annotations = []
        if self.pilot_update:
            document["citation_key"] = ORIGINAL_KEY
            annotations = [{
                "id": "fixture-note", "document_id": DOCUMENT_ID, "filehash": self.filehash, "text": NOTE,
                "type": "sticky_note",
                "positions": [{"top_left": {"x": 90, "y": 110}, "bottom_right": {"x": 90, "y": 110}, "page": 1}],
            }]
        documents = [document]
        folders = []
        if self.pilot_update:
            documents.append({"id": OTHER_DOCUMENT_ID, "title": "Out-of-scope fixture"})
            folders = [
                {"id": "pilot-child", "name": PILOT_CHILD, "parent_id": "pilot-parent"},
                {"id": "pilot-sibling", "name": PILOT_SIBLING, "parent_id": "pilot-parent"},
            ]
            if not self.missing_pilot_parent:
                folders.append({"id": "pilot-parent", "name": PILOT_PARENT})
        return {
            "/documents": documents, f"/documents/{DOCUMENT_ID}": document,
            "/folders": folders, "/annotations": annotations,
            "/folders/pilot-parent/documents": [],
            "/folders/pilot-child/documents": [{"id": DOCUMENT_ID}, {"id": OTHER_DOCUMENT_ID}],
            "/folders/pilot-sibling/documents": [{"id": OTHER_DOCUMENT_ID}],
            "/files": [{"id": "fixture-file", "document_id": DOCUMENT_ID, "mime_type": "application/pdf",
                        "filehash": self.filehash, "size": self.file_size}],
        }[path]

    def browser_request(self, route):
        target = route.request.url
        if target.startswith(self.base_url + "/"):
            route.continue_()
        elif target.startswith(api.CALLBACK + "?"):
            query = urlsplit(target).query
            callback = f"{self.base_url}{MIGRATION}/callback?{query}"
            route.fulfill(status=302, headers={"Location": callback})
        elif target.startswith(API_ORIGIN + "/oauth/authorize?"):
            query = parse_qs(urlsplit(target).query)
            assert query.keys() == {"client_id", "state", "redirect_uri", "response_type", "scope"}
            assert query["client_id"] == [CLIENT_ID] and query["redirect_uri"] == [api.CALLBACK]
            assert query["response_type"] == ["code"] and query["scope"] == ["all"]
            state = query["state"][0]
            choices = {
                "Approve fixture access": {"state": state, "code": "fixture-code"},
                "Decline fixture access": {"state": state, "error": "access_denied"},
                "Return error without state": {"error": "invalid_scope", "error_description": "<script>fixture</script>"},
            }
            links = []
            for label, params in choices.items():
                href = escape(api.CALLBACK + "?" + urlencode(params))
                links.append(f'<p><a href="{href}">{label}</a></p>')
            route.fulfill(content_type="text/html", body="<!doctype html><title>Fixture Mendeley</title>" + "".join(links))
        else:
            route.abort()

    def assert_cleared(self):
        session = self.sessions[-1]
        assert not session.pending and not session.connected
        assert session._client_id == session._client_secret == ""
        assert session._state is session._access_token is session._refresh_token is None


def provider_file(file_id, document_id, path):
    source = path.read_bytes()
    return {"id": file_id, "document_id": document_id, "file_name": path.name,
            "mime_type": "application/pdf", "filehash": hashlib.sha1(source, usedforsecurity=False).hexdigest(),
            "size": len(source)}


def provider_annotation(annotation_id, attachment, kind, text):
    start = {"x": 45, "y": 1015}
    end = start if kind == "sticky_note" else {"x": 135, "y": 996}
    return {"id": annotation_id, "document_id": attachment["document_id"], "filehash": attachment["filehash"],
            "type": kind, "text": text,
            "positions": [{"top_left": start, "bottom_right": end, "page": 1}]}


class FullFixtureProvider(FixtureProvider):
    def __init__(self, base_url, main, supplement, unavailable):
        super().__init__(base_url, main.read_bytes())
        documents = [
            {"id": "rehearsal-exact", "title": EXACT_TITLE, "citation_key": "ExactStudy2024",
             "authors": [{"first_name": "Ava", "last_name": "Lin"}], "year": 2024},
            {"id": "rehearsal-doi", "title": DOI_TITLE, "citation_key": "DOIStudy2023", "identifiers": {"doi": DOI}},
            {"id": "rehearsal-metadata", "title": METADATA_TITLE, "citation_key": "MetadataStudy2022"},
        ]
        self.citation_keys = {document["title"]: document["citation_key"] for document in documents}
        main_file = provider_file(SHARED_FILE_ID, documents[0]["id"], main)
        supplement_file = provider_file("exact-supplement", documents[0]["id"], supplement)
        unavailable_file = provider_file(SHARED_FILE_ID, documents[1]["id"], unavailable)
        self.payloads = {
            "/documents": documents,
            "/folders": [{"id": "child", "name": CHILD, "parent_id": "parent"},
                         {"id": "parent", "name": PARENT}],
            "/folders/parent/documents": [documents[1], documents[2]],
            "/folders/child/documents": [documents[0], documents[1]],
            "/files": [main_file, supplement_file, unavailable_file],
            "/annotations": [
                provider_annotation("exact-note", main_file, "sticky_note", EXACT_NOTE),
                provider_annotation("exact-highlight", supplement_file, "highlight", EXACT_HIGHLIGHT),
                provider_annotation("unmatched-annotation", unavailable_file, "sticky_note", SKIPPED_NOTE),
            ],
        }

    def provider_data(self, path):
        return self.payloads[path]


def migration_dialog(page, base_url):
    page.goto(base_url, wait_until="domcontentloaded")
    page.get_by_role("button", name="Settings", exact=True).click()
    page.get_by_role("button", name="Open migration", exact=True).click()
    dialog = page.get_by_role("dialog", name="Migrate from Mendeley")
    expect(dialog.locator("#callback-url")).to_have_text(api.CALLBACK)
    expect(dialog.locator("#migration-login a")).to_have_attribute(
        "href", "https://dev.mendeley.com/myapps.html"
    )
    return dialog


def prepare(page, dialog):
    dialog.get_by_label("Client ID", exact=True).fill(CLIENT_ID)
    dialog.get_by_label("Client secret", exact=True).fill(CLIENT_SECRET)
    dialog.get_by_role("button", name="Prepare sign-in").click()
    continue_link = dialog.get_by_role("link", name="Continue to Mendeley")
    expect(continue_link).to_be_visible()
    expect(dialog.locator('[name="client_secret"]')).to_have_value("")
    dialog.get_by_role("button", name="Check sign-in").click()
    expect(continue_link).to_be_visible()
    expect(dialog.get_by_role("button", name="Cancel sign-in")).to_be_visible()
    expect(dialog.get_by_role("button", name="Preview import")).to_be_hidden()
    with page.expect_popup() as popup:
        continue_link.click()
    return popup.value


def preview(dialog, scope, archive=None):
    dialog.get_by_label("Migration scope").select_option(scope)
    if archive:
        dialog.get_by_label("Existing PDF archive").fill(str(archive))
    with dialog.page.expect_request(lambda request: request.method == "POST" and request.url.endswith(MIGRATION + "/preview")) as preview_request:
        dialog.get_by_role("button", name="Preview import").click()
    label = "Update pilot papers" if scope == "pilot" else "Import library"
    expect(dialog.get_by_role("button", name=label)).to_be_visible()
    body = preview_request.value.post_data_json
    assert ("include_collections" in body) == (scope == "pilot")
    return body.get("include_collections")


def approve_fixture_access(page, dialog):
    signin = prepare(page, dialog)
    signin.get_by_role("link", name="Approve fixture access").click()
    expect(signin.get_by_role("heading", name="Mendeley connected")).to_be_visible()
    signin.close()
    dialog.get_by_role("button", name="Check sign-in").click()


def verify_pilot_requests(provider, *, include_collections):
    requests = [
        ("GET", f"/documents/{DOCUMENT_ID}", None), ("GET", "/files", DOCUMENT_ID),
        ("GET", "/annotations", DOCUMENT_ID),
    ]
    if include_collections:
        requests.extend(("GET", path, None) for path in (
            "/folders", "/folders/pilot-parent/documents", "/folders/pilot-child/documents", "/folders/pilot-sibling/documents",
        ))
    assert Counter(provider.requests) == Counter(requests)


def verify(root, channel, executable):
    archive = root / "archive"
    archive.mkdir()
    source = archive / "reference.pdf"
    write_text_pdf(source, TITLE, [[(1000, "One exact synthetic paper for migration.")]])
    original = source.read_bytes()
    with isolated_app(root / "library") as (url, client), sync_playwright() as playwright:
        provider = FixtureProvider(url, original)
        with patch.object(api, "OAuthSession", provider.session):
            browser = playwright.chromium.launch(channel=None if executable else channel,
                                                executable_path=executable)
            try:
                context = browser.new_context()
                context.route("**/*", provider.browser_request)
                page = context.new_page()
                dialog = migration_dialog(page, url)
                signin = prepare(page, dialog)
                cancelled_callback = signin.get_by_role("link", name="Approve fixture access").get_attribute("href")
                signin.get_by_role("link", name="Return error without state").click()
                expect(signin.get_by_role("heading", name="Mendeley sign-in did not finish")).to_be_visible()
                assert client.get(MIGRATION + "/status").json()["sign_in_pending"]
                assert provider.requests == []
                dialog.get_by_role("button", name="Cancel sign-in").click()
                expect(dialog.locator("#migration-status")).to_have_text("Ready for Mendeley sign-in.")
                provider.assert_cleared()
                signin.goto(cancelled_callback)
                expect(signin.get_by_text("Start a new Mendeley sign-in in Elementley.")).to_be_visible()
                assert provider.requests == []
                signin.close()

                signin = prepare(page, dialog)
                signin.get_by_role("link", name="Decline fixture access").click()
                expect(signin.get_by_text("Mendeley did not grant Elementley access.")).to_be_visible()
                provider.assert_cleared()
                assert provider.requests == []
                dialog.get_by_role("button", name="Check sign-in").click()
                expect(dialog.locator("#migration-status")).to_have_text("Ready for Mendeley sign-in.")
                signin.close()

                approve_fixture_access(page, dialog)
                include_collections = dialog.get_by_role("checkbox", name="Include Mendeley collections")
                expect(include_collections).to_be_hidden()
                preview(dialog, "full", archive)
                assert client.get("/api/v1/library").json()["articles"] == []
                dialog.get_by_role("button", name="Import library", exact=True).click()
                expect(dialog.get_by_role("heading", name="Migration complete")).to_be_visible()
                provider.assert_cleared()
                article, = client.get("/api/v1/library").json()["articles"]
                generated_key = article["citation_key"]
                assert generated_key != ORIGINAL_KEY
                assert article["favorite"] is True and article["read"] is False
                collection = client.post("/api/v1/collections", json={"name": LOCAL_COLLECTION}).raise_for_status().json()
                local_id = collection["id"]
                client.put(f"/api/v1/collections/{local_id}/members/{article['id']}", json={"present": True}).raise_for_status()

                provider.pilot_update = True
                approve_fixture_access(page, dialog)
                expect(dialog.get_by_label("Migration scope")).to_have_value("pilot")
                expect(dialog.get_by_label("Existing PDF archive")).to_have_value("")
                expect(include_collections).to_be_visible()
                expect(include_collections).not_to_be_checked()
                provider.requests.clear()
                assert preview(dialog, "pilot") is False
                verify_pilot_requests(provider, include_collections=False)

                apply_pilot = dialog.get_by_role("button", name="Update pilot papers", exact=True)
                include_collections.check()
                expect(apply_pilot).to_have_count(0)
                provider.missing_pilot_parent = True
                dialog.get_by_role("button", name="Preview import").click()
                expect(dialog.get_by_role("alert")).to_contain_text("missing personal parent folder")
                expect(include_collections).to_be_checked()
                expect(apply_pilot).to_have_count(0)
                provider.missing_pilot_parent = False
                provider.requests.clear()
                assert preview(dialog, "pilot") is True
                verify_pilot_requests(provider, include_collections=True)
                open_preview_review(dialog, "Collections (2)", (f"{PILOT_PARENT} · Parent folder",
                                                                  f"{PILOT_PARENT} / {PILOT_CHILD} · 1 direct pilot paper"))
                expect(dialog.get_by_text(PILOT_SIBLING, exact=False)).to_have_count(0)
                assert [item["id"] for item in client.get("/api/v1/library").json()["collections"]] == [local_id]

                second_page = context.new_page()
                pilot_requests = tuple(provider.requests)
                other = migration_dialog(second_page, url)
                expect(other.get_by_role("button", name="Update pilot papers", exact=True)).to_be_visible()
                expect(other.get_by_label("Existing PDF archive")).to_have_value("")
                expect(other.get_by_role("checkbox", name="Include Mendeley collections")).to_be_checked()
                assert tuple(provider.requests) == pilot_requests
                preview(other, "full", archive)
                expect(other.get_by_role("checkbox", name="Include Mendeley collections")).to_be_hidden()
                apply_pilot.click()
                expect(dialog.get_by_role("alert")).to_have_text("Migration preview changed. Preview the import again.")
                unchanged, = client.get("/api/v1/library").json()["articles"]
                assert unchanged["citation_key"] == generated_key
                assert unchanged["collection_ids"] == [local_id]
                second_page.close()

                assert preview(dialog, "pilot") is True
                apply_pilot.click()
                expect(dialog.get_by_role("heading", name="Migration complete")).to_be_visible()
                status = client.get(MIGRATION + "/status").json()
                assert not any(status[key] for key in ("connected", "sign_in_pending", "has_preview"))
                provider.assert_cleared()
                applied = client.get("/api/v1/library").raise_for_status().json()
                updated, = applied["articles"]
                collections = {item["name"]: item for item in applied["collections"]}
                assert set(collections) == {LOCAL_COLLECTION, PILOT_PARENT, PILOT_CHILD}
                parent, child = collections[PILOT_PARENT], collections[PILOT_CHILD]
                assert parent["parent_id"] is None and child["parent_id"] == parent["id"]
                assert set(updated["collection_ids"]) == {local_id, child["id"]}
                for folder in (parent, child):
                    papers = client.get("/api/v1/library", params={"collection": folder["id"]}).raise_for_status().json()["articles"]
                    assert [paper["id"] for paper in papers] == [article["id"]]
                assert updated["citation_key"] == ORIGINAL_KEY
                assert updated["favorite"] is True and updated["read"] is False
                attachment, = updated["attachments"]
                data = client.get(f"/api/v1/attachments/{attachment['id']}/annotations").raise_for_status().json()
                annotation_data, = data["annotations"]
                assert annotation_data["source_id"] == "fixture-note"
                managed, = (root / "library" / "Papers").rglob("*.pdf")
                annotation, = PdfReader(managed).pages[0]["/Annots"]
                note = annotation.get_object()
                assert note["/Subtype"] == "/Text" and note["/Contents"] == NOTE
                assert list(note["/Rect"]) == [90, 110, 108, 128]

                client.patch(f"/api/v1/collections/{child['id']}", json={"name": RENAMED_CHILD}).raise_for_status()
                approve_fixture_access(page, dialog)
                expect(include_collections).not_to_be_checked()
                include_collections.check()
                assert preview(dialog, "pilot") is True
                apply_pilot.click()
                expect(dialog.get_by_role("heading", name="Migration complete")).to_be_visible()
                expect(dialog.get_by_text("collections · 0", exact=True)).to_be_visible()
                provider.assert_cleared()
                repeated = client.get("/api/v1/library").raise_for_status().json()
                repeated_article, = repeated["articles"]
                assert repeated_article["id"] == updated["id"] and repeated_article["collection_ids"] == updated["collection_ids"]
                assert {item["id"]: item["name"] for item in repeated["collections"]} == {
                    local_id: LOCAL_COLLECTION, parent["id"]: PILOT_PARENT, child["id"]: RENAMED_CHILD,
                }
                rerun_data = client.get(f"/api/v1/attachments/{attachment['id']}/annotations").raise_for_status().json()
                assert rerun_data["annotations"] == [annotation_data]
                assert source.read_bytes() == original
                print(f"{executable.name if executable else channel} {browser.version} passed callback, cancel, "
                      "provider denial, scoped nested pilot collections, stale Apply, exact attachment, rerun, and credential clearing.")
            finally:
                browser.close()


def open_preview_review(dialog, label, entries):
    summary = dialog.get_by_text(label, exact=True)
    summary.click()
    for entry in entries:
        expect(summary.locator("..").get_by_text(entry, exact=False).first).to_be_visible()


def click_full_apply(button, preview_id, selection_id, path):
    with button.page.expect_request(lambda request: request.method == "POST" and request.url.endswith(MIGRATION + "/apply")) as apply_request:
        button.click()
    assert apply_request.value.post_data_json == {"preview_id": preview_id, "selections": {selection_id: str(path)}}


def apply_full_preview(page, dialog, client, provider, archive, sources, *, rerun):
    signin = prepare(page, dialog)
    signin.get_by_role("link", name="Approve fixture access").click()
    expect(signin.get_by_role("heading", name="Mendeley connected")).to_be_visible()
    signin.close()
    dialog.get_by_role("button", name="Check sign-in").click()
    with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith(MIGRATION + "/preview")) as preview_response:
        preview(dialog, "full", archive)
    plan = preview_response.value.json()
    planned = {article["metadata"]["title"]: article["attachments"] for article in plan["articles"]}
    exact_row, = [attachment for attachment in planned[EXACT_TITLE] if attachment["mendeley_file_id"] == SHARED_FILE_ID]
    doi_row, = planned[DOI_TITLE]
    assert doi_row["mendeley_file_id"] == SHARED_FILE_ID
    assert exact_row["match"] == "exact" and doi_row["match"] == "doi"
    assert all(isinstance(row["selection_id"], str) and row["selection_id"] and row["selection_id"] != SHARED_FILE_ID
               for row in (exact_row, doi_row))
    assert exact_row["selection_id"] != doi_row["selection_id"]
    expect(dialog.get_by_text("3 papers · 2 collections · 2 matched PDFs · 2 eligible annotations", exact=True)).to_be_visible()
    if not rerun:
        original_requests = tuple(provider.requests)
        dialog.get_by_role("button", name="Close dialog").click()
        with page.expect_response(lambda response: response.url.endswith(MIGRATION + "/preview/resume")) as recovered:
            dialog = migration_dialog(page, str(client.base_url).rstrip("/"))
        assert recovered.value.json() == plan
        expect(dialog.get_by_role("button", name="Import library", exact=True)).to_be_visible()
        expect(dialog.get_by_label("Migration scope")).to_have_value("full")
        expect(dialog.get_by_label("Existing PDF archive")).to_have_value(str(archive))
        assert tuple(provider.requests) == original_requests
        assert client.get("/api/v1/library").raise_for_status().json()["articles"] == []
        assert not list((archive.parent / "library" / "Papers").rglob("*.pdf"))
        open_preview_review(dialog, "Exact PDF matches (2)", (EXACT_TITLE, sources["main"].name, sources["supplement"].name))
        open_preview_review(dialog, "Collections (2)", (PARENT, CHILD))
        open_preview_review(dialog, "Papers without local PDFs (1)", (METADATA_TITLE,))
        open_preview_review(dialog, "3 unmatched PDFs", tuple(str(sources[key]) for key in ("alternative", "chosen", "orphan")))
        open_preview_review(dialog, "1 warnings", ("unmatched-annotation", SKIPPED_NOTE))
    candidate = dialog.get_by_role("combobox", name=DOI_TITLE, exact=True)
    expect(candidate).to_have_value("")
    expect(candidate.locator("option")).to_have_text(["Import metadata only", str(sources["alternative"]), str(sources["chosen"])])
    candidate.select_option(label=str(sources["chosen"]))
    expect(candidate).to_have_value(str(sources["chosen"]))
    apply = dialog.get_by_role("button", name="Import library", exact=True)
    if not rerun:
        main = sources["main"]
        original = main.read_bytes()
        try:
            main.write_bytes(sources["orphan"].read_bytes())
            click_full_apply(apply, plan["preview_id"], doi_row["selection_id"], sources["chosen"])
            expect(dialog.get_by_role("heading", name="Migration needs attention")).to_be_visible()
            partial = dialog.locator("[data-migration-error]")
            expect(partial).to_contain_text(main.name)
            expect(partial).to_contain_text("changed since the migration preview")
            expect(partial.get_by_text("attachments · 2", exact=True)).to_be_visible()
            expect(candidate).to_have_value(str(sources["chosen"]))
            status = client.get(MIGRATION + "/status").raise_for_status().json()
            assert status["connected"] and status["has_preview"]
            papers = client.get("/api/v1/library").raise_for_status().json()["articles"]
            exact = next(paper for paper in papers if paper["title"] == EXACT_TITLE)
            supplement, = exact["attachments"]
            assert supplement["role"] == "supplement"
            doi = next(paper for paper in papers if paper["title"] == DOI_TITLE)
            selected_pdf, = doi["attachments"]
            assert selected_pdf["base"] == hashlib.sha256(sources["chosen"].read_bytes()).hexdigest()
        finally:
            main.write_bytes(original)
    click_full_apply(apply, plan["preview_id"], doi_row["selection_id"], sources["chosen"])
    expect(dialog.get_by_role("heading", name="Migration complete")).to_be_visible()
    expected = {"articles": 3, "attachments": 3, "annotations": 2, "collections": 2}
    for label, count in expected.items():
        expect(dialog.get_by_text(f"{label} · {0 if rerun else count}", exact=True)).to_be_visible()
    status = client.get(MIGRATION + "/status").raise_for_status().json()
    assert not any(status[key] for key in ("connected", "sign_in_pending", "has_preview"))
    assert client.post(MIGRATION + "/preview/resume", json={}).raise_for_status().json() is None
    provider.assert_cleared()


def verify_full_library(client, library, sources, citation_keys):
    data = client.get("/api/v1/library").raise_for_status().json()
    assert len(data["articles"]) == 3 and len(data["collections"]) == 2
    papers = {paper["title"]: paper for paper in data["articles"]}
    collections = {collection["name"]: collection for collection in data["collections"]}
    parent, child = collections[PARENT], collections[CHILD]
    assert parent["parent_id"] is None and child["parent_id"] == parent["id"]
    assert papers[EXACT_TITLE]["collection_ids"] == [child["id"]]
    assert set(papers[DOI_TITLE]["collection_ids"]) == {parent["id"], child["id"]}
    assert papers[METADATA_TITLE]["collection_ids"] == [parent["id"]]
    assert not papers[METADATA_TITLE]["attachments"]
    assert {title: paper["citation_key"] for title, paper in papers.items()} == citation_keys
    assert papers[DOI_TITLE]["doi"] == DOI

    main, supplement = papers[EXACT_TITLE]["attachments"]
    doi, = papers[DOI_TITLE]["attachments"]
    assert (main["role"], supplement["role"], doi["role"]) == ("main", "supplement", "main")
    annotation_ids = []
    for file, key, expected_source in (
        (main, "main", "exact-note"), (supplement, "supplement", "exact-highlight"), (doi, "chosen", None),
    ):
        assert file["base"] == hashlib.sha256(sources[key].read_bytes()).hexdigest()
        annotations = client.get(f"/api/v1/attachments/{file['id']}/annotations").raise_for_status().json()["annotations"]
        assert [note["source_id"] for note in annotations] == ([expected_source] if expected_source else [])
        annotation_ids.extend(note["id"] for note in annotations)

    managed = list((library / "Papers").rglob("*.pdf"))
    assert len(managed) == 3
    physical = {}
    for path in managed:
        section = PdfReader(path).pages[0]
        annotations = [entry.get_object() for entry in section.get("/Annots", [])]
        physical[section.extract_text().strip()] = sorted((note["/Subtype"], note.get("/Contents")) for note in annotations)
    assert physical == {
        "Exact main PDF.": sorted([("/Text", EMBEDDED_NOTE), ("/Text", EXACT_NOTE)]),
        "Exact supplemental PDF.": [("/Highlight", EXACT_HIGHLIGHT)],
        f"Manually selected article. DOI: {DOI}": [],
    }
    bibtex = library / "BibTeX"
    exports = {"Migration-fixture-parent.bib": papers.keys(), "Migration-fixture-child.bib": {EXACT_TITLE, DOI_TITLE}}
    assert {path.name for path in bibtex.glob("*.bib")} == exports.keys()
    for filename, titles in exports.items():
        entries = (bibtex / filename).read_text(encoding="utf-8")
        assert entries.count("@") == len(titles)
        assert all(f"{{{citation_keys[title]}," in entries for title in titles)
    return ({title: paper["id"] for title, paper in papers.items()},
            [file["id"] for file in (main, supplement, doi)], [parent["id"], child["id"]], annotation_ids)


def verify_full(root, channel, executable):
    archive = root / "archive"
    archive.mkdir(parents=True)
    raw_main = root / "embedded-input.pdf"
    write_text_pdf(raw_main, EXACT_TITLE, [[(1000, "Exact main PDF.")]])
    sources = {key: archive / name for key, name in (
        ("main", "article.pdf"), ("supplement", "supporting-data.pdf"), ("alternative", "a-other-edition.pdf"),
        ("chosen", "z-confirmed-edition.pdf"), ("orphan", "unmatched-paper.pdf"),
    )}
    writer = PdfWriter(clone_from=raw_main)
    writer.add_annotation(0, Text(rect=(200, 300, 218, 318), text=EMBEDDED_NOTE))
    writer.write(sources["main"])
    for key, title, body in (
        ("supplement", "Supplementary dataset", "Exact supplemental PDF."),
        ("alternative", DOI_TITLE, f"Unselected edition. DOI: {DOI}"),
        ("chosen", DOI_TITLE, f"Manually selected article. DOI: {DOI}"),
        ("orphan", "Unmatched archive fixture", "No matching record in the provider."),
    ):
        write_text_pdf(sources[key], title, [[(1000, body)]])
    unavailable = root / "provider-original.pdf"
    write_text_pdf(unavailable, DOI_TITLE, [[(1000, f"Unavailable PDF revision. DOI: {DOI}")]])
    original_bytes = {path: path.read_bytes() for path in sources.values()}
    library = root / "library"
    with isolated_app(library) as (url, client), sync_playwright() as playwright:
        provider = FullFixtureProvider(url, sources["main"], sources["supplement"], unavailable)
        with patch.object(api, "OAuthSession", provider.session):
            browser = playwright.chromium.launch(channel=None if executable else channel, executable_path=executable)
            try:
                context = browser.new_context()
                context.route("**/*", provider.browser_request)
                page = context.new_page()
                dialog = migration_dialog(page, url)
                apply_full_preview(page, dialog, client, provider, archive, sources, rerun=False)
                snapshot = verify_full_library(client, library, sources, provider.citation_keys)
                apply_full_preview(page, dialog, client, provider, archive, sources, rerun=True)
                assert verify_full_library(client, library, sources, provider.citation_keys) == snapshot
                assert set(archive.rglob("*.pdf")) == set(original_bytes)
                assert all(path.read_bytes() == original for path, original in original_bytes.items())
                dialog.get_by_role("button", name="Close dialog").click()
                for collection, visible in ((PARENT, {EXACT_TITLE, DOI_TITLE, METADATA_TITLE}), (CHILD, {EXACT_TITLE, DOI_TITLE})):
                    page.locator("#collection-tree").get_by_role("button", name=collection, exact=True).click()
                    expect(page.locator("#page-title")).to_have_text(collection)
                    expect(page.locator("#article-list tbody tr")).to_have_count(len(visible))
                    for title in visible:
                        expect(page.get_by_role("button", name=title, exact=True)).to_be_visible()
                print(f"{executable.name if executable else channel} {browser.version} resumed and reran the full migration. "
                      "Verified nested collections, scoped DOI selection with a shared provider file ID, unmatched PDFs, a metadata-only paper, stable citation keys, "
                      "BibTeX, and notes/highlights only on the exact attachment.")
            finally:
                browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-mendeley-browser-") as directory:
        verify(Path(directory), args.channel, args.browser_executable)
        verify_full(Path(directory) / "full", args.channel, args.browser_executable)

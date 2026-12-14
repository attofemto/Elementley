from functools import partial
from hashlib import sha1
from io import BytesIO
from urllib.parse import parse_qs

import httpx
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter

from paper_library import api
from paper_library.mendeley_download import stage_mendeley_pdf
from paper_library.migration import OAuthSession
from paper_library.store import operation, stable_id


def pdf(width):
    data = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=400)
    writer.write(data)
    return data.getvalue()


def test_cloud_recovery_downloads_originals_and_resumes_without_overwriting(tmp_path, monkeypatch):
    app = api.create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    article = stable_id("mendeley-document", "doc-one")
    for field, value in {"legacy_id": "doc-one", "title": "Curated title", "citation_key": "OriginalKey"}.items():
        library.store.commit([operation("article", article, field, value)])
    local = tmp_path / "local-main.pdf"
    local.write_bytes(pdf(200))
    main = library.attach_main_pdf(article, local, local.name)
    before = library.store.entity("article", article)

    originals = {"cloud-main": pdf(300), "cloud-supplement": pdf(500), "cloud-gone": pdf(600)}
    files = [
        {"id": key, "document_id": "doc-one", "mime_type": "application/pdf", "file_name": f"{key}.pdf",
         "filehash": sha1(contents, usedforsecurity=False).hexdigest(), "size": len(contents)}
        for key, contents in originals.items()
    ]
    files[1]["filehash"] = sha1(pdf(700), usedforsecurity=False).hexdigest()
    first_digest = files[0]["filehash"]
    annotations = [
        {"id": "cloud-note", "document_id": "doc-one", "filehash": first_digest, "text": "Restored note",
         "positions": [{"page": 1, "top_left": {"x": 40, "y": 120}, "bottom_right": {"x": 40, "y": 120}}]},
        {"id": "stale-note", "document_id": "doc-one", "filehash": files[1]["filehash"], "text": "Other version"},
    ]
    downloaded = []

    def provider(request):
        assert request.url.host == "api.mendeley.com"
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "fixture-token"})
        assert request.headers["Authorization"] == "Bearer fixture-token"
        if request.url.path == "/files":
            return httpx.Response(200, json=files)
        if request.url.path == "/annotations":
            return httpx.Response(200, json=annotations)
        key = request.url.path.removeprefix("/files/")
        if key == "cloud-gone":
            return httpx.Response(404)
        return httpx.Response(303, headers={"Location": f"https://downloads.mendeley.com/{key}"})

    def storage(request):
        assert "Authorization" not in request.headers
        key = request.url.path.removeprefix("/")
        downloaded.append(key)
        if key == "cloud-supplement" and downloaded.count(key) == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=originals[key])

    def session(*args):
        return OAuthSession(*args, transport=httpx.MockTransport(provider))

    monkeypatch.setattr(api, "OAuthSession", session)
    monkeypatch.setattr(api, "stage_mendeley_pdf",
                        partial(stage_mendeley_pdf, storage_transport=httpx.MockTransport(storage)))
    migration = "/api/v1/migration"
    with TestClient(app, headers={"X-Paper-Library": "1"}) as client:
        auth = client.post(migration + "/connect", json={"client_id": "app", "client_secret": "fixture"})
        state = parse_qs(httpx.URL(auth.raise_for_status().json()["authorization_url"]).query.decode())["state"][0]
        client.get(migration + "/callback", params={"state": state, "code": "fixture"}).raise_for_status()
        preview = client.post(migration + "/preview", json={"scope": "attachments"}).raise_for_status().json()
        assert preview["cloud_candidates"] == 3
        apply = {"preview_id": preview["preview_id"]}
        first = client.post(migration + "/apply", json=apply).raise_for_status().json()
        assert first["cloud_downloaded"] == first["attachments"] == first["annotations"] == 1
        assert first["cloud_unavailable"] == len(first["errors"]) == 1
        assert client.get(migration + "/status").json()["connected"]
        second = client.post(migration + "/apply", json=apply).raise_for_status().json()
        assert second["cloud_downloaded"] == second["attachments"] == 1
        assert second["cloud_unavailable"] == 1
        assert second["cloud_checksum_differences"] == second["cloud_annotations_skipped"] == 1
        assert not second["errors"]
        assert not client.get(migration + "/status").json()["connected"]
        auth = client.post(migration + "/connect", json={"client_id": "app", "client_secret": "fixture"}).raise_for_status()
        state = parse_qs(httpx.URL(auth.json()["authorization_url"]).query.decode())["state"][0]
        client.get(migration + "/callback", params={"state": state, "code": "fixture"}).raise_for_status()
        resumed = client.post(migration + "/preview", json={"scope": "attachments"}).raise_for_status().json()
        assert resumed["already_linked"] == 2 and resumed["cloud_candidates"] == 1

    assert downloaded == ["cloud-main", "cloud-supplement", "cloud-supplement"]
    assert library.store.entity("article", article) == before
    attachments = library.article(article)["attachments"]
    assert {row["id"]: row["role"] for row in attachments if row["role"] == "main"} == {main: "main"}
    assert len(attachments) == 3
    assert library.projected_path(main).read_bytes() == local.read_bytes()
    recovered = stable_id("mendeley-file", "doc-one:cloud-main")
    note, = PdfReader(library.projected_path(recovered)).pages[0]["/Annots"]
    assert note.get_object()["/Contents"] == "Restored note"

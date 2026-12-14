from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path
from threading import Event

from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter

from paper_library.api import create_app
from paper_library.library import Library
from paper_library.store import new_id, operation

from test_sync import DavFolder


WRITE = {"X-Paper-Library": "1"}
PREFIX = "/api/v1"


def pdf_bytes(title):
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": title})
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def attach(client, article, name, content):
    response = client.post(f"{PREFIX}/articles/{article}/supplements", headers=WRITE,
                           files={"file": (name, content, "application/octet-stream")})
    assert response.status_code == 200, response.text
    return response.json()


def test_supplements_are_organized_without_replacing_the_main_pdf(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    with TestClient(app) as client:
        main_pdf = pdf_bytes("Experiment")
        response = client.post(f"{PREFIX}/imports", headers=WRITE, files={"file": ("paper.pdf", main_pdf)})
        assert response.status_code == 200, response.text
        article = response.json()["id"]
        main = response.json()["attachment"]
        main_path = library.projected_path(main)
        table = b"sample,counts\r\nA,123\r\n"
        initial = attach(client, article, "observations.csv", table)
        duplicate = attach(client, article, "another name.csv", table)
        other_table = b"sample,counts\r\nB,4\r\n"
        other = attach(client, article, "observations.csv", other_table)
        figures = pdf_bytes("Supplementary figures")
        supplement = attach(client, article, "Figures.pdf", figures)

        assert duplicate["id"] == initial["id"] != other["id"]
        attachments = client.get(f"{PREFIX}/articles/{article}").json()["attachments"]
        assert [(a["id"], a["role"], a["is_pdf"]) for a in attachments] == [
            (main, "main", True), (supplement["id"], "supplement", True),
            *((aid, "supplement", False) for aid in sorted([initial["id"], other["id"]])),
        ]
        assert library.projected_path(main) == main_path
        assert main_path.read_bytes() == main_pdf
        first_path = library.projected_path(initial["id"])
        other_path = library.projected_path(other["id"])
        assert first_path != other_path
        assert first_path.name == "observations.csv"
        assert first_path.is_relative_to(library.store.root / "Papers" / "Supplements")
        assert first_path.read_bytes() == table

        target = f"{PREFIX}/attachments/{initial['id']}"
        download = client.get(target + "/download")
        assert download.headers["Content-Type"] == "application/octet-stream"
        assert download.headers["Content-Disposition"] == 'attachment; filename="observations.csv"'
        assert download.content == table
        assert client.get(target + "/pdf").status_code == 404
        assert client.get(target + "/annotations").status_code == 404
        supplement_path = f"{PREFIX}/attachments/{supplement['id']}"
        assert client.get(supplement_path + "/pdf").content == figures
        annotations = client.get(supplement_path + "/annotations")
        assert annotations.status_code == 200
        saved = client.post(supplement_path + "/annotations", headers=WRITE,
                            json={"type": "note", "page": 0, "rect": [45, 70, 65, 94], "text": "Check Figure S1",
                                  "revision": annotations.json()["revision"]})
        assert saved.status_code == 200, saved.text
        annotated_file = library.projected_path(supplement["id"])
        pdf_notes = [ref.get_object()["/Contents"] for ref in PdfReader(annotated_file).pages[0]["/Annots"]]
        assert pdf_notes == ["Check Figure S1"]
        assert client.post(f"{PREFIX}/articles/{article}/supplements", headers=WRITE,
                           files={"file": ("empty.zip", b"")}).status_code == 400

        assert client.patch(f"{PREFIX}/articles/{article}", headers=WRITE,
                            json={"title": "Experiment revised"}).status_code == 200
        preview = client.post(f"{PREFIX}/organize/preview", headers=WRITE).json()
        assert len(preview["moves"]) == 4
        applied = client.post(f"{PREFIX}/organize/apply", headers=WRITE, json=preview)
        assert applied.json() == {"moved": 4}
        assert library.projected_path(main).read_bytes() == main_pdf
        assert library.projected_path(initial["id"]).read_bytes() == table
        assert library.projected_path(other["id"]).read_bytes() == other_table


def test_recycle_does_not_remove_an_untracked_or_changed_managed_file(tmp_path, monkeypatch):
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    recycled = []
    monkeypatch.setattr("paper_library.library.send2trash", recycled.append)
    with TestClient(app) as client:
        content = pdf_bytes("Preserve external edits")
        imported = client.post(f"{PREFIX}/imports", headers=WRITE, files={"file": ("paper.pdf", content)})
        article, attachment = imported.json()["id"], imported.json()["attachment"]
        location = client.get(f"{PREFIX}/articles/{article}/local-files").json()["files"][attachment]
        managed = Path(location["path"])
        other = tmp_path / "other.pdf"
        other.write_bytes(content)
        endpoint = f"{PREFIX}/attachments/{attachment}/recycle"
        assert client.post(endpoint, headers=WRITE, json=dict(location, path=str(other))).status_code == 400
        assert client.post(endpoint, headers=WRITE, json=dict(location, expected_versions=[])).status_code == 409
        changed = pdf_bytes("New external notes")
        managed.write_bytes(changed)
        assert client.post(endpoint, headers=WRITE, json=location).status_code == 400
        assert recycled == []
        assert managed.read_bytes() == changed and other.read_bytes() == content
        assert library.article(article)["attachments"][0]["id"] == attachment


def test_local_file_listing_does_not_wait_for_projection_work(tmp_path, monkeypatch):
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    entered_disk_check, release_disk_check = Event(), Event()
    original = library._projected_local_file

    def blocked_disk_check(root, projection):
        entered_disk_check.set()
        assert release_disk_check.wait(5)
        return original(root, projection)

    monkeypatch.setattr(library, "_projected_local_file", blocked_disk_check)
    with closing(library.store.db), TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        article = library.create_reference({"title": "Local metadata during worker pass"})
        attachment = attach(client, article, "measurement.csv", b"probe,value\nfixture,18\n")["id"]
        expected = library.projected_path(attachment)
        with library.lock:
            response = pool.submit(client.get, f"{PREFIX}/articles/{article}/local-files")
            try:
                assert entered_disk_check.wait(5), "The listing waited for Library.lock"
                assert library.store.lock.acquire(blocking=False), "The disk check held Store.lock"
                library.store.lock.release()
            finally:
                release_disk_check.set()
            listed = response.result(timeout=5).raise_for_status().json()["files"][attachment]
        assert Path(listed["path"]) == expected
        assert listed["expected_versions"] == library.store.entity(
            "attachment", attachment, include_versions=True,
        )["field_versions"]["base"]


def test_supplements_sync_with_a_legacy_main_attachment(tmp_path):
    source = Library(tmp_path / "source")
    destination = Library(tmp_path / "destination")
    article, main = new_id(), new_id()
    original = tmp_path / "paper.pdf"
    original.write_bytes(pdf_bytes("Paper with legacy PDF"))
    digest = source.store_file(original)
    source.store.commit([
        operation("article", article, "title", "Paper with legacy PDF"),
        operation("attachment", main, "article", article),
        operation("attachment", main, "base", digest),
        operation("attachment", main, "name", "paper.pdf"),
    ])
    dav = DavFolder()
    dav.sync(source.store)
    dav.sync(destination.store)
    assert destination.article(article)["attachments"][0]["role"] == "main"

    data = b"\x00\x01\x80\xff"
    dataset = tmp_path / "recording.dat"
    dataset.write_bytes(data)
    supplement = source.add_supplement(article, dataset, dataset.name)
    dav.sync(source.store)
    dav.sync(destination.store)
    destination.reconcile()

    attachments = destination.article(article)["attachments"]
    assert [(row["id"], row["role"], row["is_pdf"]) for row in attachments] == [
        (main, "main", True), (supplement, "supplement", False),
    ]
    assert destination.projected_path(main).read_bytes() == original.read_bytes()
    projected, name, is_pdf = destination.download_attachment(supplement)
    assert name == "recording.dat" and not is_pdf
    assert projected.read_bytes() == data
    assert not destination.warnings

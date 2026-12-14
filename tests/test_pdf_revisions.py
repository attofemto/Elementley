import hashlib
from contextlib import ExitStack
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter

from paper_library.api import create_app
from paper_library.store import new_id, operation
from test_sync import DavFolder


WRITE = {"X-Paper-Library": "1"}
API = "/api/v1"


def pdf_bytes(title):
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": title})
    target = BytesIO()
    writer.write(target)
    return target.getvalue()


def import_pdf(client, content):
    response = client.post(API + "/imports", headers=WRITE,
                           files={"file": ("paper.pdf", content, "application/pdf")})
    assert response.status_code == 200, response.text
    return response.json()["attachment"]


def replace_pdf(client, attachment, base, content):
    return client.post(API + f"/attachments/{attachment}/replace", headers=WRITE,
                       data={"expected_base": base},
                       files={"file": ("revision.pdf", content, "application/pdf")})


def annotate(client, attachment, note):
    url = API + f"/attachments/{attachment}/annotations"
    revision = client.get(url).json()["revision"]
    response = client.post(url, headers=WRITE, json={"type": "note", "page": 0, "rect": [45, 70, 65, 94],
                                                    "text": note, "revision": revision})
    assert response.status_code == 200, response.text


def share(source, destination):
    if not destination.store.library_id:
        destination.store.set_library_id(source.store.library_id)
    for commit in source.store.commits():
        for digest in source.store.object_refs(commit):
            if not destination.store.blob(digest).is_file():
                destination.store_file(source.store.blob(digest), expected=digest)
        destination.store.ingest(commit)


def pdf_note_text(content):
    page = PdfReader(BytesIO(content)).pages[0]
    return [item.get_object()["/Contents"] for item in page.get("/Annots", [])]


def test_offline_pdf_replacements_keep_competing_versions_and_base_notes(tmp_path):
    left = create_app(tmp_path / "left", run_worker=False)
    right = create_app(tmp_path / "right", run_worker=False)
    left_library = left.state.library
    right_library = right.state.library
    baseline = pdf_bytes("Original PDF")
    left_pdf = pdf_bytes("Left PDF")
    right_pdf = pdf_bytes("Right PDF")
    original_digest = hashlib.sha256(baseline).hexdigest()

    with TestClient(left) as a, TestClient(right) as b:
        attachment = import_pdf(a, baseline)
        document = API + f"/attachments/{attachment}"
        annotate(a, attachment, "Original note")
        share(left_library, right_library)

        left_replace = replace_pdf(a, attachment, original_digest, left_pdf)
        right_replace = replace_pdf(b, attachment, original_digest, right_pdf)
        assert left_replace.status_code == right_replace.status_code == 200
        left_digest = left_replace.json()["base"]
        right_digest = right_replace.json()["base"]
        assert replace_pdf(a, attachment, original_digest, right_pdf).status_code == 400
        assert a.get(document + "/annotations").json()["annotations"] == []
        annotate(a, attachment, "Note on left PDF")
        annotate(b, attachment, "Note on right PDF")

        share(left_library, right_library)
        share(right_library, left_library)
        for client in (a, b):
            notes = client.get(document + "/annotations").json()
            assert notes["readonly"] and notes["annotations"][0]["pdf_ref"]
            assert [note["text"] for note in notes["annotations"]] == ["Original note"]
            shared = client.get(document + "/pdf")
            assert shared.status_code == 200 and pdf_note_text(shared.content) == ["Original note"]
            assert client.get(document + f"/revisions/{left_digest}/pdf").content == left_pdf
            assert client.get(document + f"/revisions/{right_digest}/pdf").content == right_pdf
            assert client.get(document + f"/revisions/{'f' * 64}/pdf").status_code == 404

        other = import_pdf(a, pdf_bytes("An unrelated attachment"))
        assert a.get(API + f"/attachments/{other}/revisions/{left_digest}/pdf").status_code == 404
        conflict = next(row for row in a.get(API + "/status").json()["conflicts"] if row["key"] == attachment)
        resolved = a.post(API + "/conflicts/resolve", headers=WRITE, json={
            "entity": "attachment", "key": attachment, "field": "base", "value": left_digest,
            "versions": [variant["commit"] for variant in conflict["variants"]],
        })
        assert resolved.status_code == 200, resolved.text
        share(left_library, right_library)
        for client in (a, b):
            notes = client.get(document + "/annotations").json()
            assert not notes["readonly"]
            assert [note["text"] for note in notes["annotations"]] == ["Note on left PDF"]
            assert pdf_note_text(client.get(document + "/pdf").content) == ["Note on left PDF"]
            assert client.get(document + f"/revisions/{right_digest}/pdf").content == right_pdf


@pytest.mark.parametrize("order", [(0, 1, 0), (1, 0, 1)])
@pytest.mark.parametrize("note_change", ["add", "edit", "delete"])
def test_offline_note_changes_keep_their_pdf_when_another_device_replaces_it(tmp_path, order, note_change):
    cloud = DavFolder()
    original = pdf_bytes("Last agreed PDF")
    original_base = hashlib.sha256(original).hexdigest()
    replacement = pdf_bytes("Replacement PDF")
    agreed_note = "Agreed note"
    offline_note = "Offline note on the original PDF"
    expected_notes = {"add": [agreed_note, offline_note], "edit": [offline_note], "delete": []}[note_change]

    with ExitStack() as stack:
        apps = [create_app(tmp_path / name, run_worker=False) for name in ("replace", "annotate", "fresh")]
        stores = [app.state.library.store for app in apps]
        for store in stores:
            stack.callback(store.db.close)
        clients = [stack.enter_context(TestClient(app)) for app in apps]
        a, b, _ = clients
        attachment = import_pdf(a, original)
        document = f"{API}/attachments/{attachment}"
        note_url = f"{document}/annotations"
        annotate(a, attachment, agreed_note)
        assert cloud.sync(stores[0])["uploaded"] == 2
        assert cloud.sync(stores[1])["downloaded"] == 2

        replaced = replace_pdf(a, attachment, original_base, replacement).raise_for_status().json()
        assert not a.get(f"{API}/status").raise_for_status().json()["conflicts"]
        if note_change == "add":
            annotate(b, attachment, offline_note)
        else:
            state = b.get(note_url).raise_for_status().json()
            note, = state["annotations"]
            target = f"{note_url}/{note['id']}"
            if note_change == "edit":
                b.patch(target, headers=WRITE, json={
                    "page": 0, "type": "note", "rect": [45, 70, 65, 94], "text": offline_note,
                    "revision": state["revision"],
                }).raise_for_status()
            else:
                b.delete(target, headers=WRITE, params={"revision": state["revision"]}).raise_for_status()
        assert sorted(pdf_note_text(b.get(f"{document}/pdf").raise_for_status().content)) == sorted(expected_notes)
        replacement_commit = stores[0].commits()[-1]
        note_commit = stores[1].commits()[-1]
        assert [operation["entity"] for operation in note_commit["ops"]] == ["annotation"]

        for index in order:
            assert cloud.sync(stores[index])["status"] == "ok"
        conflict = {replacement_commit["id"]: replaced["base"], note_commit["id"]: original_base}
        for client in (a, b):
            row, = client.get(f"{API}/status").raise_for_status().json()["conflicts"]
            assert (row["entity"], row["key"], row["field"]) == ("attachment", attachment, "base")
            assert {variant["commit"]: variant["value"] for variant in row["variants"]} == conflict
            preview = client.get(note_url).raise_for_status().json()
            assert preview["base"] == original_base and preview["readonly"]
            visible = client.get(f"{document}/pdf").raise_for_status().content
            assert sorted(pdf_note_text(visible)) == sorted(expected_notes)
            assert client.get(f"{document}/revisions/{replaced['base']}/pdf").raise_for_status().content == replacement

        chosen = original_base if order[0] == 0 else replaced["base"]
        resolved = a.post(f"{API}/conflicts/resolve", headers=WRITE, json={
            "entity": "attachment", "key": attachment, "field": "base", "value": chosen,
            "versions": sorted(conflict),
        }).raise_for_status().json()
        assert not resolved["conflicts"]
        assert cloud.sync(stores[0])["uploaded"] == 1
        assert cloud.sync(stores[1])["downloaded"] == 1
        assert cloud.sync(stores[2])["downloaded"] == 5
        for client, store in zip(clients, stores):
            assert not client.get(f"{API}/status").raise_for_status().json()["conflicts"]
            state = client.get(note_url).raise_for_status().json()
            assert state["base"] == chosen and not state["readonly"]
            notes = pdf_note_text(client.get(f"{document}/pdf").raise_for_status().content)
            assert sorted(notes) == sorted(expected_notes if chosen == original_base else [])
            assert store.history[note_commit["id"]] == note_commit
            assert store.blob(original_base).read_bytes() == original
            assert store.blob(replaced["base"]).read_bytes() == replacement
            retry = cloud.sync(store)
            assert retry["uploaded"] == retry["downloaded"] == 0


def test_annotation_history_cannot_implicitly_choose_a_pdf_base(tmp_path):
    cloud = DavFolder()
    original = pdf_bytes("Last agreed PDF")
    original_base = hashlib.sha256(original).hexdigest()
    with ExitStack() as stack:
        apps = [create_app(tmp_path / name, run_worker=False) for name in ("a", "b")]
        stores = [app.state.library.store for app in apps]
        for store in stores:
            stack.callback(store.db.close)
        a, b = [stack.enter_context(TestClient(app)) for app in apps]
        attachment = import_pdf(a, original)
        for store in stores:
            cloud.sync(store)
        first = replace_pdf(a, attachment, original_base, pdf_bytes("PDF A")).raise_for_status().json()["base"]
        second = replace_pdf(b, attachment, original_base, pdf_bytes("PDF B")).raise_for_status().json()["base"]
        for store in (*stores, stores[0]):
            cloud.sync(store)
        conflict = stores[0].entity("attachment", attachment, include_versions=True)
        assert conflict["base"] == original_base and conflict["conflicts"]["base"]

        def note_on(base, text):
            return operation("annotation", new_id(), "data", {
                "attachment": attachment, "base": base, "page": 0, "type": "note",
                "rect": [45, 70, 65, 94], "text": text,
            })

        # Journal replay can receive a write to an alternate base even when the editor would refuse it.
        stores[1].commit([note_on(first, "Note recorded after both revisions were seen")])
        for store in reversed(stores):
            cloud.sync(store)
            assert store.entity("attachment", attachment, include_versions=True) == conflict

        a.post(f"{API}/conflicts/resolve", headers=WRITE, json={
            "entity": "attachment", "key": attachment, "field": "base", "value": second,
            "versions": conflict["field_versions"]["base"],
        }).raise_for_status()
        for store in stores:
            cloud.sync(store)
        selected = stores[0].entity("attachment", attachment, include_versions=True)
        assert selected["base"] == second and not selected["conflicts"]

        stores[1].commit([note_on(first, "Note recorded on the historical PDF")])
        for store in reversed(stores):
            cloud.sync(store)
            assert store.entity("attachment", attachment, include_versions=True) == selected

        replacement = stores[1].commit([
            operation("attachment", attachment, "base", first),
            note_on(second, "Note finalized in the same journal record as the replacement"),
        ])
        for store in reversed(stores):
            cloud.sync(store)
            current = store.entity("attachment", attachment, include_versions=True)
            assert current["base"] == first and not current["conflicts"]
            assert current["field_versions"]["base"] == [replacement["id"]]
            assert store.history[replacement["id"]] == replacement


def test_replacement_preserves_the_managed_pdf_if_it_was_edited_outside_elementley(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    original = pdf_bytes("Original")
    external = pdf_bytes("Outside edit")
    with TestClient(app) as client:
        attachment = import_pdf(client, original)
        path = library.projected_path(attachment)
        path.write_bytes(external)
        base = hashlib.sha256(original).hexdigest()
        response = replace_pdf(client, attachment, base, pdf_bytes("Replacement"))
        assert response.status_code == 400
        assert "external file was preserved" in response.json()["detail"]
        assert library.store.entity("attachment", attachment)["base"] == base
        assert path.read_bytes() == external

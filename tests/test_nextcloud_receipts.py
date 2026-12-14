from contextlib import closing
from copy import deepcopy
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from paper_library.api import create_app
from test_sync import DavFolder
from verify_windows_nextcloud_hosts import capture, compare_converged, prepare_home


def test_receipts_check_files_and_reject_duplicate_windows_hosts(tmp_path, monkeypatch):
    root = tmp_path / "editor fixture"
    prepare_home(root, "unit-fixture", "workstation", "workstation")
    with pytest.raises(ValueError, match="empty test home"):
        prepare_home(root, "different-fixture", "laptop", "laptop")
    monkeypatch.setattr("verify_windows_nextcloud_hosts.windows_identity", lambda _: {
        "system": "Windows", "release": "synthetic", "installation": "installed-a", "hardware": "machine-a",
    })
    app = create_app(root, run_worker=False)
    library = app.state.library
    with closing(library.store.db), TestClient(app, base_url="http://testserver/api/v1") as client:
        empty = capture(root, "empty", client)
        assert empty["changes"] == 0 and not empty["objects"]
        other_home = tmp_path / "another fixture"
        prepare_home(other_home, "unit-fixture", "workstation", "fresh")
        with pytest.raises(ValueError, match="marked disposable test home"):
            capture(other_home, "empty", client)

        collection = library.set_collection(None, "Fixture collection", None)["id"]
        writer = PdfWriter()
        writer.add_blank_page(350, 480)
        contents = BytesIO()
        writer.write(contents)
        archive = tmp_path / "fixture.pdf"
        archive.write_bytes(contents.getvalue())
        imported = library.import_pdf(archive, archive.name, collection)
        attachment = imported["attachment"]
        revision = library.attachment_state(attachment)[3]
        library.edit_annotation(attachment, None, {"page": 0, "type": "note", "text": "Offline fixture note",
                                                  "rect": [15, 20, 33, 38]}, revision)
        library.sync_state = "error"
        offline = capture(root, "offline", client)
        assert offline["unpublished"] > 0
        assert len(offline["projections"][f"pdf:{attachment}"]["annotations"]) == 1
        with pytest.raises(ValueError, match="successful sync"):
            capture(root, "converged", client)

        remote = DavFolder()
        result = remote.sync(library.store)
        library.store.mark_published(result["published"])
        library.sync_state = "ok"
        matched = capture(root, "converged", client)
        assert matched["unpublished"] == 0 and len(matched["indexed"]) == 1
        assert f"bib:{collection}" in matched["projections"]
        fresh_app = create_app(other_home, run_worker=False)
        joined = fresh_app.state.library
        with closing(joined.store.db), TestClient(fresh_app, base_url="http://testserver/api/v1") as fresh_client:
            assert remote.sync(joined.store)["downloaded"] == matched["changes"]
            joined.reconcile()
            joined.sync_state = "ok"
            restored = capture(other_home, "converged", fresh_client)
            assert restored["unpublished"] == 0 and restored["device"] != matched["device"]
            assert restored["journal"] == matched["journal"]
            assert restored["objects"] == matched["objects"]
            assert restored["projections"] == matched["projections"]
        object_file = library.store.blob(matched["objects"][0])
        object_file.write_bytes(b"Incorrect object")
        with pytest.raises(ValueError, match="does not match the SHA-256"):
            capture(root, "converged", client)

    laptop = dict(deepcopy(matched), role="laptop", device="1" * 32)
    fresh = dict(deepcopy(matched), role="fresh", device="2" * 32)
    with pytest.raises(ValueError, match="different hardware"):
        compare_converged([matched, laptop, fresh])
    laptop["windows"].update(installation="installed-b", hardware="machine-b")
    fresh["windows"].update(installation="installed-c", hardware="machine-c")
    compare_converged([matched, laptop, fresh])
    fresh["journal"] = "different journal"
    with pytest.raises(ValueError, match="differ in scope, journal"):
        compare_converged([matched, laptop, fresh])

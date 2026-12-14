import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from paper_library.api import create_app
from paper_library.store import Store
from test_workflows import fixture_pdf


WRITE = {"X-Paper-Library": "1"}
API = "/api/v1"


def test_reader_position_is_local_revision_specific_and_survives_restart(tmp_path):
    root = tmp_path / "device"
    original = fixture_pdf("Original page")
    app = create_app(root, run_worker=False)
    with closing(app.state.library.store.db), TestClient(app) as client:
        added = client.post(API + "/imports", headers=WRITE,
                            files={"file": ("paper.pdf", original, "application/pdf")}).raise_for_status().json()
        prefix = f"{API}/attachments/{added['attachment']}"
        snapshot = client.get(prefix + "/annotations").raise_for_status().json()
        position = {"base": snapshot["base"], "page": 0, "top": 213.0, "left": 44.0, "scale": 1.75, "observed_at": 200}
        assert snapshot["reading_position"] is None
        history_before = len(app.state.library.store.commits())

        assert client.put(prefix + "/reading-position", headers=WRITE, json=position).status_code == 204
        assert client.get(prefix + "/annotations").json()["reading_position"] == dict(position, zoom_mode="fixed", rotation=0)
        for invalid in (dict(position, top=-1), dict(position, top=True), dict(position, scale=3),
                        dict(position, scale=.49), dict(position, zoom_mode="fixed", scale=.49),
                        dict(position, zoom_mode="fit-width", scale=.09), dict(position, zoom_mode="fit-page", scale=2.51),
                        dict(position, zoom_mode="unexpected")):
            assert client.put(prefix + "/reading-position", headers=WRITE, json=invalid).status_code == 422
        for invalid_rotation in (-90, 45, 360, "90", 90.0, False, None):
            invalid = dict(position, rotation=invalid_rotation)
            assert client.put(prefix + "/reading-position", headers=WRITE, json=invalid).status_code == 422

        width = dict(position, zoom_mode="fit-width", scale=.35, rotation=90, observed_at=210)
        assert client.put(prefix + "/reading-position", headers=WRITE, json=width).status_code == 204
        assert client.get(prefix + "/annotations").json()["reading_position"] == width
        position = dict(width, zoom_mode="fit-page", scale=.1, rotation=180, observed_at=220)
        assert client.put(prefix + "/reading-position", headers=WRITE, json=position).status_code == 204
        old = dict(width, zoom_mode="fixed", scale=2.5, rotation=0, observed_at=100, top=0)
        assert client.put(prefix + "/reading-position", headers=WRITE, json=old).status_code == 204
        assert client.get(prefix + "/annotations").json()["reading_position"] == position
        assert len(app.state.library.store.commits()) == history_before
        article = client.get(f"{API}/articles/{added['id']}").raise_for_status().json()
        assert article["read"] is False and article["last_read_at"] is None

        note = {"page": 0, "type": "note", "rect": [10, 25, 30, 45], "text": "Same base, new annotation",
                "revision": snapshot["revision"]}
        annotated = client.post(prefix + "/annotations", headers=WRITE, json=note).raise_for_status().json()
        assert annotated["revision"] != snapshot["revision"]
        assert annotated["reading_position"] == position

        article = client.get(f"{API}/articles/{added['id']}").raise_for_status().json()
        trashed = client.put(f"{API}/articles/{article['id']}/trash", headers=WRITE,
                             json={"trashed": True, "expected_versions": article["field_versions"]["trashed"]})
        assert trashed.status_code == 200
        assert client.put(prefix + "/reading-position", headers=WRITE,
                          json=dict(position, observed_at=300, top=0, rotation=0)).status_code == 204
        assert client.get(prefix + "/annotations").json()["reading_position"] == position
        assert client.put(f"{API}/articles/{article['id']}/trash", headers=WRITE,
                          json={"trashed": False, "expected_versions": trashed.json()["field_versions"]["trashed"]}).is_success

    restarted = create_app(root, run_worker=False)
    with closing(restarted.state.library.store.db), TestClient(restarted) as client:
        assert client.get(prefix + "/annotations").raise_for_status().json()["reading_position"] == position
        replaced = client.post(prefix + "/replace", headers=WRITE, data={"expected_base": position["base"]},
                               files={"file": ("replacement.pdf", fixture_pdf("Replacement"), "application/pdf")})
        replacement_base = replaced.raise_for_status().json()["base"]
        assert replacement_base != position["base"]
        assert client.get(prefix + "/annotations").json()["reading_position"] is None
        assert client.put(prefix + "/reading-position", headers=WRITE, json=position).status_code == 409
        different = dict(position, base=replacement_base, top=17, rotation=270)
        assert client.put(prefix + "/reading-position", headers=WRITE, json=different).status_code == 204
        assert client.get(prefix + "/annotations").json()["reading_position"] == different

        restored = client.post(prefix + "/replace", headers=WRITE, data={"expected_base": replacement_base},
                               files={"file": ("paper.pdf", original, "application/pdf")})
        assert restored.raise_for_status().json()["base"] == position["base"]
        assert client.get(prefix + "/annotations").json()["reading_position"] == position


@pytest.mark.parametrize("has_zoom_mode", [False, True])
def test_reader_position_migrates_existing_database(tmp_path, has_zoom_mode):
    attachment, base = "a" * 32, "b" * 64
    with closing(sqlite3.connect(tmp_path / "library.sqlite")) as db, db:
        db.execute("""
            CREATE TABLE reader_positions(
                attachment TEXT NOT NULL, base TEXT NOT NULL, observed_at INTEGER NOT NULL,
                page INTEGER NOT NULL, top REAL NOT NULL, left REAL NOT NULL, scale REAL NOT NULL,
                PRIMARY KEY (attachment, base)
            )
        """)
        db.execute("INSERT INTO reader_positions VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (attachment, base, 100, 3, 240.0, 64.0, 1.75))
        if has_zoom_mode:
            db.execute("ALTER TABLE reader_positions ADD COLUMN zoom_mode TEXT NOT NULL DEFAULT 'fixed'")
            db.execute("UPDATE reader_positions SET zoom_mode='fit-page'")

    expected = {
        "base": base, "observed_at": 100, "page": 3, "top": 240.0, "left": 64.0, "scale": 1.75,
        "zoom_mode": "fit-page" if has_zoom_mode else "fixed", "rotation": 0,
    }
    store = Store(tmp_path)
    with closing(store.db):
        assert store.reader_position(attachment, base) == expected

    restarted = Store(tmp_path)
    with closing(restarted.db):
        assert restarted.reader_position(attachment, base) == expected

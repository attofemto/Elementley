import re
from contextlib import ExitStack, closing

import pytest
from fastapi.testclient import TestClient

from android.collection_icons import resources
from paper_library.api import create_app
from paper_library.library import Library
from paper_library.store import COLLECTION_ICONS, operation
from test_sync import DavFolder


API = "/api/v1"
WRITE = {"X-Paper-Library": "1"}


def test_android_collection_drawables_match_desktop_artwork():
    for path, content in resources():
        assert path.read_text(encoding="utf-8") == content, "Run python android/collection_icons.py"


def test_collection_icon_optional_edits_and_bundled_catalog(tmp_path):
    app = create_app(tmp_path / "library", run_worker=False)
    store = app.state.library.store
    with closing(store.db), TestClient(app) as client:
        legacy = client.post(API + "/collections", headers=WRITE, json={"name": "Earlier collection"})
        legacy = legacy.raise_for_status().json()
        assert legacy["icon"] is None
        assert store.entity("collection", legacy["id"], include_versions=True)["field_versions"]["icon"] == []

        created = client.post(API + "/collections", headers=WRITE, json={
            "name": "Optics", "parent_id": legacy["id"], "icon": "aperture",
        }).raise_for_status().json()
        key = created["id"]
        route = f"{API}/collections/{key}"
        assert created["icon"] == "aperture"
        original_versions = store.entity("collection", key, include_versions=True)["field_versions"]["icon"]
        old_client = client.patch(route, headers=WRITE, json={"name": "Photonics"}).raise_for_status().json()
        assert old_client["icon"] == "aperture"
        assert store.entity("collection", key, include_versions=True)["field_versions"]["icon"] == original_versions

        for value in ("invalid", "<svg onload='alert(1)'>", 12, ["atom"], ""):
            assert client.patch(route, headers=WRITE, json={"icon": value}).status_code == 400
        assert client.patch(route, headers=WRITE, json={"icon": None}).raise_for_status().json()["icon"] is None
        records = client.get(API + "/library").raise_for_status().json()["collections"]
        assert next(row for row in records if row["id"] == key)["icon"] is None

        module = client.get("/static/collection-icons.js").raise_for_status().text
        assert set(re.findall(r'^  \["([a-z-]+)",', module, re.MULTILINE)) == COLLECTION_ICONS
        license_response = client.get("/static/collection-icons.LICENSE.txt").raise_for_status().text
        assert "ISC License" in license_response and "Cole Bemis" in license_response


@pytest.mark.parametrize("order", [(0, 1, 0), (1, 0, 1)])
def test_collection_icons_sync_concurrent_choices_and_an_independent_rename(tmp_path, order):
    cloud = DavFolder()
    with ExitStack() as stack:
        devices = [Library(tmp_path / role) for role in ("first", "second", "fresh")]
        for device in devices:
            stack.callback(device.store.db.close)
        a, b, fresh = devices
        collection = a.set_collection(None, "Physics", None, icon="atom")["id"]
        assert cloud.sync(a.store)["uploaded"] == cloud.sync(b.store)["downloaded"] == 1
        a.set_collection(collection, "Physics", None, icon="microscope")
        b.set_collection(collection, "Experiments", None)
        for index in order:
            assert cloud.sync(devices[index].store)["status"] == "ok"
        for library in (a, b):
            row, = library.collections()
            assert row["name"] == "Experiments" and row["icon"] == "microscope" and not row["conflicts"]

        a.set_collection(collection, "Experiments", None, icon="orbit")
        b.set_collection(collection, "Experiments", None, icon="telescope")
        for index in order:
            assert cloud.sync(devices[index].store)["status"] == "ok"
        assert cloud.sync(fresh.store)["downloaded"] == 5
        for library in devices:
            row, = library.collections()
            assert row["name"] == "Experiments" and row["icon"] == "microscope"
            assert {item["value"] for item in row["conflicts"]["icon"]} == {"orbit", "telescope"}

        before = len(a.store.commits())
        with pytest.raises(ValueError, match="icon from the catalog"):
            a.store.commit([operation("collection", collection, "icon", "unknown")])
        assert len(a.store.commits()) == before

"""Tests for the live backend identity and read-only WebDAV settings probe."""

from base64 import b64encode
from contextlib import closing

import httpx
import pytest
from fastapi.testclient import TestClient

from paper_library import api
from paper_library.store import canonical, new_id
from paper_library.sync import probe_webdav
from test_sync import DavFolder


SETTINGS = "/api/v1/settings"
PROBE = SETTINGS + "/test-connection"
SHARE = "https://dav.example.test/cloud/index.php/s/test-share"
PUBLIC = "/cloud/public.php/dav/files/test-share"
ACCOUNT = "https://dav.example.test/storage/Elementley"
AMBIGUOUS = "https://dav.example.test/dav/s/library"
WRITE = {"X-Paper-Library": "1"}


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    folder, secrets, requests = DavFolder(), {}, []
    folder.folders.update({PUBLIC, httpx.URL(ACCOUNT).path, httpx.URL(AMBIGUOUS).path})

    def request(req):
        requests.append(req)
        assert req.method in {"PROPFIND", "GET"}
        return folder.request(req)

    def check(url, user, password):
        return probe_webdav(url, user, password, transport=httpx.MockTransport(request))

    monkeypatch.setattr(api, "probe_webdav", check)
    monkeypatch.setattr(api.keyring, "get_password", lambda service, name: secrets.get((service, name)))
    monkeypatch.setattr(api.keyring, "set_password",
                        lambda service, name, password: secrets.update({(service, name): password}))
    app = api.create_app(tmp_path, run_worker=False)
    library = app.state.library
    with closing(library.store.db), TestClient(app, headers=WRITE) as client:
        yield client, library, folder, requests, secrets


def test_settings_display_the_live_service_version(desktop):
    client, *_ = desktop
    active = client.get("/openapi.json").json()["info"]["version"]
    for path in (SETTINGS, "/api/v1/status", "/api/v1/health"):
        assert client.get(path).json()["backend_version"] == active
    assert client.patch(SETTINGS, json={"mirror_documents": False}).json()["backend_version"] == active


@pytest.mark.parametrize("url,login,root,mode", [
    (SHARE, "anonymous", PUBLIC, "share"),
    ("https://dav.example.test" + PUBLIC, "anonymous", PUBLIC, "share"),
    (ACCOUNT, "user", httpx.URL(ACCOUNT).path, "account"),
    (AMBIGUOUS, "user", httpx.URL(AMBIGUOUS).path, "account"),
])
def test_probe_before_saving_is_read_only_and_uses_correct_credentials(desktop, url, login, root, mode):
    client, library, folder, requests, secrets = desktop
    previous = client.get(SETTINGS).json()
    remote = new_id()
    folder.files[root + "/library.json"] = canonical({"format": 1, "library": remote})
    password = " spaces at both ends "
    response = client.post(PROBE, json={"webdav_url": url, "webdav_username": "user", "webdav_password": password})
    result = response.raise_for_status().json()
    assert result["mode"] == mode and result["library"] == "available"
    assert password not in response.text and "test-share" not in response.text and remote not in response.text
    assert [(r.method, r.url.path) for r in requests] == [("PROPFIND", root), ("GET", root + "/library.json")]
    assert requests[0].headers["Depth"] == "0"
    assert all(r.headers["X-Requested-With"] == "XMLHttpRequest" for r in requests)
    auth = "Basic " + b64encode(f"{login}:{password}".encode()).decode()
    assert all(r.headers["Authorization"] == auth for r in requests)
    assert not library.store.library_id and not library.store.history and not secrets
    assert client.get(SETTINGS).json() == previous


def test_same_folder_reuses_saved_password_but_never_for_different_target(desktop):
    client, library, folder, requests, secrets = desktop
    folder.files[PUBLIC + "/library.json"] = canonical({"format": 1, "library": new_id()})
    client.patch(SETTINGS, json={"webdav_url": SHARE, "webdav_username": "", "webdav_password": "saved"}).raise_for_status()
    assert len(secrets) == 1
    library.create_reference({"title": "Local record"})
    body = {"webdav_url": SHARE, "webdav_username": ""}
    response = client.post(PROBE, json=body)
    assert response.json()["library"] == "different"
    assert requests[0].headers["Authorization"] == "Basic " + b64encode(b"anonymous:saved").decode()
    folder.files[PUBLIC + "/library.json"] = canonical({"format": 1, "library": library.store.library_id})
    assert client.post(PROBE, json=body).json()["library"] == "same"
    folder.files.clear()
    assert client.post(PROBE, json=body).json()["library"] == "empty"
    requests.clear()
    for url in (SHARE + "2", "https://another.test/s/test-share", ACCOUNT):
        assert client.post(PROBE, json={"webdav_url": url, "webdav_username": "user"}).status_code == 400
    assert not requests
    assert list(secrets.values()) == ["saved"]


@pytest.mark.parametrize("invalid", [
    "https://user:password@dav.example.test/share", "http://dav.example.test/dav/folder",
    "https://dav.example.test/folder?token=redacted", "https://[malformed", "https://dav.example.test:99999/dav",
])
def test_invalid_destination_is_rejected_without_transmitting_or_saving(desktop, invalid):
    client, _, _, requests, secrets = desktop
    body = {"webdav_url": invalid, "webdav_username": "user", "webdav_password": "private"}
    for response in (client.post(PROBE, json=body), client.patch(SETTINGS, json=body)):
        assert response.status_code == 400
        assert invalid not in response.text and "private" not in response.text
    assert not requests and not secrets


def test_probe_no_redirect_and_errors_hide_share_address(desktop, monkeypatch):
    client, _, _, requests, secrets = desktop
    body = {"webdav_url": SHARE, "webdav_password": "secret-password"}
    for code in (302, 401, 403, 404):
        def deny(req):
            requests.append(req)
            return httpx.Response(code, headers={"Location": "https://other.invalid/private"})

        monkeypatch.setattr(api, "probe_webdav", lambda *args: probe_webdav(*args, transport=httpx.MockTransport(deny)))
        response = client.post(PROBE, json=body)
        assert response.status_code == 502 and str(code) in response.text
        assert "secret-password" not in response.text and "test-share" not in response.text
        assert len(requests) == 1 and requests[0].url.host == "dav.example.test"
        requests.clear()
    assert not secrets

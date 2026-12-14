import json
from urllib.parse import parse_qs

import httpx
import keyring
from fastapi.testclient import TestClient

from paper_library import api
from paper_library.migration import OAuthSession


ROUTE = "/api/v1/migration"
WRITE = {"X-Paper-Library": "1"}


def fake_provider(monkeypatch, refresh_grants):
    def handle(request):
        assert request.url.host == "api.mendeley.com"
        if request.url.path == "/oauth/token":
            query = parse_qs(request.content.decode())
            if query["grant_type"] == ["refresh_token"]:
                refresh_grants.extend(query["refresh_token"])
                return httpx.Response(200, json={"access_token": "fixture-next-access",
                                                  "refresh_token": "fixture-rotated-refresh"})
            return httpx.Response(200, json={"access_token": "fixture-access", "refresh_token": "fixture-refresh"})
        assert request.url.path in {"/files", "/annotations"}
        assert request.headers["Authorization"].startswith("Bearer fixture-")
        return httpx.Response(200, json=[])

    def session(*args, **kwargs):
        return OAuthSession(*args, **kwargs, transport=httpx.MockTransport(handle))

    monkeypatch.setattr(api, "OAuthSession", session)


def sign_in(client, *, remember=True):
    response = client.post(ROUTE + "/connect", json={"client_id": "fixture-app", "client_secret": "fixture-secret",
                                                     "remember": remember}).raise_for_status()
    state = parse_qs(httpx.URL(response.json()["authorization_url"]).query.decode())["state"][0]
    callback = client.get(ROUTE + "/callback", params={"state": state, "code": "fixture-code"}).raise_for_status()
    for value in ("fixture-secret", "fixture-access", "fixture-refresh"):
        assert value not in response.text and value not in callback.text
    return state


def test_remembered_mendeley_survives_apply_and_restart_then_disconnects(tmp_path, monkeypatch):
    root = tmp_path / "device"
    vault = {(f"Elementley {root}", "nextcloud-account"): "nextcloud-fixture"}
    monkeypatch.setattr(keyring, "get_password", lambda service, account: vault.get((service, account)))
    monkeypatch.setattr(keyring, "set_password", lambda service, account, secret: vault.__setitem__((service, account), secret))
    monkeypatch.setattr(keyring, "delete_password", lambda service, account: vault.pop((service, account)))
    grants = []
    fake_provider(monkeypatch, grants)
    credential = (f"Elementley {root} Mendeley", "OAuth")
    with TestClient(api.create_app(root, run_worker=False), headers=WRITE) as initial:
        state = sign_in(initial, remember=False)
        assert not initial.get(ROUTE + "/status").json().get("remembered")
        assert initial.post(ROUTE + "/remember").raise_for_status().json()["remembered"]
        signin = initial.get(ROUTE + "/status").raise_for_status()
        assert signin.json()["remembered"] and "fixture-refresh" not in signin.text
        assert json.loads(vault[credential]) == {
            "client_id": "fixture-app", "client_secret": "fixture-secret", "refresh_token": "fixture-refresh",
        }
        preview = initial.post(ROUTE + "/preview", json={"scope": "attachments"}).raise_for_status().json()
        initial.post(ROUTE + "/apply", json={"preview_id": preview["preview_id"]}).raise_for_status()
        assert initial.get(ROUTE + "/status").json()["remembered"]
        assert not initial.get(ROUTE + "/status").json()["has_preview"]
        assert not grants
    with TestClient(api.create_app(tmp_path / "other", run_worker=False), headers=WRITE) as other:
        assert not other.get(ROUTE + "/status").json()["connected"]
    with TestClient(api.create_app(root, run_worker=False), headers=WRITE) as restored:
        status = restored.get(ROUTE + "/status").raise_for_status().json()
        assert status["connected"] and status["remembered"]
        assert not grants
        restored.post(ROUTE + "/preview", json={"scope": "attachments"}).raise_for_status()
        assert grants == ["fixture-refresh"]
        assert json.loads(vault[credential])["refresh_token"] == "fixture-rotated-refresh"
        restored.post(ROUTE + "/disconnect").raise_for_status()
        assert credential not in vault
        assert restored.get(ROUTE + "/callback", params={"state": state, "code": "fixture-code"}).status_code == 400
    with TestClient(api.create_app(root, run_worker=False), headers=WRITE) as reopened:
        status = reopened.get(ROUTE + "/status").json()
        assert not status["connected"] and "remembered" not in status
    assert list(vault.values()) == ["nextcloud-fixture"]


def test_credential_write_failure_keeps_current_sign_in_available(tmp_path, monkeypatch):
    monkeypatch.setattr(keyring, "get_password", lambda *_: None)
    def unavailable(*_):
        raise keyring.errors.PasswordSetError("private credential subsystem details")
    monkeypatch.setattr(keyring, "set_password", unavailable)
    fake_provider(monkeypatch, [])
    with TestClient(api.create_app(tmp_path, run_worker=False), headers=WRITE) as client:
        sign_in(client)
        first = client.get(ROUTE + "/status").json()
        assert first["connected"] and first["remember_error"] and "remembered" not in first
        preview = client.post(ROUTE + "/preview", json={"scope": "attachments"}).raise_for_status().json()
        client.post(ROUTE + "/apply", json={"preview_id": preview["preview_id"]}).raise_for_status()
        assert client.get(ROUTE + "/status").json()["connected"]

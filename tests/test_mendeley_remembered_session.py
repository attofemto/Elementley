from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from paper_library.migration import API_ORIGIN, MendeleyError, OAuthSession


CALLBACK = "http://127.0.0.1:8765/api/v1/migration/callback"
DOCUMENTS = f"{API_ORIGIN}/documents"


def credentials(refresh_token):
    return {"client_id": "fixture-client", "client_secret": "fixture-secret", "refresh_token": refresh_token}


def test_restored_oauth_session_refreshes_lazily_and_reports_rotation():
    operations = []
    saved = []

    def serve(request):
        operations.append((request.method, request.url.path))
        if request.url.path == "/oauth/token":
            assert request.headers["Authorization"].startswith("Basic ")
            assert parse_qs(request.content.decode()) == {
                "grant_type": ["refresh_token"], "redirect_uri": [CALLBACK], "refresh_token": ["original-refresh"],
            }
            return httpx.Response(200, json={"access_token": "fixture-access", "refresh_token": "rotated-refresh"})
        assert request.url.path == "/documents"
        assert request.headers["Authorization"] == "Bearer fixture-access"
        return httpx.Response(200, json=[])

    session = OAuthSession("fixture-client", "fixture-secret", CALLBACK, transport=httpx.MockTransport(serve),
                           remembered_refresh_token="original-refresh", on_credentials=saved.append)
    assert session.connected
    assert not session.pending
    assert session.remembered_credentials() == credentials("original-refresh")
    assert operations == saved == []

    with session._client() as client:
        assert session._get(client, DOCUMENTS, "document").json() == []
        assert session._get(client, DOCUMENTS, "document").json() == []

    assert operations == [("POST", "/oauth/token"), ("GET", "/documents"), ("GET", "/documents")]
    assert saved == [credentials("rotated-refresh")]
    assert session.remembered_credentials() == credentials("rotated-refresh")


def test_oauth_code_exchange_reports_credentials_only_after_authorization():
    saved = []

    def serve(request):
        assert request.url.path == "/oauth/token"
        assert parse_qs(request.content.decode())["code"] == ["fixture-code"]
        return httpx.Response(200, json={"access_token": "fixture-access", "refresh_token": "first-refresh"})

    session = OAuthSession("fixture-client", "fixture-secret", CALLBACK, transport=httpx.MockTransport(serve),
                           on_credentials=saved.append)
    authorization = session.authorization_url()
    state = parse_qs(urlsplit(authorization).query)["state"][0]
    assert session.pending and not session.connected
    assert session.remembered_credentials() is None
    assert saved == []

    session.authorize("fixture-code", state)

    assert session.connected and not session.pending
    assert saved == [credentials("first-refresh")]
    assert session.remembered_credentials() == credentials("first-refresh")


def test_refresh_without_replacement_keeps_previous_remembered_credentials():
    saved = []

    def serve(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "fixture-access"})
        assert request.headers["Authorization"] == "Bearer fixture-access"
        return httpx.Response(200, json=[])

    session = OAuthSession("fixture-client", "fixture-secret", CALLBACK, transport=httpx.MockTransport(serve),
                           remembered_refresh_token="original-refresh", on_credentials=saved.append)
    with session._client() as client:
        session._get(client, DOCUMENTS, "document")

    assert session.remembered_credentials() == credentials("original-refresh")
    assert saved == []


def test_remember_signin_saves_active_credentials_and_later_rotations():
    saved = []
    exchanges = []

    def serve(request):
        if request.url.path == "/oauth/token":
            grant = parse_qs(request.content.decode())["grant_type"][0]
            exchanges.append(grant)
            if grant == "authorization_code":
                return httpx.Response(200, json={"access_token": "fixture-access", "refresh_token": "initial-refresh",
                                                 "expires_in": 0})
            return httpx.Response(200, json={"access_token": "updated-access", "refresh_token": "rotated-refresh"})
        assert request.headers["Authorization"] == "Bearer updated-access"
        return httpx.Response(200, json=[])

    session = OAuthSession("fixture-client", "fixture-secret", CALLBACK, transport=httpx.MockTransport(serve))
    state = parse_qs(urlsplit(session.authorization_url()).query)["state"][0]
    with pytest.raises(MendeleyError, match="Sign in to Mendeley again"):
        session.remember_signin(saved.append)
    assert saved == exchanges == []

    session.authorize("fixture-code", state)
    session.remember_signin(saved.append)
    assert exchanges == ["authorization_code"]
    assert saved == [credentials("initial-refresh")]

    with session._client() as client:
        session._get(client, DOCUMENTS, "document")
    assert exchanges == ["authorization_code", "refresh_token"]
    assert saved == [credentials("initial-refresh"), credentials("rotated-refresh")]


@pytest.mark.parametrize("remembered_token", [None, "original-refresh"])
def test_disconnect_clears_credentials_callback_and_oauth_state(remembered_token):
    def unexpected_request(_):
        pytest.fail("unexpected Mendeley API request")

    saved = []
    session = OAuthSession("fixture-client", "fixture-secret", CALLBACK, transport=httpx.MockTransport(unexpected_request),
                           remembered_refresh_token=remembered_token, on_credentials=saved.append)
    state = parse_qs(urlsplit(session.authorization_url()).query)["state"][0] if remembered_token is None else None
    session.disconnect()

    assert not session.connected and not session.pending
    assert session.remembered_credentials() is None
    assert session._on_credentials is None
    assert session._client_id == session._client_secret == ""
    if state is not None:
        with pytest.raises(MendeleyError, match="expired"):
            session.authorize("fixture-code", state)
    with session._client() as client, pytest.raises(MendeleyError, match="Sign in"):
        session._get(client, DOCUMENTS, "document")
    assert saved == []

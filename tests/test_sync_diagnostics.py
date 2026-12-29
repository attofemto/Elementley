"""Transport diagnostics use only synthetic failures and never send a live request."""

import errno
import socket
import ssl
import traceback

import httpx
import pytest

from paper_library.sync import SyncError, probe_webdav


_HOST = "private.example.test"
_TOKEN = "fixture-share-token"
_USER = "fixture-username"
_PASSWORD = "fixture-app-password"
_URL = f"https://{_HOST}/s/{_TOKEN}"
_SENSITIVE = f"https://{_USER}:{_PASSWORD}@{_HOST}/s/{_TOKEN}"


def diagnostic(handler, url=_URL):
    with pytest.raises(SyncError) as failure:
        probe_webdav(url, _USER, _PASSWORD, transport=httpx.MockTransport(handler))
    rendered = "".join(traceback.format_exception(failure.value))
    for private in (_HOST, _TOKEN, _USER, _PASSWORD):
        assert private not in rendered
    return str(failure.value)


@pytest.mark.parametrize(("cause", "expected"), [
    (socket.gaierror(socket.EAI_NONAME, _SENSITIVE), "DNS"),
    (ConnectionRefusedError(errno.ECONNREFUSED, _SENSITIVE), "refused"),
    (OSError(errno.EHOSTUNREACH, _SENSITIVE), "unreachable"),
    (OSError(10051, _SENSITIVE), "unreachable"),
    (OSError(10061, _SENSITIVE), "refused"),
    (ssl.SSLError(1, _SENSITIVE), "TLS handshake"),
    (ssl.SSLCertVerificationError(1, _SENSITIVE), "certificate authority"),
    (ssl.SSLCertVerificationError(1, "Hostname mismatch " + _SENSITIVE), "hostname"),
    (ssl.SSLCertVerificationError(1, "certificate has expired " + _SENSITIVE), "clock"),
])
def test_nested_socket_and_certificate_errors_are_actionable_and_private(cause, expected):
    def connect(request):
        try:
            raise OSError(_SENSITIVE) from cause
        except OSError as underlying:
            raise httpx.ConnectError(_SENSITIVE, request=request) from underlying

    message = diagnostic(connect)
    assert expected in message
    if expected == "DNS":
        assert "Tailscale" in message


@pytest.mark.parametrize(("kind", "detail", "expected"), [
    (httpx.ConnectTimeout, "", "Connecting timed out"),
    (httpx.ReadTimeout, "", "Reading"),
    (httpx.WriteTimeout, "", "Sending"),
    (httpx.PoolTimeout, "", "free connection"),
    (httpx.ProxyError, "", "proxy"),
    (httpx.RemoteProtocolError, "", "interrupted"),
    (httpx.ReadError, "", "interrupted"),
    (httpx.ConnectError, "getaddrinfo failed", "DNS"),
    (httpx.ConnectError, "[WinError 10061]", "refused"),
    (httpx.ConnectError, "[SSL: CERTIFICATE_VERIFY_FAILED] IP address mismatch", "hostname"),
    (httpx.ConnectError, "certificate verify failed", "certificate authority"),
    (httpx.ConnectError, "", "server address"),
    (httpx.TransportError, "", "retry"),
])
def test_httpx_errors_with_no_original_exception(kind, detail, expected):
    def fail(request):
        raise kind(f"{detail} {_SENSITIVE}", request=request)

    message = diagnostic(fail)
    assert message.startswith("Could not finish the Nextcloud exchange.")
    assert expected in message


@pytest.mark.parametrize(("status", "expected"), [
    (200, "WebDAV"), (302, "redirected"), (401, "share password"), (403, "permissions"),
    (404, "folder URL"), (405, "WebDAV"), (407, "proxy"), (423, "locked"), (429, "limiting"), (502, "gateway"),
])
def test_server_response_is_distinct_from_connection_failure(status, expected):
    message = diagnostic(lambda request: httpx.Response(status, text=_SENSITIVE))
    assert f"HTTP {status}" in message
    assert expected in message and "Could not finish the Nextcloud exchange" not in message


@pytest.mark.parametrize(("kind", "expected"), [
    (httpx.InvalidURL, "proxy"),
    (ValueError, "proxy"),
    (ImportError, "proxy"),
    (FileNotFoundError, "certificate bundle"),
])
def test_invalid_client_configuration_never_echoes_proxy_or_certificate_path(monkeypatch, kind, expected):
    def broken_client(**kwargs):
        raise kind(_SENSITIVE)

    monkeypatch.setattr(httpx, "Client", broken_client)
    assert expected in diagnostic(None)


def test_invalid_folder_url_does_not_expose_input_or_connect():
    def unexpected(request):
        pytest.fail("A malformed URL should fail before connecting")

    assert "WebDAV folder URL" in diagnostic(unexpected, "https://[" + _SENSITIVE)

import hashlib
import logging
from io import BytesIO

import httpx
import pytest
from pypdf import PdfWriter

from paper_library.mendeley_download import MendeleyDownloadError, stage_mendeley_pdf


FILE_ID = "76d0efcb-2690-507f-07b7-21234c617b03"
SIGNED_PATH = "/original.pdf?Signature=fixture%2Fsignature%3D"
STORAGE_HOST = "mendeley-files.s3.amazonaws.com"
SIGNED_URL = f"https://{STORAGE_HOST}{SIGNED_PATH}"


def pdf_bytes(*, locked=False):
    writer = PdfWriter()
    writer.add_blank_page(450, 600)
    if locked:
        writer.encrypt("fixture password")
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


def file_redirect(_path, location=SIGNED_URL):
    return httpx.Response(303, headers={"Location": location})


@pytest.mark.parametrize("origin,prefix,locked", [
    (f"https://{STORAGE_HOST}", "", False),
    ("https://downloads.mendeley.com", "", True),
    ("https://other-bucket.s3.eu-west-1.amazonaws.com", "", False),
    ("https://s3.amazonaws.com", "/another-bucket", False),
    ("https://s3.eu-west-1.amazonaws.com", "/another-bucket", False),
    ("https://other-bucket.s3-us-west-2.amazonaws.com", "", False),
    ("https://other-bucket.s3.dualstack.eu-west-1.amazonaws.com", "", False),
    ("https://s3-fips.dualstack.us-east-1.amazonaws.com", "/another-bucket", False),
    ("https://other-bucket.s3-accelerate.dualstack.amazonaws.com", "", False),
    ("https://other-bucket.s3.cn-north-1.amazonaws.com.cn", "", False),
    ("https://s3.eu-west-1.amazonaws.com:443", "/another-bucket", False),
    ("http://s3-eu-west-1.amazonaws.com", "/another-bucket", False),
])
def test_stages_verified_original_and_separates_credentials(tmp_path, caplog, origin, prefix, locked):
    contents = pdf_bytes(locked=locked)
    host = httpx.URL(origin).host
    signed_url = f"{origin}{prefix}{SIGNED_PATH}"
    requests = []

    def api_request(request):
        assert request.url.host == "api.mendeley.com"
        assert request.url.path == f"/files/{FILE_ID}"
        assert request.headers["Authorization"] == "Bearer fixture-token"
        requests.append("api")
        return httpx.Response(303, headers={"Location": signed_url, "Set-Cookie": "fixture=private"})

    def storage_request(request):
        assert request.method == "GET"
        assert request.url.scheme == "https"
        assert request.url.host == host
        assert request.url.raw_path == (prefix + SIGNED_PATH).encode()
        assert "Authorization" not in request.headers
        assert "Cookie" not in request.headers
        assert "Referer" not in request.headers
        assert request.headers["Accept-Encoding"] == "identity"
        requests.append("storage")
        return httpx.Response(200, stream=httpx.ByteStream(contents))

    caplog.set_level(logging.INFO, logger="httpx")
    with httpx.Client(base_url="https://api.mendeley.com", headers={"Authorization": "Bearer fixture-token"},
                      follow_redirects=False, transport=httpx.MockTransport(api_request)) as client:
        with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=client.get,
                                expected_sha1=hashlib.sha1(contents, usedforsecurity=False).hexdigest().upper(),
                                expected_size=len(contents), storage_transport=httpx.MockTransport(storage_request)) as path:
            assert path.parent.parent == tmp_path
            assert path.read_bytes() == contents
    assert requests == ["api", "storage"]
    assert list(tmp_path.iterdir()) == []
    assert signed_url not in caplog.text
    assert "fixture-token" not in caplog.text


@pytest.mark.parametrize("file_id,metadata", [
    ("../../documents", {}), ("bad%2Fid", {}), ("", {}),
    (FILE_ID, {"expected_sha1": "not a checksum"}),
    (FILE_ID, {"expected_size": True}), (FILE_ID, {"expected_size": 0}),
])
def test_rejects_bad_file_metadata_before_any_request(tmp_path, file_id, metadata):
    with pytest.raises(MendeleyDownloadError, match="Invalid"):
        with stage_mendeley_pdf(file_id, tmp_path, get_redirect=lambda _: pytest.fail("unexpected API request"),
                                **metadata):
            pytest.fail("unexpected staged file")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("location", [
    None,
    "http://mendeley-files.s3.amazonaws.com:80/file?Signature=private",
    "http://downloads.mendeley.com/file?Signature=private",
    "http://mendeley-files.s3.amazonaws.com/../file?Signature=private",
    "https://mendeley-files.s3.amazonaws.com.attacker.invalid/file?Signature=private",
    "https://mendeley-files.s3.amazonaws.com:444/file?Signature=private",
    "https://private@mendeley-files.s3.amazonaws.com/file",
    "https://@mendeley-files.s3.amazonaws.com/file",
    "https://mendeley-files.s3.amazonaws.com/file#private",
    "https://mendeley-files.s3-website-us-east-1.amazonaws.com/file?Signature=private",
    "https://bucket.vpce-1234.s3.us-east-1.vpce.amazonaws.com/file?Signature=private",
    "https://xn--invalid123.example/file?Signature=private",
    "https://127.0.0.1/file?Signature=private",
    "https://api.mendeley.com/files/other?Signature=private",
    "//downloads.mendeley.com/file?Signature=private",
    "/file?Signature=private",
])
def test_rejects_unexpected_destination_without_exposing_location(tmp_path, location):
    def api_request(_):
        return httpx.Response(303, headers={"Location": location} if location else {})

    def storage_request(_):
        pytest.fail("unexpected storage request")

    with pytest.raises(MendeleyDownloadError, match="invalid|unexpected") as error:
        with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=api_request,
                                storage_transport=httpx.MockTransport(storage_request)):
            pytest.fail("unexpected staged file")
    assert "private" not in str(error.value)
    assert (error.value.stage, error.value.status) == ("api", None)
    assert list(tmp_path.iterdir()) == []


def test_rejection_reports_only_category_and_safe_hostname(tmp_path):
    def api_request(_):
        return file_redirect(_, "https://unknown-storage.example/private-path?Signature=private-token")

    with pytest.raises(MendeleyDownloadError, match=r"unrecognized storage host, host unknown-storage\.example") as error:
        with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=api_request):
            pytest.fail("unexpected staged file")
    assert "private-path" not in str(error.value)
    assert "private-token" not in str(error.value)
    assert "https://" not in str(error.value)


@pytest.mark.parametrize("origin,method,bearer,allowed", [
    ("https://api.mendeley.com", "GET", True, True),
    ("https://api.mendeley.com", "GET", False, False),
    ("https://api.mendeley.com", "POST", True, False),
    ("https://other-origin.example", "GET", True, False),
])
def test_only_authenticated_api_request_can_resolve_relative_location(tmp_path, origin, method, bearer, allowed):
    contents = pdf_bytes()

    def api_request(path):
        request = httpx.Request(method, origin + path, headers={"Authorization": "Bearer fixture-token"} if bearer else {})
        return httpx.Response(303, headers={"Location": SIGNED_PATH}, request=request)

    def storage_request(request):
        assert allowed
        assert request.url.host == "api.mendeley.com"
        assert request.url.raw_path == SIGNED_PATH.encode()
        assert "Authorization" not in request.headers
        return httpx.Response(200, content=contents)

    stage = stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=api_request,
                               storage_transport=httpx.MockTransport(storage_request))
    if allowed:
        with stage as path:
            assert path.read_bytes() == contents
    else:
        with pytest.raises(MendeleyDownloadError, match="unverified relative location"):
            with stage:
                pytest.fail("unexpected staged file")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("size_adjustment,checksum,expected_error", [
    (-1, None, "size"), (1, None, "size"), (0, "1" * 40, "checksum"),
])
def test_rejects_mismatched_metadata_and_cleans_stage(tmp_path, size_adjustment, checksum, expected_error):
    contents = pdf_bytes()
    storage = httpx.MockTransport(lambda _: httpx.Response(200, content=contents))
    with pytest.raises(MendeleyDownloadError, match=expected_error):
        with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=file_redirect, storage_transport=storage,
                                expected_sha1=checksum, expected_size=len(contents) + size_adjustment):
            pytest.fail("unexpected staged file")
    assert list(tmp_path.iterdir()) == []


def test_opt_in_stages_authenticated_pdf_despite_catalog_sha1_mismatch(tmp_path):
    contents = pdf_bytes()
    storage = httpx.MockTransport(lambda _: httpx.Response(200, content=contents))
    with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=file_redirect, storage_transport=storage,
                            expected_size=len(contents), expected_sha1="1" * 40,
                            allow_catalog_sha1_mismatch=True) as staged:
        assert staged.read_bytes() == contents
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("bad_pdf,size_adjustment,expected_error", [
    (False, -1, "size"), (False, 1, "size"), (True, 0, "readable PDF"),
])
def test_allowing_catalog_sha1_mismatch_still_checks_size_and_pdf(tmp_path, bad_pdf, size_adjustment, expected_error):
    contents = b"%PDF-1.6\nNot a valid PDF" if bad_pdf else pdf_bytes()
    storage = httpx.MockTransport(lambda _: httpx.Response(200, content=contents))
    with pytest.raises(MendeleyDownloadError, match=expected_error):
        with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=file_redirect, storage_transport=storage,
                                expected_size=len(contents) + size_adjustment, expected_sha1="1" * 40,
                                allow_catalog_sha1_mismatch=True):
            pytest.fail("unexpected staged file")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("status", [200, 302, 404])
def test_api_must_return_303(tmp_path, status):
    def api_request(_):
        return httpx.Response(status, headers={"Location": SIGNED_URL}, text="private API response")

    with pytest.raises(MendeleyDownloadError, match=f"HTTP {status}") as error:
        with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=api_request):
            pytest.fail("unexpected staged file")
    assert "private" not in str(error.value)
    assert (error.value.stage, error.value.status) == ("api", status)
    assert list(tmp_path.iterdir()) == []


def test_provider_exception_keeps_only_api_stage_and_status(tmp_path):
    class ProviderError(ValueError):
        status = 403

    def api_request(_):
        raise ProviderError("provider failure mentioning a private bearer token")

    with pytest.raises(MendeleyDownloadError, match="HTTP 403") as error:
        with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=api_request):
            pytest.fail("unexpected staged file")
    assert (error.value.stage, error.value.status) == ("api", 403)
    assert "private" not in str(error.value)
    assert error.value.__suppress_context__


def test_storage_redirect_is_not_followed(tmp_path):
    requests = []

    def storage_request(request):
        requests.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://invalid.test/file?Signature=private"})

    with pytest.raises(MendeleyDownloadError, match="HTTP 302") as error:
        with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=file_redirect,
                                storage_transport=httpx.MockTransport(storage_request)):
            pytest.fail("unexpected staged file")
    assert requests == [STORAGE_HOST]
    assert "private" not in str(error.value)
    assert (error.value.stage, error.value.status) == ("storage", 302)
    assert list(tmp_path.iterdir()) == []


def test_interrupted_stream_redacts_error_and_cleans_stage(tmp_path):
    class InterruptedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"%PDF-1.6\n" + b"a" * 65536
            raise httpx.ReadError(f"private error accessing {SIGNED_URL}")

    storage = httpx.MockTransport(lambda _: httpx.Response(200, stream=InterruptedStream()))
    with pytest.raises(MendeleyDownloadError, match="Could not finish") as error:
        with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=file_redirect, storage_transport=storage):
            pytest.fail("unexpected staged file")
    assert "private" not in str(error.value)
    assert error.value.__suppress_context__
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("contents", [b"<html>Missing file</html>", b"%PDF-1.6\nThis is not a PDF"])
def test_invalid_pdf_cleans_stage_even_with_correct_checksum(tmp_path, contents):
    storage = httpx.MockTransport(lambda _: httpx.Response(200, content=contents))
    with pytest.raises(MendeleyDownloadError, match="readable PDF"):
        with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=file_redirect, storage_transport=storage,
                                expected_sha1=hashlib.sha1(contents, usedforsecurity=False).hexdigest()):
            pytest.fail("unexpected staged file")
    assert list(tmp_path.iterdir()) == []


def test_staged_file_is_removed_when_caller_fails(tmp_path):
    storage = httpx.MockTransport(lambda _: httpx.Response(200, content=pdf_bytes()))
    with pytest.raises(RuntimeError, match="copy failed"):
        with stage_mendeley_pdf(FILE_ID, tmp_path, get_redirect=file_redirect, storage_transport=storage) as path:
            assert path.is_file()
            raise RuntimeError("copy failed")
    assert list(tmp_path.iterdir()) == []

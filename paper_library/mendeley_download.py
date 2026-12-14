"""Stage original PDFs returned by Mendeley's signed file download URLs."""

import hashlib
import re
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx
from pypdf import PdfReader
from pypdf.errors import PdfReadError, PyPdfError


_FILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_SHA1 = re.compile(r"[0-9a-fA-F]{40}")
_API_ORIGIN = "https://api.mendeley.com"
_DOWNLOAD_HOST = "downloads.mendeley.com"
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DNS_HOST = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})+")
_AWS_REGION = r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+"
# Public S3 REST endpoints. AWS website endpoints and private-link endpoints use different names.
_S3_REST_HOST = re.compile(
    rf"(?:{_DNS_LABEL}\.)*s3(?:(?:-fips)?\.(?:dualstack\.)?{_AWS_REGION}|-{_AWS_REGION})?\.amazonaws\.com(?:\.cn)?"
)
_S3_ACCELERATE_HOST = re.compile(rf"(?:{_DNS_LABEL}\.)+s3-accelerate(?:\.dualstack)?\.amazonaws\.com")
_TIMEOUT = httpx.Timeout(60, connect=10).as_dict()


class MendeleyDownloadError(ValueError):
    """The attachment could not be retrieved or verified."""

    def __init__(self, message: str, *, stage: str | None = None, status: int | None = None):
        super().__init__(message)
        self.stage = stage
        self.status = status


def _unexpected_destination(reason: str, host: str = "") -> MendeleyDownloadError:
    safe_host = host if len(host) <= 253 and _DNS_HOST.fullmatch(host) else "unavailable"
    return MendeleyDownloadError(
        f"Mendeley returned an unexpected original PDF destination ({reason}, host {safe_host}).", stage="api",
    )


def _validate_location(response: httpx.Response, location: str, file_path: str) -> httpx.URL:
    try:
        url = httpx.URL(location)
        host = url.raw_host.decode("ascii")
        parts = urlsplit(location)
    except (httpx.InvalidURL, ValueError):
        raise _unexpected_destination("invalid URL") from None
    if "@" in parts.netloc or "\\" in location or "#" in location:
        raise _unexpected_destination("userinfo, backslash, or fragment", host)
    if not url.scheme and not host and not parts.netloc and not location.startswith("//"):
        try:
            request = response.request
        except RuntimeError:
            raise _unexpected_destination("unverified relative location") from None
        if (request.method != "GET" or request.url != httpx.URL(_API_ORIGIN + file_path)
                or not request.headers.get("Authorization", "").startswith("Bearer ")):
            raise _unexpected_destination("unverified relative location", request.url.raw_host.decode("ascii"))
        return request.url.join(url)
    is_s3 = bool(_S3_REST_HOST.fullmatch(host) or _S3_ACCELERATE_HOST.fullmatch(host))
    if is_s3 and url.scheme == "http" and parts.netloc.lower() == host:
        # S3 presigning covers method, authority, path and query without including the scheme.
        raw_target = (parts.path or "/") + ("?" + parts.query if "?" in location else "")
        upgraded = url.copy_with(scheme="https")
        if upgraded.raw_path != raw_target.encode("ascii"):
            raise _unexpected_destination("signed path or query changed during HTTPS upgrade", host)
        return upgraded
    if url.scheme != "https" or url.port is not None:
        raise _unexpected_destination("HTTPS with the default port required", host)
    if host != _DOWNLOAD_HOST and not is_s3:
        raise _unexpected_destination("unrecognized storage host", host)
    return url


def _file_location(file_id: str, get_redirect: Callable[[str], httpx.Response]) -> httpx.URL:
    file_path = f"/files/{file_id}"
    try:
        response = get_redirect(file_path)
    except (httpx.HTTPError, ValueError) as error:
        status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else getattr(error, "status", None)
        if type(status) is int and 100 <= status <= 599:
            raise MendeleyDownloadError(f"Mendeley did not return an original PDF link (HTTP {status}).",
                                       stage="api", status=status) from None
        raise MendeleyDownloadError("Could not request the original PDF from Mendeley.", stage="api") from None
    with closing(response):
        if response.status_code != 303:
            raise MendeleyDownloadError(f"Mendeley did not return an original PDF link (HTTP {response.status_code}).",
                                       stage="api", status=response.status_code)
        locations = response.headers.get_list("Location")
        if len(locations) != 1 or not locations[0] or any(ord(char) < 33 or ord(char) > 126 for char in locations[0]):
            raise MendeleyDownloadError("Mendeley returned an invalid original PDF link.", stage="api")
        return _validate_location(response, locations[0], file_path)


def _download(url: httpx.URL, target: Path, expected_sha1: str | None, expected_size: int | None,
              transport: httpx.BaseTransport | None, *, allow_catalog_sha1_mismatch: bool) -> None:
    # A transport sends only this GET and avoids logging the short-lived signed URL through Client.
    request = httpx.Request("GET", url, headers={"Accept-Encoding": "identity"},
                            extensions={"timeout": _TIMEOUT})
    digest = hashlib.sha1(usedforsecurity=False)
    size = 0
    try:
        with transport or httpx.HTTPTransport(trust_env=False) as storage:
            with closing(storage.handle_request(request)) as response:
                if response.status_code != 200:
                    raise MendeleyDownloadError(
                        f"Mendeley storage could not return the original PDF (HTTP {response.status_code}).",
                        stage="storage", status=response.status_code,
                    )
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise MendeleyDownloadError("Mendeley storage returned an encoded original PDF.")
                with target.open("xb") as output:
                    for block in response.iter_bytes(chunk_size=64 * 1024):
                        size += len(block)
                        if expected_size is not None and size > expected_size:
                            raise MendeleyDownloadError("The original PDF size does not match the Mendeley record.")
                        digest.update(block)
                        output.write(block)
    except httpx.HTTPError:
        raise MendeleyDownloadError("Could not finish downloading the original PDF from Mendeley storage.",
                                   stage="storage") from None
    if expected_size is not None and size != expected_size:
        raise MendeleyDownloadError("The original PDF size does not match the Mendeley record.")
    if not allow_catalog_sha1_mismatch and expected_sha1 is not None and digest.hexdigest() != expected_sha1.lower():
        raise MendeleyDownloadError("The original PDF checksum does not match the Mendeley record.")


def _verify_pdf(path: Path) -> None:
    try:
        with path.open("rb") as source:
            if b"%PDF-" not in source.read(1024):
                raise PdfReadError("Missing PDF header")
            source.seek(0)
            reader = PdfReader(source)
            if not reader.is_encrypted and len(reader.pages) == 0:
                raise PdfReadError("Missing PDF pages")
    except (PyPdfError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError, OverflowError):
        raise MendeleyDownloadError("Mendeley storage did not return a readable PDF.") from None


@contextmanager
def stage_mendeley_pdf(file_id: str, staging_dir: Path, *, get_redirect: Callable[[str], httpx.Response],
                       expected_sha1: str | None = None, expected_size: int | None = None,
                       storage_transport: httpx.BaseTransport | None = None,
                       allow_catalog_sha1_mismatch: bool = False) -> Iterator[Path]:
    """Yield a verified temporary PDF and remove it when the caller leaves the context.

    The caller supplies its OAuth request for a relative Mendeley API path and
    must disable redirects on that request. The storage GET uses no API credentials.
    Opt-in recovery accepts a different catalog SHA-1 while checking the declared size and PDF structure.
    """
    if not isinstance(file_id, str) or not _FILE_ID.fullmatch(file_id):
        raise MendeleyDownloadError("Invalid Mendeley attachment ID.")
    if expected_sha1 is not None and (not isinstance(expected_sha1, str) or not _SHA1.fullmatch(expected_sha1)):
        raise MendeleyDownloadError("Invalid original PDF checksum in the Mendeley record.")
    if expected_size is not None and (type(expected_size) is not int or expected_size <= 0):
        raise MendeleyDownloadError("Invalid original PDF size in the Mendeley record.")
    location = _file_location(file_id, get_redirect)
    with TemporaryDirectory(prefix="mendeley-", dir=staging_dir) as temporary_dir:
        path = Path(temporary_dir) / "attachment.pdf"
        try:
            _download(location, path, expected_sha1, expected_size, storage_transport,
                      allow_catalog_sha1_mismatch=allow_catalog_sha1_mismatch)
            _verify_pdf(path)
        except OSError:
            raise MendeleyDownloadError("Could not write or read the staged original PDF.") from None
        yield path

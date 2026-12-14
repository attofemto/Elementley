"""Preview PDFs available through Mendeley for existing Elementley records."""

import re
from collections import defaultdict

from .library import article_trash_locked, is_pdf_attachment
from .migration import PILOT_RESOURCE_ID, _declared_file_size, _hash_pdf, _text
from .store import stable_id


SHA1 = re.compile(r"[0-9a-f]{40}")
MEDIA_TYPE = re.compile(r"[a-z0-9!#$%&'*+.^_`|~-]+/[a-z0-9!#$%&'*+.^_`|~-]+")


def recovery_receipt_key(document_id, file_id):
    return "mendeley-source:" + stable_id("mendeley-file", f"{document_id}:{file_id}")


def _provider_id(value):
    return isinstance(value, str) and PILOT_RESOURCE_ID.fullmatch(value) is not None


def _provider_pdf(rows):
    media_types = {_text(raw).casefold() for row in rows if (raw := row.get("mime_type")) not in (None, "")}
    if len(media_types) > 1:
        raise ValueError("conflicting media types")
    media_type = next(iter(media_types), None)
    names = [name for row in rows if (name := _text(row.get("file_name")))]
    if media_type is None:
        name = next((name for name in names if name.casefold().endswith(".pdf")), "")
        if not name:
            raise ValueError("no declared media type or PDF filename")
    else:
        if not MEDIA_TYPE.fullmatch(media_type):
            raise ValueError("malformed media type")
        if media_type != "application/pdf":
            return None
        name = names[0] if names else ""

    hashes = {_text(raw).lower() for row in rows if (raw := row.get("filehash")) not in (None, "")}
    if len(hashes) > 1:
        raise ValueError("conflicting SHA-1 hashes")
    sha1 = next(iter(hashes), None)
    if sha1 is not None and not SHA1.fullmatch(sha1):
        raise ValueError("no valid declared SHA-1 hash")

    sizes = set()
    for row in rows:
        raw_size = row.get("size")
        if raw_size is None:
            continue
        if type(raw_size) is int or (isinstance(raw_size, str) and re.fullmatch(r"[0-9]+", raw_size.strip())):
            size = _declared_file_size(raw_size)
            if size is not None and size > 0:
                sizes.add(size)
                continue
        raise ValueError("a declared size must be a positive integer")
    if len(sizes) > 1:
        raise ValueError("conflicting declared sizes")
    return sha1, next(iter(sizes), None), name


def _managed_pdf_fingerprint(store, digest, warnings):
    try:
        pdf = _hash_pdf(store.blob(digest))
        if pdf.sha256 == digest:
            return pdf.sha1, pdf.size
    except (OSError, ValueError):
        pass
    warnings.append(f"Could not verify managed PDF object {digest}.")
    return None


def recovery_preview(library, snapshot):
    """List verified declarations for PDF files missing from their active paper."""
    store = library.store
    warnings = list(snapshot.get("warnings", []))
    with store.lock:
        documents = {
            legacy: article for article in store.entities("article")
            if _provider_id(legacy := article.get("legacy_id"))
            and article["id"] == stable_id("mendeley-document", legacy)
            and "legacy_id" not in article["conflicts"] and not article_trash_locked(article)
        }
        sources = store.records("projections")
        bases = defaultdict(set)
        article_ids = {row["id"] for row in documents.values()}
        for attachment in store.entities("attachment"):
            article, digest = attachment.get("article"), attachment.get("base")
            if (article in article_ids and digest and is_pdf_attachment(attachment)
                    and not {"article", "base", "format"}.intersection(attachment["conflicts"])):
                bases[article].add(digest)

    files = defaultdict(list)
    for row in snapshot.get("files", []):
        document_id, file_id = row.get("document_id"), row.get("id")
        if not _provider_id(document_id) or document_id not in documents:
            continue
        if not _provider_id(file_id):
            warnings.append(f"Skipped a Mendeley file for document {document_id}: invalid file ID.")
            continue
        files[document_id, file_id].append(row)

    annotations = defaultdict(list)
    for row in snapshot.get("annotations", []):
        document_id, sha1 = row.get("document_id"), _text(row.get("filehash")).lower()
        if _provider_id(document_id) and document_id in documents and SHA1.fullmatch(sha1):
            annotations[document_id, sha1].append(row)

    fingerprints, linked_by_article, candidates = {}, {}, {}
    already_linked, cloud_candidates = 0, 0
    for (document_id, file_id), rows in files.items():
        try:
            declared = _provider_pdf(rows)
        except ValueError as exc:
            warnings.append(f"Skipped Mendeley file {file_id} for document {document_id}: {exc}.")
            continue
        if declared is None:
            continue
        sha1, size, name = declared
        article = documents[document_id]
        article_id = article["id"]
        receipt = sources.get(recovery_receipt_key(document_id, file_id))
        if (receipt and receipt["base"] in bases[article_id]
                and receipt["provider_sha1"] == sha1 and receipt["provider_size"] == size):
            digest = receipt["base"]
            if digest not in fingerprints:
                fingerprints[digest] = _managed_pdf_fingerprint(store, digest, warnings)
            if fingerprints[digest] and fingerprints[digest][0] == receipt["received_sha1"]:
                already_linked += 1
                continue
        if sha1 is not None and article_id not in linked_by_article:
            linked = set()
            for digest in sorted(bases[article_id]):
                if digest not in fingerprints:
                    fingerprints[digest] = _managed_pdf_fingerprint(store, digest, warnings)
                if fingerprints[digest] is not None:
                    linked.add(fingerprints[digest])
            linked_by_article[article_id] = linked
        if sha1 is not None and any(known_hash == sha1 and (size is None or known_size == size)
                                   for known_hash, known_size in linked_by_article[article_id]):
            already_linked += 1
            continue
        if document_id not in candidates:
            candidates[document_id] = {
                "mendeley_id": document_id, "metadata": {"title": _text(article.get("title"))},
                "collection_ids": [], "attachments": [],
            }
        candidates[document_id]["attachments"].append({
            "mendeley_file_id": file_id, "name": name, "match": "cloud",
            "expected_sha1": sha1, "expected_size": size,
            "source_annotations": list(annotations.get((document_id, sha1), ())),
        })
        cloud_candidates += 1

    return {"scope": "attachments", "articles": list(candidates.values()), "collections": [],
            "warnings": warnings, "already_linked": already_linked, "cloud_candidates": cloud_candidates}

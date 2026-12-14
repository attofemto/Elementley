from contextlib import closing
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from paper_library import api
from paper_library.library import Library
from paper_library.store import commit_id, new_id, operation
from test_sync import DavFolder
from verify_latex_collection import collection_bibliography


API = "/api/v1"
WRITE = {"X-Paper-Library": "1"}


def reference(store, title, *, added_at=None):
    key = new_id()
    changes = [operation("article", key, "title", title)]
    if added_at:
        changes.append(operation("article", key, "added_at", added_at.isoformat()))
    store.commit(changes)
    return key


def attachment(store, article, digest, *, role="main", read_at=None):
    key = new_id()
    fields = {"article": article, "name": f"{role}.pdf", "base": digest, "role": role}
    if read_at:
        fields["last_read_at"] = read_at
    store.commit([operation("attachment", key, field, value) for field, value in fields.items()])
    return key


def fixture_digest(library, tmp_path):
    source = tmp_path / "reading-fixture.pdf"
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.write(source)
    return library.store_file(source)


def get_view(client, view, **filters):
    response = client.get(API + "/library", params={"view": view, **filters})
    return response.raise_for_status().json()["articles"]


def test_add_tags_to_selection_preserves_existing_spelling_order_and_other_edits(tmp_path):
    app = api.create_app(tmp_path / "device", run_worker=False)
    store = app.state.library.store
    with closing(store.db), TestClient(app) as client:
        first = reference(store, "Optical fixture")
        second = reference(store, "Analysis fixture")
        untouched = reference(store, "Unselected fixture")
        for article_id, tags in ((first, ["Optics", "Previous"]), (second, ["Analysis"])):
            client.patch(f"{API}/articles/{article_id}", headers=WRITE, json={"tags": tags}).raise_for_status()
        # A different window saves tags after the first window has made its selection.
        client.patch(f"{API}/articles/{second}", headers=WRITE,
                     json={"tags": ["Analysis", "Added elsewhere"]}).raise_for_status()
        route = f"{API}/articles/tags"
        body = {"article_ids": [first, second, first], "tags": [" optics ", " Alignment ", "alignment", "Δοκιμή", " "]}
        before = len(store.commits())
        result = client.post(route, headers=WRITE, json=body)
        assert result.raise_for_status().json() == {"changed": 2}
        assert len(store.commits()) == before + 1
        assert store.entity("article", first)["tags"] == ["Optics", "Previous", "Alignment", "Δοκιμή"]
        assert store.entity("article", second)["tags"] == ["Analysis", "Added elsewhere", "optics", "Alignment", "Δοκιμή"]
        assert "tags" not in store.entity("article", untouched)
        matches = client.get(f"{API}/library", params={"tag": "alignment"}).raise_for_status().json()["articles"]
        assert {paper["id"] for paper in matches} == {first, second}
        assert client.post(route, headers=WRITE, json=body).raise_for_status().json() == {"changed": 0}
        invalid = client.post(route, headers=WRITE, json={**body, "tags": [" "]})
        assert invalid.status_code == 400
        assert len(store.commits()) == before + 1


def test_bulk_tags_rejects_missing_trashed_or_conflicted_papers_atomically(tmp_path):
    app = api.create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    store = library.store
    with closing(store.db), TestClient(app) as client:
        first = reference(store, "Optical fixture")
        second = reference(store, "Concurrent fixture")
        library.patch_article(second, {"tags": ["Previous"]})
        parents = sorted(store.heads)
        library.patch_article(second, {"tags": ["Local", "Previous"]})
        incoming = {"library": store.library_id, "actor": new_id(), "seq": 1, "parents": parents,
                    "ops": [operation("article", second, "tags", ["Remote", "Previous"])]}
        store.ingest(dict(incoming, id=commit_id(incoming)))
        trashed = reference(store, "Trashed fixture")
        library.set_trashed(trashed, True, library.article(trashed)["field_versions"]["trashed"])

        before = store.commits()
        for other, expected in ((new_id(), 404), (trashed, 409), (second, 409)):
            result = client.post(f"{API}/articles/tags", headers=WRITE,
                                 json={"article_ids": [first, other], "tags": ["Alignment"]})
            assert result.status_code == expected
        assert result.json()["detail"]["fields"]["tags"]["conflicted"] is True
        assert "Concurrent fixture" in result.json()["detail"]["message"]
        assert "tags" not in store.entity("article", first)
        assert store.entity("article", second)["tags"] == ["Previous"]
        assert store.commits() == before


def test_grouped_membership_is_atomic_and_citations_follow_selection_order(tmp_path):
    app = api.create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    store = library.store
    with closing(store.db), TestClient(app) as client:
        parent = client.post(API + "/collections", headers=WRITE,
                             json={"name": "Instrumentation"}).raise_for_status().json()["id"]
        child = client.post(API + "/collections", headers=WRITE,
                            json={"name": "Alignment", "parent_id": parent}).raise_for_status().json()["id"]
        papers = [reference(store, f"Fixture {position}") for position in range(3)]
        first, second, third = papers
        library.patch_article(first, {"citation_key": "Doe2026"})
        library.patch_article(third, {"citation_key": "Rao2018"})
        library.member(parent, first, True)
        library.member(child, second, True)
        version = library.article(third)["field_versions"]["trashed"]
        library.set_trashed(third, True, version)
        add = f"{API}/collections/{child}/members"
        latex = API + "/citations/latex"
        before = store.commits()
        assert client.put(add, headers=WRITE, json={"article_ids": [first, third]}).status_code == 409
        assert client.put(add, headers=WRITE, json={"article_ids": [first, new_id()]}).status_code == 404
        assert client.put(add, headers=WRITE, json={"article_ids": []}).status_code == 422
        assert client.post(latex, headers=WRITE, json={"article_ids": ["bad id"]}).status_code == 422
        assert client.post(latex, headers=WRITE, json={"article_ids": [first, new_id()]}).status_code == 404
        single = client.get(f"{API}/articles/{second}/citation", params={"format": "latex"}).json()["text"]
        assert client.post(latex, headers=WRITE, json={"article_ids": [second]}).json()["text"] == single
        prompt = client.post(latex, headers=WRITE, json={"article_ids": [second, first, second]})
        assert prompt.raise_for_status().json()["text"] == single[:-1] + ",Doe2026}"
        assert store.commits() == before
        assert library.memberships() == {parent: {first}, child: {second}}

        versions = library.article(third)["field_versions"]["trashed"]
        library.set_trashed(third, False, versions)
        before = len(store.commits())
        selection = {"article_ids": [second, third, first, second]}
        assert client.put(add, headers=WRITE, json=selection).raise_for_status().json()["id"] == child
        assert len(store.commits()) == before + 1
        assert set(op["key"] for op in store.commits()[-1]["ops"]) == {f"{child}:{first}", f"{child}:{third}"}
        assert library.memberships() == {parent: {first}, child: set(papers)}
        assert {row["id"] for row in client.get(API + "/library", params={"collection": parent}).json()["articles"]} == set(papers)
        for collection in (parent, child):
            bibliography = collection_bibliography(library, collection).read_text(encoding="utf-8")
            assert bibliography.count("{Doe2026,") == bibliography.count("{Rao2018,") == 1
        client.put(add, headers=WRITE, json=selection).raise_for_status()
        assert len(store.commits()) == before + 1


def test_collection_removal_preserves_subtree_memberships_and_bibtex_paths(tmp_path):
    app = api.create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    with closing(library.store.db), TestClient(app) as client:
        def collection(name, parent=None):
            return client.post(f"{API}/collections", headers=WRITE,
                               json={"name": name, "parent_id": parent}).raise_for_status().json()["id"]

        def paper(title, target):
            return client.post(f"{API}/articles", headers=WRITE,
                               json={"metadata": {"title": title}, "collection_id": target}).raise_for_status().json()

        def set_removed(row, removed):
            return client.put(f"{API}/collections/{row['id']}/removed", headers=WRITE,
                              json={"removed": removed, "expected_versions": row["field_versions"]["removed"]})

        def find(rows, key):
            return next(row for row in rows if row["id"] == key)

        outside = collection("Other collection")
        outer = collection("Outer collection")
        branch = collection("Calibration", outer)
        child = collection("Interferometry", branch)
        archived = collection("Previously removed", child)
        draft = paper("Interferometry fixture", child)
        shared = paper("Shared fixture", outside)
        client.put(f"{API}/collections/{child}/members/{shared['id']}", headers=WRITE,
                   json={"present": True}).raise_for_status()
        archived_record = library.store.entity("collection", archived, include_versions=True)
        set_removed(archived_record, True).raise_for_status()
        original = library.store.entity("collection", branch, include_versions=True)
        other = paper("Late filing", child)
        assert set_removed(original, True).status_code == 409
        current = library.store.entity("collection", branch, include_versions=True)
        outer_file = collection_bibliography(library, outer)
        branch_file = collection_bibliography(library, child)
        original_branch = branch_file.read_bytes()
        assert b"Interferometry fixture" in original_branch
        removed = set_removed(current, True).raise_for_status().json()
        assert set_removed(current, True).status_code == 200
        library_data = client.get(f"{API}/library").raise_for_status().json()
        assert {row["id"] for row in library_data["collections"]} == {outside, outer}
        assert {row["id"] for row in library_data["articles"]} == {draft["id"], other["id"], shared["id"]}
        assert find(library_data["articles"], shared["id"])["collection_ids"] == [outside]
        assert sorted(row["id"] for row in get_view(client, "unsorted")) == sorted([draft["id"], other["id"]])
        assert client.get(f"{API}/library", params={"collection": outer}).json()["articles"] == []
        assert b"Interferometry fixture" not in outer_file.read_bytes()
        assert branch_file.read_bytes() == original_branch
        assert client.post(f"{API}/articles", headers=WRITE,
                           json={"metadata": {"title": "Blocked filing"}, "collection_id": child}).status_code == 409
        assert client.patch(f"{API}/collections/{child}", headers=WRITE, json={"name": "Blocked rename"}).status_code == 409
        trash = client.get(f"{API}/library", params={"trash": "true"}).raise_for_status().json()
        assert trash["articles"] == []
        assert find(trash["removed_collections"], branch)["can_restore"] is True
        blocked = find(trash["removed_collections"], archived)
        assert blocked["can_restore"] is False and set_removed(blocked, False).status_code == 409

        client.patch(f"{API}/articles/{draft['id']}", headers=WRITE,
                     json={"title": "Updated interferometry fixture"}).raise_for_status()
        assert branch_file.read_bytes() == original_branch
        set_removed(removed, False).raise_for_status()
        restored = client.get(f"{API}/library", params={"collection": outer}).raise_for_status().json()
        assert restored["status"]["collection_removals"] == [archived]
        assert find(restored["collections"], branch)["parent_id"] == outer
        assert find(restored["collections"], child)["parent_id"] == branch
        assert {row["id"] for row in restored["articles"]} == {draft["id"], shared["id"], other["id"]}
        assert find(restored["articles"], draft["id"])["collection_ids"] == [child]
        assert b"Updated interferometry fixture" in outer_file.read_bytes()
        assert b"Updated interferometry fixture" in branch_file.read_bytes()


def test_favorites_unsorted_and_recent_additions(tmp_path, monkeypatch):
    observed = datetime(2026, 12, 13, 16, 0).astimezone()

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed.astimezone(tz) if tz else observed.replace(tzinfo=None)

    monkeypatch.setattr(api, "datetime", FixedClock)
    cutoff = datetime.combine(observed.date() - timedelta(days=14), datetime.min.time()).astimezone()
    earlier = (cutoff.replace(tzinfo=None) - timedelta(seconds=1)).astimezone()
    app = api.create_app(tmp_path / "device", run_worker=False)
    store = app.state.library.store
    with closing(store.db), TestClient(app) as client:
        older = reference(store, "Older favorite", added_at=earlier)
        boundary = reference(store, "Boundary", added_at=cutoff)
        newer = reference(store, "New fixture", added_at=observed)
        legacy = reference(store, "Legacy without date")
        client.patch(API + f"/articles/{older}", headers=WRITE, json={"favorite": True}).raise_for_status()
        client.patch(API + f"/articles/{legacy}", headers=WRITE, json={"favorite": True}).raise_for_status()
        parent = client.post(API + "/collections", headers=WRITE, json={"name": "Instrumentation"}).json()["id"]
        child = client.post(API + "/collections", headers=WRITE,
                            json={"name": "Alignment", "parent_id": parent}).json()["id"]
        client.put(API + f"/collections/{child}/members/{boundary}", headers=WRITE,
                   json={"present": True}).raise_for_status()

        assert [row["id"] for row in get_view(client, "recently-added")] == [newer, boundary]
        assert [row["id"] for row in get_view(client, "recently-added", collection=parent)] == [boundary]
        assert {row["id"] for row in get_view(client, "favorites")} == {legacy, older}
        assert [row["id"] for row in get_view(client, "favorites", title="Older")] == [older]
        assert {row["id"] for row in get_view(client, "unsorted")} == {legacy, newer, older}

        version = app.state.library.article(legacy)["field_versions"]["trashed"]
        app.state.library.set_trashed(legacy, True, version)
        assert [row["id"] for row in get_view(client, "favorites")] == [older]
        assert {row["id"] for row in get_view(client, "unsorted")} == {newer, older}


def test_recently_read_limits_attachment_rows_and_leaves_read_flag_independent(tmp_path):
    app = api.create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    store = library.store
    with closing(store.db), TestClient(app) as client:
        digest = fixture_digest(library, tmp_path)
        papers = [reference(store, f"Fixture {i:02d}") for i in range(21)]
        files = [attachment(store, paper, digest, read_at=f"2021-12-01T10:{i:02d}:00Z")
                 for i, paper in enumerate(papers)]
        attachment(store, papers[-1], digest, role="supplement", read_at="2021-12-01T11:00:00Z")
        recent = get_view(client, "recently-read")
        assert [row["id"] for row in recent] == papers[:1:-1]
        assert recent[0]["last_read_at"] == "2021-12-01T11:00:00.000000Z"
        assert all(not row["read"] for row in recent)

        result = client.post(API + f"/attachments/{files[0]}/opened", headers=WRITE)
        assert result.status_code == 204
        recent = get_view(client, "recently-read")
        assert recent[0]["id"] == papers[0]
        assert recent[0]["read"] is False
        assert [row["id"] for row in get_view(client, "recently-read", query="Fixture 00")] == [papers[0]]


def test_offline_read_history_uses_latest_time_without_reviving_a_trashed_paper(tmp_path):
    first = Library(tmp_path / "first")
    second = Library(tmp_path / "second")
    cloud = DavFolder()
    first_store, second_store = first.store, second.store
    with closing(first_store.db), closing(second_store.db):
        key = reference(first_store, "Offline reference")
        digest = fixture_digest(first, tmp_path)
        pdf = attachment(first_store, key, digest)
        with pytest.raises(ValueError, match="requires an existing attachment"):
            first_store.commit([operation("attachment", new_id(), "last_read_at", "2022-01-01T10:00:00Z")])
        cloud.sync(first_store)
        cloud.sync(second_store)

        first_store.commit([operation("attachment", pdf, "last_read_at", "2022-01-01T11:00:00Z")])
        second_store.commit([operation("attachment", pdf, "last_read_at", "2022-01-01T10:00:00Z")])
        cloud.sync(first_store)
        cloud.sync(second_store)
        cloud.sync(first_store)
        for library in (first, second):
            recent = library.article(key)
            assert recent["last_read_at"] == "2022-01-01T11:00:00.000000Z"
            assert recent["read"] is False and not recent["conflicts"]
            assert not library.store.entity("attachment", pdf)["conflicts"]

        first_store.commit([operation("attachment", pdf, "last_read_at", "2022-01-01T12:00:00Z")])
        second_store.commit([operation("article", key, "trashed", True)])
        cloud.sync(second_store)
        cloud.sync(first_store)
        cloud.sync(second_store)
        for library in (first, second):
            paper = library.article(key)
            assert paper["trashed"] is True and not paper["conflicts"]
            assert paper["last_read_at"] == "2022-01-01T12:00:00.000000Z"

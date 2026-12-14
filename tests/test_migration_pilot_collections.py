from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from paper_library.migration import MendeleyError, OAuthSession


def signed_in_provider(serve):
    seen = []

    def request(method):
        if method.url.path == "/oauth/token":
            assert method.method == "POST"
            return httpx.Response(200, json={"access_token": "fixture-token"})
        assert method.method == "GET"
        assert method.headers["Authorization"] == "Bearer fixture-token"
        seen.append((method.url.path, dict(method.url.params)))
        if method.url.path == "/documents/pilot-record":
            return httpx.Response(200, json={"id": "pilot-record", "title": "Pilot record"})
        if method.url.path == "/documents/unavailable-record":
            return httpx.Response(404)
        if method.url.path in {"/files", "/annotations"}:
            assert method.url.params.get("document_id") == "pilot-record"
            return httpx.Response(200, json=[])
        return serve(method)

    session = OAuthSession("client", "secret", "http://127.0.0.1:8765/oauth/callback",
                           transport=httpx.MockTransport(request))
    state = parse_qs(urlsplit(session.authorization_url()).query)["state"][0]
    session.authorize("code", state)
    return session, seen


def test_optional_pilot_collections_keep_only_scoped_direct_memberships_and_ancestors(tmp_path):
    child = {"id": "child", "name": "Child", "parent_id": "parent"}

    def serve(request):
        if request.url.path == "/folders" and "marker" not in request.url.params:
            return httpx.Response(200, json=[child, {"id": "unrelated", "name": "Unrelated folder"}],
                                  headers={"Link": '<?limit=100&marker=next&reverse=false&order=asc>; rel="next"'})
        if request.url.path == "/folders":
            return httpx.Response(200, json=[
                {"id": "parent", "name": "Parent", "parent_id": "root"}, child,
                {"id": "group-folder", "name": "Private group", "group_id": "group"},
            ])
        if request.url.path == "/folders/child/documents" and "marker" not in request.url.params:
            return httpx.Response(200, json=[{"id": "foreign", "title": "Unrelated details"}, {"id": {"malformed": True}}],
                                  headers={"Link": '<?marker=next&reverse=false&order=asc>; rel="next"'})
        memberships = {
            "/folders/child/documents": [{"id": "pilot-record"}, {"id": "pilot-record"}, {"id": "unavailable-record"}],
            "/folders/parent/documents": [],
            "/folders/unrelated/documents": [{"id": "foreign"}, {"id": "unavailable-record"}],
        }
        assert request.url.path in memberships, request.url
        return httpx.Response(200, json=memberships[request.url.path])

    session, seen = signed_in_provider(serve)
    pilot = ("pilot-record", "unavailable-record")
    default = session.snapshot(document_ids=pilot)
    assert default["folders"] == [] and default["memberships"] == {}
    assert [path for path, _ in seen] == [
        "/documents/pilot-record", "/files", "/annotations", "/documents/unavailable-record",
    ]
    seen.clear()

    preview = session.preview(tmp_path, None, document_ids=pilot, archive_paths=(), include_collections=True)
    assert preview["collections"] == [
        {"mendeley_id": "parent", "name": "Parent", "parent_id": None},
        {"mendeley_id": "child", "name": "Child", "parent_id": "parent"},
    ]
    assert [(row["mendeley_id"], row["collection_ids"]) for row in preview["articles"]] == [
        ("pilot-record", ["child"]),
    ]
    assert "foreign" not in str(preview) and "Unrelated" not in str(preview)
    assert [path for path, _ in seen].count("/folders/child/documents") == 2
    assert "/folders/group-folder/documents" not in [path for path, _ in seen]


@pytest.mark.parametrize(("problem", "message"), [
    ("missing", "missing personal parent folder"),
    ("cycle", "cycle in its parent folders"),
    ("HTTP 403", "could not return document records"),
])
def test_optional_pilot_collections_report_unavailable_membership_or_invalid_ancestry(problem, message):
    def serve(request):
        if request.url.path == "/folders":
            folders = [{"id": "child", "name": "Child", "parent_id": "parent"}]
            if problem == "cycle":
                folders.append({"id": "parent", "name": "Parent", "parent_id": "child"})
            return httpx.Response(200, json=folders)
        if request.url.path == "/folders/child/documents":
            if problem == "HTTP 403":
                return httpx.Response(403)
            return httpx.Response(200, json=[{"id": "pilot-record"}])
        assert request.url.path == "/folders/parent/documents", request.url
        return httpx.Response(200, json=[])

    session, _ = signed_in_provider(serve)
    with pytest.raises(MendeleyError, match=message):
        session.snapshot(document_ids=("pilot-record",), include_collections=True)


@pytest.mark.parametrize("extra_query", [
    "document_id=", "view=", "group_id=", "unknown=", "reverse=true", "order=desc", "order=asc&order=asc",
])
@pytest.mark.parametrize("resource", ["/folders", "/folders/child/documents"])
def test_optional_pilot_folder_pagination_rejects_unexpected_query(extra_query, resource):
    def serve(request):
        if request.url.path == resource:
            assert "marker" not in request.url.params
            return httpx.Response(200, json=[], headers={"Link": f'<?marker=next&{extra_query}>; rel="next"'})
        assert request.url.path == "/folders", request.url
        return httpx.Response(200, json=[{"id": "child"}])

    session, _ = signed_in_provider(serve)
    with pytest.raises(MendeleyError, match="left the personal folder listing"):
        session.snapshot(document_ids=("pilot-record",), include_collections=True)


@pytest.mark.parametrize("folder_id", [None, "invalid/name"])
def test_optional_pilot_collections_reject_invalid_folder_identifier_before_lookup(folder_id):
    def serve(request):
        assert request.url.path == "/folders", request.url
        return httpx.Response(200, json=[{"id": folder_id, "name": "Invalid folder"}])

    session, _ = signed_in_provider(serve)
    with pytest.raises(MendeleyError, match="invalid personal folder identifier"):
        session.snapshot(document_ids=("pilot-record",), include_collections=True)

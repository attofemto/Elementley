"""Verify adding tags to a selected group in an isolated browser library."""

import argparse
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from paper_library.api import create_app
from paper_library.store import commit_id, new_id, operation
from verify_article_trash_browser import API, isolated_page
from verify_literature_selection_browser import selected, title_button
from verify_pdf_reader_browser import add_browser_options, isolated_app


ALPHA, BRAVO, CHARLIE = (f"{name} tag fixture" for name in ("Alpha", "Bravo", "Charlie"))
INITIAL_TAGS = {
    ALPHA: ["Pilot subset", "Optics", "Spectra"],
    BRAVO: ["pilot subset", "Calibration"],
    CHARLIE: ["Other facet"],
}
WRITE = {"X-Paper-Library": "1"}


def seed(client):
    return {
        title: client.post(f"{API}/articles", headers=WRITE,
                           json={"metadata": {"title": title, "tags": tags}}).raise_for_status().json()["id"]
        for title, tags in INITIAL_TAGS.items()
    }


def tag_snapshot(client, papers):
    result = {}
    for title, article in papers.items():
        current = client.get(f"{API}/articles/{article}").raise_for_status().json()
        result[title] = (current["tags"], current["field_versions"]["tags"])
    return result


def open_tag_dialog(page):
    button = page.locator("#add-selected-tags")
    expect(button).to_have_accessible_name("Add tags")
    button.click()
    dialog = page.get_by_role("dialog", name="Add tags", exact=True)
    expect(dialog.get_by_text("2 papers selected", exact=True)).to_be_visible()
    expect(dialog.get_by_label("Tags", exact=True)).to_have_accessible_description(
        "Enter one tag per line or use commas or semicolons."
    )
    return dialog


def submit_tag_dialog(page, dialog, text, paper_ids):
    dialog.get_by_label("Tags", exact=True).fill(text)
    with page.expect_response(lambda response: response.url.endswith(f"{API}/articles/tags")
                              and response.request.method == "POST") as pending:
        dialog.get_by_role("button", name="Add tags", exact=True).click()
    response = pending.value
    body = response.request.post_data_json
    assert body["article_ids"] == paper_ids
    expected = {value.strip().casefold() for value in text.replace("\n", ",").replace(";", ",").split(",") if value.strip()}
    assert {tag.strip().casefold() for tag in body["tags"]} == expected
    return response


def filter_for_tags(page, tag):
    filters = page.locator("#filters")
    if not filters.is_visible():
        page.locator("#filters-button").click()
    filters.get_by_label("Tag", exact=True).fill(tag)
    filters.get_by_role("button", name="Apply filters", exact=True).click()


def check_bulk_tags(page, client, papers):
    page.get_by_role("grid", name="Papers").get_by_role("button", name="Title", exact=True).click()
    button = page.locator("#add-selected-tags")
    expect(button).to_be_visible()
    title_button(page, ALPHA).click()
    selected(page, ALPHA)
    expect(button).to_be_disabled()
    title_button(page, ALPHA).click(modifiers=["Control"])
    selected(page)
    expect(button).to_be_disabled()
    expect(page.get_by_role("dialog")).to_have_count(0)

    title_button(page, ALPHA).click()
    title_button(page, CHARLIE).click(modifiers=["Shift"])
    selected(page, ALPHA, BRAVO, CHARLIE)
    page.locator("#facet-kind").select_option("tag")
    facets = page.locator("#facet-values")
    expect(facets.locator('[data-facet="Other facet"]')).to_be_visible()
    filter_for_tags(page, "pilot subset")
    expect(page.locator("#article-list .paper-link")).to_have_text([ALPHA, BRAVO])
    title_button(page, ALPHA).click()
    title_button(page, BRAVO).click(modifiers=["Control"])
    selected(page, ALPHA, BRAVO)
    expect(button).to_be_enabled()

    initial = tag_snapshot(client, papers)
    assert {title: tags for title, (tags, _) in initial.items()} == INITIAL_TAGS
    dialog = open_tag_dialog(page)
    dialog.get_by_label("Tags", exact=True).fill("Canceled draft tag")
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(dialog).to_have_count(0)
    selected(page, ALPHA, BRAVO)
    assert tag_snapshot(client, papers) == initial

    targets = [papers[ALPHA], papers[BRAVO]]
    dialog = open_tag_dialog(page)
    applied = submit_tag_dialog(page, dialog, "  optics; New evidence\n  new EVIDENCE, Review queue  ", targets)
    assert applied.ok and applied.json() == {"changed": 2}
    expect(page.locator("#toast")).to_have_text("Tags added to 2 papers.")
    expect(dialog).to_have_count(0)
    selected(page, ALPHA, BRAVO)
    expected = {
        ALPHA: [*INITIAL_TAGS[ALPHA], "New evidence", "Review queue"],
        BRAVO: [*INITIAL_TAGS[BRAVO], "optics", "New evidence", "Review queue"],
        CHARLIE: INITIAL_TAGS[CHARLIE],
    }
    applied_tags = tag_snapshot(client, papers)
    assert {title: tags for title, (tags, _) in applied_tags.items()} == expected
    assert applied_tags[CHARLIE] == initial[CHARLIE]
    details = page.locator("#article-detail")
    expect(details.get_by_role("heading", name=BRAVO, exact=True)).to_be_visible()
    expect(details.get_by_label("Tags", exact=True)).to_have_value(", ".join(expected[BRAVO]))
    expect(facets.locator('[data-facet="New evidence"]')).to_be_visible()
    expect(facets.locator('[data-facet="Other facet"]')).to_be_visible()

    dialog = open_tag_dialog(page)
    repeated = submit_tag_dialog(page, dialog, "NEW EVIDENCE\n OPTICS, review QUEUE", targets)
    assert repeated.ok and repeated.json() == {"changed": 0}
    expect(page.locator("#toast")).to_have_text("The selected papers already have these tags.")
    selected(page, ALPHA, BRAVO)
    assert tag_snapshot(client, papers) == applied_tags

    partial = submit_tag_dialog(page, open_tag_dialog(page), "spectra", targets)
    assert partial.ok and partial.json() == {"changed": 1}
    expect(page.locator("#toast")).to_have_text("Tags added to 1 paper.")
    selected(page, ALPHA, BRAVO)
    snapshot = tag_snapshot(client, papers)
    assert snapshot[ALPHA] == applied_tags[ALPHA] and snapshot[CHARLIE] == initial[CHARLIE]
    assert snapshot[BRAVO][0] == [*expected[BRAVO], "spectra"]

    facets.locator('[data-facet="New evidence"]').click()
    expect(page.locator("#filters").get_by_label("Tag", exact=True)).to_have_value("New evidence")
    expect(page.locator("#article-list .paper-link")).to_have_text([ALPHA, BRAVO])


def seed_tag_conflict(root):
    app = create_app(root, run_worker=False)
    store = app.state.library.store
    with closing(store.db), TestClient(app) as client:
        papers = seed(client)
        bravo = papers[BRAVO]
        parents = sorted(store.heads)
        store.commit([operation("article", bravo, "tags", ["Workstation tag"])])
        remote = {"library": store.library_id, "actor": new_id(), "seq": 1, "parents": parents,
                  "ops": [operation("article", bravo, "tags", ["Laptop tag"])]}
        store.ingest(dict(remote, id=commit_id(remote)))
        article = client.get(f"{API}/articles/{bravo}").raise_for_status().json()
        assert {tuple(row["value"]) for row in article["conflicts"]["tags"]} == {("Workstation tag",), ("Laptop tag",)}
        return papers


def check_tag_conflict(page, client, papers):
    page.get_by_role("grid", name="Papers").get_by_role("button", name="Title", exact=True).click()
    title_button(page, ALPHA).click()
    title_button(page, BRAVO).click(modifiers=["Control"])
    selected(page, ALPHA, BRAVO)
    before = tag_snapshot(client, papers)
    dialog = open_tag_dialog(page)
    rejected = submit_tag_dialog(page, dialog, "Uncommitted tag", [papers[ALPHA], papers[BRAVO]])
    assert rejected.status == 409
    expect(dialog.get_by_role("alert")).to_have_text(f"Resolve the tag conflict on {BRAVO} before applying tags.")
    expect(dialog.get_by_label("Tags", exact=True)).to_have_value("Uncommitted tag")
    assert tag_snapshot(client, papers) == before
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    selected(page, ALPHA, BRAVO)


def verify(root, channel, executable):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=None if executable else channel, executable_path=executable)
        try:
            with isolated_app(root / "normal") as (url, client):
                papers = seed(client)
                with isolated_page(browser, url) as page:
                    check_bulk_tags(page, client, papers)
            conflicted = root / "concurrent"
            papers = seed_tag_conflict(conflicted)
            with isolated_app(conflicted, expect_empty=False) as (url, client), isolated_page(browser, url) as page:
                check_tag_conflict(page, client, papers)
            print(f"{executable.name if executable else channel} {browser.version} passed bulk tag selection, "
                  "Details, filters, repeat submissions, and atomic conflict feedback.")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-bulk-tags-") as temporary:
        verify(Path(temporary), args.channel, args.browser_executable)

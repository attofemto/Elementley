"""Exercise metadata filters, OCR search and live DOI correction in a disposable library."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import import_paper, isolated_page
from verify_pdf_reader_browser import (
    PLAIN_TITLE, SCAN_TITLE, fixtures, isolated_app, write_text_pdf,
)


API = "/api/v1"
TITLE = "Sapphire alignment metadata fixture"
TEXT = "Independent crystal telemetry measurements"
LEGACY_DOI = "10.1002/(sici)1097-0266(199708)18:7<509::aid-smj882>3.0.co;2-z"
FACET_TITLE = "Facet primary paper"
FACET_DECOY = "Facet substring paper"


def seed_library(root, client):
    draft = root / "alignment.pdf"
    write_text_pdf(draft, TITLE, [[(1000, "Introduction to alignment.")], [(1000, TEXT)]])
    paths = fixtures(root)
    if len(paths) < 3:
        raise RuntimeError("Install Tesseract to verify search inside a scanned PDF")
    _, decoy, scan = paths
    parent = client.post(f"{API}/collections", json={"name": "Instrumentation"}).raise_for_status().json()["id"]
    child = client.post(f"{API}/collections", json={"name": "Alignment", "parent_id": parent})
    child = child.raise_for_status().json()["id"]
    article = import_paper(client, draft, child)["id"]
    for path in (decoy, scan):
        imported = import_paper(client, path)["id"]
        client.patch(f"{API}/articles/{imported}", json={"review": False}).raise_for_status()
    article_url = f"{API}/articles/{article}"
    assert client.get(article_url).raise_for_status().json()["review"]
    metadata = {"authors": ["Moreno, Alex"], "publication": "Journal of Alignment Fixtures", "year": 2014,
                "doi": "10.1234/incorrect", "tags": ["sapphire"]}
    client.patch(article_url, json=metadata).raise_for_status()
    return article_url


def verify_search(page):
    papers = page.locator("#article-list")
    paper = papers.get_by_role("button", name=TITLE, exact=True)
    decoy = papers.get_by_role("button", name=PLAIN_TITLE, exact=True)
    scan = papers.get_by_role("button", name=SCAN_TITLE, exact=True)
    expect(paper).to_be_visible(timeout=15000)
    expect(decoy).to_be_visible()
    expect(scan).to_be_visible()

    page.get_by_role("button", name="Needs review").click()
    expect(decoy).to_have_count(0)
    expect(scan).to_have_count(0)
    paper.click()
    expect(page.locator("#article-detail .warning")).to_have_text("Metadata needs review")
    page.locator('#collection-tree [data-collection]').get_by_text("Instrumentation", exact=True).click()
    expect(paper).to_be_visible()
    expect(decoy).to_have_count(0)
    page.get_by_role("button", name="All Documents").click()
    expect(decoy).to_be_visible()

    page.get_by_role("button", name="Filters", exact=True).click()
    filters = page.locator("#filters")
    for field, term in [("title", "sapphire"), ("author", "moreno"), ("publication", "alignment fixtures"),
                        ("year", "2014"), ("doi", "10.1234/incorrect"), ("tag", "sapphire")]:
        filters.locator(f'input[name="{field}"]').fill(term)
        filters.get_by_role("button", name="Apply filters").click()
        expect(decoy).to_have_count(0)
        expect(scan).to_have_count(0)
        expect(paper).to_be_visible()
        filters.get_by_role("button", name="Clear filters").click()
        expect(decoy).to_be_visible()
        expect(scan).to_be_visible()

    search = page.get_by_role("searchbox", name="Search papers")
    for query, row, reader_page in [("crystal telemetry", paper, 2), ("research calibration reading", scan, 1)]:
        search.fill(query)
        expect(decoy).to_have_count(0)
        row.click()
        page.locator('#article-detail [data-inspector="files"]').click()
        excerpt = page.locator("#article-detail button[data-snippet]")
        expect(excerpt).to_contain_text(f"Page {reader_page}")
        excerpt.click()
        expect(page.locator("#paper-page canvas")).to_be_visible(timeout=15000)
        expect(page.locator("#reader-page")).to_have_value(str(reader_page))
        page.locator("#reader-close").click()
        search.fill("")
        expect(decoy).to_be_visible()


def seed_facets(client):
    collections = f"{API}/collections"
    parent = client.post(collections, json={"name": "Facet fixture"}).raise_for_status().json()["id"]
    child = client.post(collections, json={"name": "Facet child", "parent_id": parent}).raise_for_status().json()["id"]
    exact = {"title": FACET_TITLE, "authors": ["Lin, Ada", "Lin, Ada"], "publication": "Optics",
             "year": 2014, "tags": ["optics", "optics"]}
    substring = {"title": FACET_DECOY, "authors": ["van Lin, Ada"], "publication": "Applied Optics",
                 "publication_short": "Appl. Opt.", "year": 2015, "tags": ["nonlinear optics", "Optics"]}
    for metadata, collection in [(exact, child), (substring, parent), ({**exact, "title": "Outside scope"}, None)]:
        client.post(f"{API}/articles", json={"metadata": metadata, "collection_id": collection}).raise_for_status()


def verify_facets(page):
    page.locator('#collection-tree [data-collection]').get_by_text("Facet fixture", exact=True).click()
    expect(page.locator("#page-title")).to_have_text("Facet fixture")
    page.locator('#article-list [data-sort="title"]').click()
    rows = page.locator("#article-list .paper-link")
    expected = [FACET_TITLE, FACET_DECOY]
    expect(rows).to_have_text(expected)
    kinds = page.locator("#facet-kind")
    options = page.locator("#facet-values")
    for kind, value in [("author", "Lin, Ada"), ("tag", "optics"), ("year", "2014"), ("publication", "Optics")]:
        kinds.select_option(kind)
        facet = options.locator(f'[data-facet="{value}"]')
        expect(facet.locator("small")).to_have_text("1")
        facet.click()
        expect(facet).to_have_attribute("aria-pressed", "true")
        expect(rows).to_have_text([FACET_TITLE])
        facet.click()
        expect(facet).to_have_attribute("aria-pressed", "false")
        expect(rows).to_have_text(expected)

    options.locator('[data-facet="Optics"]').click()
    expect(rows).to_have_text([FACET_TITLE])
    search = page.get_by_role("searchbox", name="Search papers")
    search.fill("substring")
    expect(rows).to_have_count(0)
    search.fill("")
    expect(rows).to_have_text([FACET_TITLE])

    filters = page.locator("#filters")
    if not filters.is_visible():
        page.get_by_role("button", name="Filters", exact=True).click()
    publication = filters.locator('input[name="publication"]')
    expect(publication).to_have_value("Optics")
    filters.get_by_role("button", name="Apply filters").click()
    expect(rows).to_have_text([FACET_TITLE])
    publication.fill("Optics")
    filters.get_by_role("button", name="Apply filters").click()
    expect(rows).to_have_text(expected)
    expect(options.locator('[data-facet="Optics"]')).to_have_attribute("aria-pressed", "false")
    publication.fill("Appl. Opt.")
    filters.get_by_role("button", name="Apply filters").click()
    expect(rows).to_have_text([FACET_DECOY])
    options.locator('[data-facet="Optics"]').click()
    expect(rows).to_have_text([FACET_TITLE])
    filters.get_by_role("button", name="Clear filters").click()
    expect(options.locator('[data-facet="Optics"]')).to_have_attribute("aria-pressed", "false")
    expect(rows).to_have_text(expected)


def verify_doi(page, client, article_url):
    page.locator("#article-list").get_by_role("button", name=TITLE, exact=True).click()
    page.locator('#article-detail [data-inspector="details"]').click()
    old = client.get(article_url).raise_for_status().json()
    for provider, doi, query in [
        ("Crossref", "10.1128/mbio.01735-25", "10.1128/mbio.01735-25"),
        ("DataCite", "10.14454/qdd3-ps68", "10.14454/qdd3-ps68"),
        ("Crossref", LEGACY_DOI, "https://doi.org/" + quote(LEGACY_DOI, safe="/")),
    ]:
        page.locator("#article-detail [data-doi]").click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("DOI", exact=True).fill(query)
        dialog.get_by_role("button", name="Look up DOI").click()
        expect(dialog.get_by_role("paragraph")).to_have_text(provider, timeout=35000)
        expect(dialog.locator(".doi-changes")).to_contain_text(old["doi"])
        expect(dialog.locator(".doi-changes")).to_contain_text(doi)
        assert client.get(article_url).raise_for_status().json() == old
        fields = dialog.get_by_role("checkbox")
        assert fields.count() > 2
        for field in fields.all():
            if field.get_attribute("value") != "doi":
                field.uncheck()
        dialog.get_by_role("button", name="Apply changes").click()
        expect(dialog).not_to_be_visible()
        updated = client.get(article_url).raise_for_status().json()
        assert updated["doi"] == doi
        assert {k: updated[k] for k in ("title", "authors", "publication", "year", "tags")} == {
            k: old[k] for k in ("title", "authors", "publication", "year", "tags")
        }
        old = updated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser-executable", type=Path)
    parser.add_argument("--facets-only", action="store_true", help="Test exact facets with synthetic metadata and no external services")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-metadata-browser-") as temporary, sync_playwright() as playwright:
        root = Path(temporary)
        with isolated_app(root / "library") as (url, client):
            article_url = None if args.facets_only else seed_library(root, client)
            seed_facets(client)
            launch = {"executable_path": args.browser_executable} if args.browser_executable else {"channel": "msedge"}
            browser = playwright.chromium.launch(**launch)
            try:
                with isolated_page(browser, url) as page:
                    if article_url:
                        verify_search(page)
                        verify_doi(page, client, article_url)
                    verify_facets(page)
                print(f"Chromium {browser.version} passed exact metadata facets and typed partial filters.")
                if article_url:
                    print("Also verified Needs Review, PDF/OCR page search, and both DOI providers.")
            finally:
                browser.close()


if __name__ == "__main__":
    main()

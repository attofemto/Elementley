"""Import the two reported author-extraction PDFs through a disposable browser library."""

import argparse
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import API, isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app, open_paper


FIXTURES = (
    ("Chemical Physics", "0fc22bf2a56d7b3849dd894ce2920400f86d485fca7e5d6d2e4f63da6cd8526e",
     ("Paul BRUMER", "Moshe SHAPIRO")),
    ("Science", "55a68b7193d9ab536abe36dfbce6d2680f05de77a3da70986d6b4e0ac059f51c",
     ("Valentyn I. Prokhorenko", "Andrea M. Nagy", "Stephen A. Waschuk", "Leonid S. Brown",
      "Robert R. Birge", "R. J. Dwayne Miller")),
)


def verify_paper(page, client, path, digest, authors):
    with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith(f"{API}/imports"),
                              timeout=30000) as upload:
        with page.expect_file_chooser() as picker:
            page.get_by_role("button", name="Add files", exact=True).click()
        picker.value.set_files(path)
    assert upload.value.ok, upload.value.text()
    expect(page.locator("#toast")).to_have_text("1 PDF imported.")
    imported = upload.value.json()
    paper = client.get(f"{API}/articles/{imported['id']}").raise_for_status().json()
    assert paper["authors"] == list(authors), paper["authors"]
    assert paper["review"] is True

    page.get_by_role("button", name="Needs review").click()
    title = paper["title"]
    page.locator("#article-list").get_by_role("button", name=title, exact=True).click()
    expect(page.locator("#article-detail .warning")).to_have_text("Metadata needs review")
    expect(page.locator("#article-detail textarea[name=authors]")).to_have_value("\n".join(authors))
    open_paper(page, title)
    expect(page.locator("#reader-details textarea[name=authors]")).to_have_value("\n".join(authors))
    page.locator("#reader-close").click()
    page.get_by_role("button", name="All Documents").click()
    expect(page.locator('#article-list tr[data-article]')).to_have_count(len(client.get(f"{API}/library").json()["articles"]))

    saved = client.get(f"{API}/attachments/{imported['attachment']}/pdf").raise_for_status().content
    assert sha256(saved).hexdigest() == sha256(path.read_bytes()).hexdigest() == digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("chemical_physics_pdf", type=Path)
    parser.add_argument("science_pdf", type=Path)
    add_browser_options(parser)
    options = parser.parse_args()
    paths = (options.chemical_physics_pdf, options.science_pdf)
    for path, (label, digest, _) in zip(paths, FIXTURES, strict=True):
        if not path.is_file() or sha256(path.read_bytes()).hexdigest() != digest:
            parser.error(f"Supply the exact {label} PDF used in the author report.")

    with TemporaryDirectory(prefix="elementley-author-recognition-") as temporary, sync_playwright() as playwright:
        with isolated_app(Path(temporary) / "library") as (url, client):
            browser = playwright.chromium.launch(channel=None if options.browser_executable else options.channel,
                                                executable_path=options.browser_executable)
            try:
                with isolated_page(browser, url) as page:
                    for path, (label, digest, authors) in zip(paths, FIXTURES, strict=True):
                        verify_paper(page, client, path, digest, authors)
                        print(f"{label}: {len(authors)} authors in printed order in the library and reader, marked for review.")
                print(f"Chromium {browser.version} passed both browser imports and byte-for-byte PDF checks.")
            finally:
                browser.close()


if __name__ == "__main__":
    main()

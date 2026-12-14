"""Verify native folder selection and recursive directory drops in a disposable library."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import API, isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app, write_text_pdf


PICKER_PDFS = {
    "overview.PDF": "Folder picker overview",
    "beam/measurements.pdf": "Folder picker beam profile",
    "detector/2024/measurements.pdf": "Folder picker detector response",
}
DROP_PDFS = {
    "reference.pdf": "Directory drop reference",
    "instrument.pdf/alignment/final.PDF": "Directory drop alignment",
}
IGNORED_DROP_FILES = 105


def make_directory(root, papers, ignored_count):
    root.mkdir()
    for relative, title in papers.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_pdf(path, title, [[(1000, f"Synthetic fixture for {title}.")]])
    for index in range(ignored_count):
        (root / f"ignored-{index:03d}.txt").write_text("Skip this non-PDF.", encoding="utf-8")


def open_collection(page, name):
    page.locator("#collection-tree").get_by_role("button", name=name, exact=True).click()
    expect(page.locator("#page-title")).to_have_text(name)


def pick_directory(page, directory):
    with page.expect_file_chooser() as picker:
        page.get_by_role("button", name="Add folder", exact=True).click()
    assert picker.value.element.get_attribute("webkitdirectory") is not None
    picker.value.set_files(directory)


def obtain_papers(client, expected):
    articles = client.get(API + "/library").raise_for_status().json()["articles"]
    assert len(articles) == len(expected), [(article["id"], article["title"]) for article in articles]
    assert {article["title"]: article["collection_ids"] for article in articles} == expected
    return {article["title"]: article["id"] for article in articles}


def hold_first_upload_response(page, import_url):
    # Forward the real multipart upload, including the native file's backing bytes.
    page.evaluate("""(importUrl) => {
        const fetch = window.fetch.bind(window);
        window.fetch = async (resource, options) => {
          const response = await fetch(resource, options);
          if (options?.method === 'POST' && response.url === importUrl && !window.folderUpload) {
            await new Promise((release) => { window.folderUpload = { release, ok: response.ok }; });
          }
          return response;
        };
    }""", import_url)


def drop_native_directory(page, directory):
    page.evaluate("""() => {
        document.addEventListener('drop', (event) => {
          const entries = Array.from(event.dataTransfer.items, (item) => item.webkitGetAsEntry?.());
          const directory = entries.find((entry) => entry?.isDirectory);
          const batches = [];
          window.folderDropObserved = { trusted: event.isTrusted, directory: !!directory, batches };
          if (!directory) return;
          const prototype = Object.getPrototypeOf(directory);
          const createReader = prototype.createReader;
          prototype.createReader = function () {
            const reader = createReader.call(this);
            if (this.fullPath === directory.fullPath) {
              const readEntries = reader.readEntries.bind(reader);
              reader.readEntries = (resolve, reject) => readEntries((batch) => {
                batches.push(batch.length);
                resolve(batch);
              }, reject);
            }
            return reader;
          };
        }, { capture: true, once: true });
    }""")
    target = page.locator("#article-list").bounding_box()
    assert target, "The literature list has no drop target"
    payload = {
        "x": target["x"] + target["width"] / 2,
        "y": target["y"] + target["height"] / 2,
        "data": {"items": [], "files": [str(directory)], "dragOperationsMask": 1},
    }
    session = page.context.new_cdp_session(page)
    try:
        for event_type in ("dragEnter", "dragOver", "drop"):
            session.send("Input.dispatchDragEvent", {"type": event_type, **payload})
    finally:
        session.detach()
    page.wait_for_function("window.folderDropObserved !== undefined")
    observation = page.evaluate("window.folderDropObserved")
    assert observation["trusted"] and observation["directory"], observation


def verify(browser, root):
    picker_dir, drop_dir = root / "picked", root / "dropped"
    make_directory(picker_dir, PICKER_PDFS, ignored_count=1)
    make_directory(drop_dir, DROP_PDFS, ignored_count=IGNORED_DROP_FILES)
    with isolated_app(root / "library") as (url, client):
        target_name, other_name = "Folder destination", "Other collection"
        target, other = (
            client.post(API + "/collections", json={"name": name}).raise_for_status().json()["id"]
            for name in (target_name, other_name)
        )
        expected = {title: [target] for title in PICKER_PDFS.values()}
        import_url = url + API + "/imports"
        with isolated_page(browser, url) as page:
            uploads = []

            def record_upload(request):
                if request.url == import_url and request.method == "POST":
                    uploads.append(request)

            page.on("request", record_upload)
            hold_first_upload_response(page, import_url)
            open_collection(page, target_name)
            pick_directory(page, picker_dir)
            page.wait_for_function("window.folderUpload !== undefined")
            try:
                assert page.evaluate("window.folderUpload.ok")
                expect(page.locator("#import-folder-button")).to_be_disabled()
                open_collection(page, other_name)
                assert len(uploads) == 1, len(uploads)
            finally:
                page.evaluate("window.folderUpload.release()")
            expect(page.locator("#toast")).to_have_text("3 PDFs imported.", timeout=15000)
            expect(page.locator("#page-title")).to_have_text(other_name)
            assert len(uploads) == len(PICKER_PDFS), len(uploads)
            original_ids = obtain_papers(client, expected)

            open_collection(page, target_name)
            with page.expect_response(lambda response: response.url == import_url and
                                      len(uploads) == 2 * len(PICKER_PDFS)) as final_retry:
                pick_directory(page, picker_dir)
            assert final_retry.value.ok
            expect(page.get_by_role("button", name="Add folder", exact=True)).to_be_enabled()
            assert obtain_papers(client, expected) == original_ids

            open_collection(page, other_name)
            drop_native_directory(page, drop_dir)
            expect(page.locator("#toast")).to_have_text("2 PDFs imported.", timeout=15000)
            expect(page.locator("#import-button")).to_be_enabled()
            batches = page.evaluate("window.folderDropObserved.batches")
            assert len(batches) > 2 and batches[-1] == 0, batches
            assert sum(batches) == len(list(drop_dir.iterdir())), batches
            expected.update({title: [other] for title in DROP_PDFS.values()})
            obtain_papers(client, expected)
            assert len(uploads) == 2 * len(PICKER_PDFS) + len(DROP_PDFS), len(uploads)
    print("Native folder picker passed, including collection navigation and duplicate-free retry.")
    print(f"Native directory drop passed with nested PDFs, {IGNORED_DROP_FILES} ignored files, and batches {batches}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    options = {"executable_path": args.browser_executable} if args.browser_executable else {"channel": args.channel}
    with TemporaryDirectory(prefix="elementley-folder-import-") as temporary, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, **options)
        try:
            verify(browser, Path(temporary))
        finally:
            browser.close()


if __name__ == "__main__":
    main()

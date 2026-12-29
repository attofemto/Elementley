# Elementley

Elementley is an independent clone of Mendeley Desktop. Each Windows PC can keep the full library offline or download individual documents when you open them. The Android reader connects directly to the same HTTPS WebDAV folder and saves individual PDFs on request.

## Screenshots

Both views use a fictional demo library.

![Elementley library with nested collections, a sortable paper table, and a metadata inspector](docs/screenshots/library.png)

![Elementley PDF reader with a highlighted passage, annotation tools, and the Notes panel](docs/screenshots/pdf-reader.png)

## Read on Android

Install the [Android APK](dist/Elementley-0.2.6-android.apk) on Android 8 or later. Install version 0.2.6 over your current release to keep your saved papers and pending annotations. Sync the library from Windows to a writable WebDAV folder once. The PC can then be turned off.

1. In Elementley on Android, paste the folder URL from **Settings → WebDAV sync** on Windows. For an account, enter your username and password or app password. For a supported share link, leave **Username** blank and enter the share password.
2. Tap **Connect to WebDAV**. Once Elementley verifies the library, it encrypts the connection details and password on your phone using Android Keystore. The library opens immediately. Browse, search and open available PDFs while more papers, collections and notes appear. The progress bar counts changes, which can include many papers or just one edit.
3. Type to filter the list immediately. Tap **All fields** to restrict matching to author, title, year, publication, DOI, tag or citation key. Tap a paper to see its abstract and files. **Open PDF** uses a temporary download. The reader opens full screen. Tap the page once to show or hide controls. Tap the page number to jump, or choose **Notes** to see saved annotations.
4. Tap the download icon beside a paper to keep the main PDF. To keep a supplementary PDF, choose **Make available offline** under that file. Open **Offline** to read saved copies without a connection. Each download keeps the selected revision. If its desktop file is replaced, save the replacement separately.

**Pause** stops the transfer and **Resume** continues with the verified changes already on your phone. The app retries temporary connection problems. If Android stops Elementley, reopen it to resume the initial load. Editing becomes available when the full library history has been checked. Use the refresh arrow for later changes from the desktop. On a private network, the phone needs access to the WebDAV server when connecting or opening an online PDF.

### Combine filters on Android

Choose **Author** and type `franco chen` to find papers with both names in the author list. Tap the **filter +** icon beside the text, choose **Title**, and enter `light`. The paper must match both filters. The result count, alphabetical index and collection totals update as you type.

Tap a saved filter above the results to edit it, **×** to remove it, or **Clear all** to reset the search. Filters follow you between **Library**, **Favorites** and **Offline**. They also stay in place when you pick a collection.

### Browse and open papers on Android

- Tap **☰** or **Collections**, or swipe in from the left. Expand a branch with its chevron. Picking a collection includes papers from its subcollections. **All collections** clears the filter. Choose an icon on the desktop and sync. Refresh on Android to see that icon in the drawer and beside the selected collection.
- Drag along the letters on the right to jump through visible collections or papers. The large letter shows your position. Tap **Title A–Z** to change to **Author A–Z** or **Newest first**. Elementley remembers your choice. The letter index appears for alphabetical lists with more than one initial.
- Tap a paper and choose **Add to Home screen**, then confirm with your launcher. The shortcut opens the main PDF if available, or the paper details. The paper title will be visible on your home screen. Choose **Make available offline** separately to keep the PDF on your phone.
- Under **⋮ → Settings**, **Ask before downloading PDFs without Wi-Fi** is on by default. **Download once** allows just that download. This applies when opening or saving a PDF, including from shortcuts. Saved files open without a prompt.

### Full-screen reading

Turn the phone sideways to read at screen width. Drag or flick vertically to scroll continuously through page breaks in either direction. Touch the paper to stop a glide. Double-tap to see the whole page or zoom in again. Pinch to adjust zoom. Swipe sideways between pages at page width or smaller, or tap once and use the arrows. Tap an existing note to read it. Swipe inward from the screen edge to reveal Android navigation.

New offline downloads remember which paper and attachment you chose, even when other entries use the same PDF. An older download may ask you to confirm its paper or offer read-only access. Open the intended file from **Library** to edit it. There is still only one local download of identical PDF content.

### Highlight and comment on Android

- Hold a word and drag across the passage, or tap the page to reveal **Highlight** and drag. Rotating the phone preserves the draft and selection for the same PDF. Choose **Save highlight** or **Comment** to attach text to the highlight.
- For a standalone comment, tap **Comment** with no selection, then tap a spot on the page. This also works on scans. Tap a saved mark to read its comment or open **Notes** to jump to a page.
- Each edit saves locally. Elementley queues the annotations and sends them automatically over Wi-Fi, including while the app is in the background. The sync folder needs write access. If the server requires a VPN, keep it connected on Wi-Fi. Tap a pending sync message to retry.
- The Windows app applies incoming annotations to the managed PDF during its next sync. The paper keeps its existing collections. Use the Android refresh arrow to pick up changes made on another device.

Removing a download affects only this phone. **Sign in again** updates credentials for the same library. After pending annotations sync, **Disconnect** clears the local sign-in, index and downloads. [Android build and test instructions](android/README.md)

## Install on Windows

1. Download [Elementley 0.1.6 for Windows x64](dist/Elementley-0.1.6-win-x64.msi) and open the MSI. Save your edits and close the Elementley window before upgrading. Run the new MSI directly. [SHA-256 checksum](dist/Elementley-0.1.6-win-x64.msi.sha256)
2. Select **Next**. On **Destination Folder**, keep `%LOCALAPPDATA%\Programs\Elementley` or select **Change** to choose a dedicated local folder your Windows account can write to.
3. Select **Next → Install**, then **Finish**. Open **Elementley** from the Start menu.

The folder choice applies to the app and its bundled runtime. Your library and settings stay in `%LOCALAPPDATA%\Elementley` unless you have configured a separate data folder. Upgrades from version 0.1.1 onward remember your chosen installation folder.

The 28 MB download installs about 103 MB of app files. The MSI includes Python, its libraries, the PDF viewer, and citation styles. You can install it offline after downloading it. The package installs for your Windows user and appears in **Settings → Apps → Installed apps**. OCR for scanned PDFs uses a separate Tesseract installation.

For an unattended install, run this from Command Prompt in the download folder. Set `INSTALLFOLDER` to the full destination path or omit it to accept the default.

```bat
msiexec.exe /i ".\Elementley-0.1.6-win-x64.msi" /qn INSTALLFOLDER="D:\My Apps\Elementley"
```

### Upgrade or uninstall on Windows

Starting with 0.1.3, the MSI stops the installed background process before replacing or removing its files. The check also runs when you repair the installation or choose a different installation folder during an upgrade. It works even if you closed the window earlier. If setup cannot safely stop a busy process, let it finish and retry. The MSI leaves your separate library and settings in place.

After an upgrade, open **Elementley** from the Start menu. This starts the updated backend. If you see **Unknown settings: mirror_documents** on an older installation, upgrade directly to 0.1.3 or later. A separately launched source checkout uses its own process. Stop that copy before using the installed app.

## Launch Elementley

Open **Elementley** from the Start menu to start the local backend and open a dedicated Edge or Chrome window. Launch it again to return to the existing window. The backend keeps watching the inbox and synchronizing after the browser window closes.

After you resize and close the dedicated window, Elementley restores its size the next time it opens. A window closed maximized reopens maximized.

If the library folder is configured through a Windows junction, the launcher checks the underlying folder so it can reuse the running backend and dedicated browser profile.

The MSI build verifies the Python runtime archive, PDF.js browser bundle, citation styles and locale before packaging them. PDF rendering and citation formatting use those local assets. Choose among APA 7, IEEE, ACS, Chicago author–date, Harvard (Cite Them Right), MLA 9, Nature, Vancouver (NLM), AMA 11, American Physical Society, Optica, and Science. [Citation Style Language styles](https://github.com/citation-style-language/styles/tree/3e7cf0b65bafe78080e78beba9050a7b7acf7d6e)

The default app data folder is `%LOCALAPPDATA%\Elementley`. Set `PAPER_LIBRARY_HOME` before launch to run with a separate library, for example when rehearsing migration or sync.
The launcher checks the running backend's data folder before reusing it. If port 8765 is already serving another library, close that backend before opening the requested one.

```powershell
$env:PAPER_LIBRARY_HOME = Join-Path $env:LOCALAPPDATA 'Elementley-Interop'
$install = Get-ItemPropertyValue -LiteralPath 'HKCU:\Software\Elementley\Installer' -Name InstallFolder
& (Join-Path $install 'Elementley.exe')
```

For scanned pages, install Tesseract and make `tesseract.exe` available on the PATH used to launch the backend. A Conda installation at `.ocr-runtime` in the app folder also works. In **Settings**, choose installed OCR language codes, such as `eng` or `eng+ces`. [Tesseract installation guide](https://tesseract-ocr.github.io/tessdoc/Installation.html)

Elementley refreshes the local full-text index when the PDF decoder or OCR runtime changes. The index is generated separately on each PC.

## Rebuild the Windows MSI

To build from source, use x64 Windows with 64-bit Python 3.11 or later, the Windows .NET Framework C# compiler, and a .NET 8 or later runtime available through `dotnet`. Run this command from the repository root.

```powershell
python -I .\installer\build_msi.py
```

The build runs in a temporary directory. It compiles the launcher and downloads and verifies the pinned WiX tools, Python runtime, dependency wheels, PDF.js and citation assets. It writes the offline MSI and SHA-256 checksum to `dist/`. Pass `--output-directory` to build into another folder. Bump the version in `pyproject.toml` before releasing an upgrade.

## Organize and annotate

1. In **Settings**, choose separate folders for the watched inbox, managed PDFs, and BibTeX exports. The default PDF path template is `{year}/{firstAuthor}/{title}.pdf`. Use **Preview moves** to check how a template change will reorganize the managed files.
2. Use **Add files**, choose **Add folder**, or drop PDFs or a folder into the library. Folder imports include PDFs in subfolders and use the collection selected when the import began. You can also drop PDFs into the watched inbox. Sort the paper table by its column headings or narrow it using the metadata filters. Edit the selected paper in **Details** and use **DOI lookup** to preview corrections. Enter a **Short publication name** or select the abbreviation in the preview when Crossref supplies one. Citation styles that request the short name use it, and journal entries in BibTeX export it as `shortjournal`. Update each editing PC before syncing changes to this field. Turn on **Recycle inbox files after verified synchronization** to clean up successfully synchronized imports.
3. Double-click a paper to open a PDF tab. Elementley remembers the page, scroll position, and zoom for each PDF revision on this PC, even after you close the app. Opening a search result or annotation jumps to its page. Highlight text or an area on a scan, or add notes. Reopen the managed PDF in a desktop reader to see the saved annotations.
4. Add articles to collections in **My Library**. The app writes each collection’s `.bib` file to your export folder. Select **Copy citation** or use **Ctrl+Shift+Y**, configurable in **Settings**, for a formatted reference. Choose **Copy as → LaTeX citation command** to copy `\cite{Key}` with the same key used in the export. In the PDF reader, these actions use the paper in the active tab.

A collection named **Laser optics** exports to `Laser-optics.bib`. Elementley adds a suffix when filenames collide and keeps the assigned filename after a collection rename. Use the actual filename stem in LaTeX, for example `\bibliography{Laser-optics}`, with the export folder on your bibliography search path. When Elementley renames a verified legacy `collection-….bib` file during the upgrade, update any `\bibliography` commands that still name the old file.

In the paper table, **Ctrl+click** toggles a paper in the selection and **Shift+click** selects a range. With a paper title focused, use **Ctrl+Space** to toggle it or **Shift+Up/Down** to extend the range. Choose **Add selected to collection** to file the selection. **Copy citations** and the configured shortcut copy the selected papers as one bibliography in the current CSL style. The **Copy as** menu also offers BibTeX entries and one LaTeX command with the selected keys in table order, such as `\cite{KeyA,KeyB}`.

Open **Edit collection → Move collection to Trash** to remove a collection and its subcollections from the library tree. Their papers stay in **All Documents** and in other active collections. In **Trash → Removed collections**, choose **Restore** to recover the original folder structure and memberships. Removed collections keep their last BibTeX export on disk. Restoring regenerates the same filenames. Update each synced PC before syncing collection removals.

Choose **Add tags** with multiple papers selected to append tags to their current lists in one save. Enter one tag per line or use commas or semicolons. If a selected paper has a tag conflict, resolve it in **Conflicts** before applying the group edit.

Use the star and status dot in the literature table to set Favorite and Read or Unread. Choose a column heading to sort. **Added** uses the recorded import date or an available Mendeley creation date. A dash shows an unknown date.

**Favorites** lists starred papers. **Unsorted** lists papers outside all collections. **Recently Added** includes papers added up to 14 calendar dates ago. **Recently Read** shows papers from the 20 most recently opened PDF attachments, with the **Last Read** column. Opening a PDF records reading history independently of its Read or Unread status. That history syncs when WebDAV sync is configured.

Use **Add reference** to enter a citation before you have a PDF. If you're in a collection, Elementley files the reference there and includes it in that collection's `.bib` export. When the file is available, select the reference and use **Contents → Main PDF → Attach main PDF**. The attachment keeps the reference's existing metadata, citation key, date, and collections.

To bring in a bibliography, choose **Add reference → Import BibTeX**, select a `.bib` file, and choose **Preview import**. Check the citation keys, warnings, and destination collection before choosing **Import references**. Elementley preserves citation-key spelling and existing edits on matching references. Distinct papers that share a key are flagged for review. The import reads reference metadata. Attach PDFs separately or use the one-time Mendeley migration for matching original PDFs and eligible legacy annotations.

**Automatically mark papers as read** is off by default. Enable it under **Settings** to check the active main PDF every 30 seconds. When the visible position passes 60% of the paper, Elementley can mark it as read. After reopening at a saved spot, scroll or navigate the PDF to resume automatic progress checks. A manual or synchronized read-status change made after opening that PDF takes precedence.

To attach supporting material, select a paper and open **Contents → Supplementary files → Add files**. Supplementary PDFs open and accept annotations in the reader. Other file types download in their original format. Each synchronized PC keeps a local copy with the paper.

In **Contents**, choose **Remove** next to a main or supplementary file, then confirm **Remove from paper**. Elementley keeps the managed copy and its annotations. Open **Removed files** to restore a file and choose a revision when several are available. Update every synced PC before syncing file removals. When another PC edits the same file offline, both choices appear in **Conflicts** and Elementley shows the last agreed PDF until someone resolves them.

In an open PDF, **Contents** also shows the document's embedded outline. Expand a section to see its headings. Select a heading to jump to it, and use **Back** and **Forward** to revisit the earlier page and scroll position.

The reader’s **Notes** pane lists notes and highlights from every page of the open PDF. Select a mark to jump to its position. **Back** and **Forward** retrace those jumps. You can edit marks made in Elementley from the list, including while you’re on another page.

Choose **Annotation color** in the PDF toolbar to set the color for new text highlights, area highlights, and sticky notes in the current browsing session. To recolor an existing mark, choose **Edit** beside it in **Notes**. Saving embeds the color in the managed PDF.

Hold **Ctrl** and scroll over the PDF to zoom the document. The toolbar zoom buttons use the same range.

Press **Ctrl+F** or choose **Find** to search the open PDF. Use **Ctrl+G** and **Ctrl+Shift+G** to step through matches. Find marks selectable matches on the page and shows a text excerpt for matches from indexed scans. Press **Esc** to close Find.

Select **Move to Trash** to hide a paper from active collections, search results, and generated BibTeX. Open **Trash** to read the paper or download its files. **Restore** returns the paper to its existing collections with its files and annotations. Use **Remove from collection** to remove only a paper's direct membership in the selected collection. Update Elementley on all synchronized PCs before syncing a Trash change. If an offline edit overlaps a Trash action, choose the paper's location in **Conflicts**.

## Migrate from Mendeley once

1. Register an application with Mendeley using the callback `http://127.0.0.1:8765/api/v1/migration/callback`. Keep the application ID and secret available for the migration form. [Mendeley application registration](https://dev.mendeley.com/reference/topics/application_registration.html)
2. In **Settings**, choose **Open migration**, enter the application ID and secret, and continue to Mendeley to sign in. Return to Elementley and select **Check sign-in**. If you closed the Mendeley tab, use **Cancel sign-in** to start again.
3. If Elementley already holds the pilot, keep **Existing pilot papers only** selected. Elementley checks the existing PDF copies for exact matches. You can also supply a folder containing the exact archive copies. To preserve the pilot papers’ folder paths, check **Include Mendeley collections**. This reads personal folder names and their membership IDs, including IDs outside the pilot. The preview keeps the pilot memberships and the folders needed for their paths. [Mendeley folder API](https://dev.mendeley.com/methods/#folders)
4. To import the full library, choose **Full Mendeley library** and supply the archive root. Expand **Exact PDF matches**, **Collections**, and **Papers without local PDFs** in the preview when available. Choose a PDF for each DOI suggestion you can confirm before importing. You can reopen a completed preview while the backend is running and Mendeley remains connected. Review your DOI selections after reopening.
5. After import, check collections, citation keys, and an annotated managed PDF. The migration report identifies unmatched files and legacy annotations skipped because their exact file or coordinates could not be verified. The app disconnects the Mendeley account after migration.

## Connect another PC through WebDAV

Use a dedicated, writable folder on an HTTPS WebDAV server. Elementley uses HTTP Basic authentication over TLS. The server must support listing and creating folders (`PROPFIND`, `MKCOL`), reading and writing files (`GET`, `PUT`), moving files without overwriting existing ones (`MOVE` with `Overwrite: F`), and deleting temporary uploads (`DELETE`). Android also uses `HEAD` when publishing annotations. A plain HTTPS download link cannot provide these operations.

1. Open **Settings → WebDAV sync** on the first PC. Enter the direct folder URL, for example `https://dav.example.org/storage/Elementley`, and the account credentials. Existing supported share links continue to work.
2. Choose **Test connection** to check the folder before saving, then **Save settings** and use **Sync**. Check **Activity** for the result. The application stores PDF bases and change records in the remote folder. The organized PDFs and BibTeX files are generated on each PC.
3. Install the same Elementley version on the other PC. Start with an empty local library and point **Settings → WebDAV sync** at the same folder. Before saving, choose whether to **Keep all documents offline on this PC**. Save and sync. Each PC can use its own watched, managed, and BibTeX directories.
4. Changes made offline are queued. After both PCs reconnect, check **Conflicts** for edits that need a decision. Confirmed resolutions synchronize like other changes.

### Check the running version and WebDAV connection

Open **Settings** to see **Running backend**. This version comes from the process serving that window. After an upgrade, reopen Elementley from the Start menu if the older service is still running.

- **WebDAV account** — Enter the direct folder URL, your username and a password or app password. For a folder whose path ends in `/s/name`, choose **Use WebDAV account** if Elementley detects a share link.
- **Share link** — Use a password-protected link such as `/s/token` or `/index.php/s/token` on servers that expose shares at `/public.php/dav/files/token`. Elementley supplies the share login internally. Enter the share password.
- **Test connection** checks read access to the folder and looks for the library identifier. It uses the password you entered or the password saved for that exact account and URL. It does not save settings, upload files, start a sync, or test write permission.

For a private server, run **Test connection** on the affected PC. A DNS error means the PC could not resolve the server name. If the server uses Tailscale, check that the PC is connected to the right network and using its DNS settings. If the test succeeds and sync fails, check **Activity** for the failing step and confirm that the folder allows editing. When reporting an issue, share the version and the error text. Keep the link and password private.

### Follow a large library sync

The toolbar shows how many changes have been applied out of the number missing when this sync started. Select the indicator while syncing to open **Activity**. It shows the remote total, how many changes this PC needed, how many it downloaded and applied, file checks, uploads, and time spent in each phase. A single import can contain many papers, and each paper can have several changes.

![Elementley Activity during a test library sync, showing 299 of 1,025 changes applied](docs/screenshots/sync-activity.png)

You can browse papers as they arrive. If progress pauses, Activity reports how long it has been since the last update. A slow response after 15 seconds or a possible stall after 60 seconds can also mean a large transfer is still running. Check the phase and the connection before retrying.

Elementley reads up to four change records concurrently and checks each record against its SHA-256 identity. It applies changes after their parents, saving each accepted change and its cloud-only file references in one local transaction. After an interruption, reopen the app and leave it connected. It scans the folder again and requests only missing records. The remaining count can therefore be smaller after a restart.

The running backend exposes these counters and timings in `sync_progress` at `/api/v1/status`. The Windows launcher writes numeric progress and phase summaries to `%LOCALAPPDATA%\Elementley\launcher-service.log` during a transfer. The launcher starts a fresh log at startup.

### Choose what to download on each Windows PC

Both modes upload new PDFs and supplementary files and sync metadata, collections, and annotations. You can search the whole catalog and export collection bibliographies in either mode.

- Leave **Keep all documents offline on this PC** checked (the default) to download every file. After sync completes, you can open any paper offline.
- Uncheck it to save disk space on that PC. Browse the catalog and synced notes without downloading attachments. Open or download a **Cloud only** file while connected to the server to keep it on this PC. Its supplement is a separate download. Full-text search covers PDFs indexed on this PC.

Turning the option off keeps existing copies. Turn it back on and sync to download the remaining files. The choice stays on this PC.

## Verify the app

To test large library sync with an installed Windows build, run the following command from the matching repository checkout in PowerShell. Adjust the installation path if needed. The test starts an isolated backend with a temporary library and a local WebDAV fixture, interrupts a transfer, resumes it, and opens a PDF twice to check that only one copy downloads.

```powershell
& "$env:LOCALAPPDATA\Programs\Elementley\runtime\python.exe" -I -B tests\verify_installed_sync.py
```

The Edge test `tests\verify_sync_progress_browser.py` covers the toolbar, live Activity updates, slow responses and keeping unsaved edits while papers arrive.

The automated tests use temporary libraries and simulated HTTP services. To run them from source, prepare a separate development environment and verified browser assets.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e . 'pytest>=8,<10'
.\.venv\Scripts\python.exe -I .\installer\prepare_assets.py
.\.venv\Scripts\python.exe -m pytest -q
```

With Playwright installed in the app environment, run `tests\verify_pdf_reader_browser.py` with the same Python executable to test the reader against a temporary library in Edge. Use `--channel chrome` for an installed Chrome or `--browser-executable` for a portable browser. The test checks cross-page Notes jumps, navigation history, and saving an edit to the managed PDF. It includes image-only search when Tesseract is available.

On a Windows build machine, run `tests\verify_msi_upgrade.py` to exercise installation, upgrade from a running 0.1.5 backend, repair, settings persistence, and removal. The test retrieves the selected older MSI and its checksum from local Git history into a temporary folder. For a shallow checkout, supply both files in `dist/` or use a full clone. This opt-in test downloads the pinned WiX tools and runs Windows Installer on temporary per-user packages with unique product codes, a separate local port and a disposable library.

Run `tests\verify_connection_browser.py` to check the running version, share links, account usernames, password handling and read-only tests in Edge with synthetic credentials and a simulated server.

Run `tests\verify_on_demand_browser.py` to test the per-PC download setting, cloud-only browsing, and offline reopening with disposable libraries and a simulated WebDAV server.

Run `tests\verify_literature_browser.py` to test the compact table and paper-state controls. Run `tests\verify_article_trash_browser.py` to test Trash, Restore, and conflict updates across browser tabs. Both use disposable libraries.

Run `tests\verify_folder_import_browser.py` to check the native folder picker, recursive directory drops, and destination collection during a batch. Run `tests\verify_metadata_browser.py --facets-only` to check exact facet choices and typed partial matches with synthetic metadata.

Run `tests\verify_attachment_detach_browser.py` to check removal and restoration in the library and reader, including what happens to open tabs after a synchronized removal.

Run `tests\verify_collection_removal_browser.py` to check nested collection removal, restoration, and BibTeX updates while an unrelated collection or an open PDF remains available.

Run `tests\verify_literature_selection_browser.py` to exercise keyboard and mouse selection, collection filing, and formatted citations, BibTeX, and LaTeX copying in the browser clipboard. With `pdflatex`, `bibtex`, and `pdftotext` on PATH, add `--compile-bibtex` to compile the command and BibTeX read back from the clipboard.

Run `tests\verify_windows_citation_clipboard.py --channel msedge` or `--channel chrome` to check the library button, configured shortcut, and reader button against the real Windows clipboard. The headed browser uses a disposable library and profile. The test starts with an empty clipboard and clears each synthetic result after verifying its exact text.

Run `tests\verify_bulk_tags_browser.py` to check tags on multiple selected papers, refresh the tag filter, and verify that a tag conflict prevents a partial save.

Run `tests\verify_bibtex_import_browser.py` to check preview before saving, preserved citation keys, collection exports, duplicate-key warnings, and safe reruns. This rehearsal uses a disposable library.

Run `tests\verify_latex_collection.py` with `pdflatex`, `bibtex`, and `pdftotext` on PATH to compile a copied LaTeX citation against a generated collection export. It also checks that renaming the collection preserves the bibliography filename and bytes.

Run `tests\verify_launcher_foreground.py --setup-only` to check reuse alongside a same-title page on a private Windows desktop. Run `tests\verify_launcher_foreground.py --auto-foreground` on the interactive Windows desktop to check the handoff after the disposable starter obtains focus. The same runner without either option waits for **Verify foreground** in the starter window.

Run `tests\verify_metadata_browser.py` with Tesseract installed and internet access to test metadata filters, OCR page search, and live Crossref and DataCite correction using public example DOIs. Run `tests\verify_portable_annotations_browser.py` with `pdftoppm` and `openssl` on PATH to reopen synthetic annotated PDFs in independent PDF engines and check signed and locked files. Both runners use disposable library data.

Run `tests\verify_author_extraction_browser.py` with the original Chemical Physics and Science PDFs from the two author reports, in that order. The runner verifies the input hashes, imports both PDFs one after the other through **Add files**, and compares the authors in the library and reader with the printed bylines.

For a live rehearsal, use fresh app data on two PCs, a dedicated test WebDAV folder, and copies of sample PDFs. Annotate the same PDF on both PCs while disconnected and edit one metadata field differently on each. Reconnect in both orders, check that both highlights appear in an independent reader, resolve the field conflict, and check that a fresh library can download the result. Drop another PDF while the browser is closed, locate it by page text, and compile a LaTeX document using a generated collection’s `.bib` file.

`tests\verify_windows_webdav_hosts.py` records the separate-PC evidence. Use `prepare <empty-home> <rehearsal-uuid> <first-editor> <role>` on each PC before launching Elementley with `PAPER_LIBRARY_HOME` set to that home. Use `workstation`, `laptop`, and `fresh` as role names. All three PCs use the same UUID and first-editor name for one reconnect order. Run `capture <test-home> <empty|offline|conflicted|converged> <receipt.json>` at each applicable checkpoint. Then use `compare <workstation.json> <laptop.json> <fresh.json>` with the converged receipts. The comparison checks three distinct Windows installations, the canonical change journal, attachment checksums, and local PDF and BibTeX outputs. Keep the offline and conflict receipts with the comparison, and use fresh homes and a separate test folder for the other reconnect order.

The opt-in integration suite uses a disposable account on a WebDAV server running on the same PC. Set `ELEMENTLEY_WEBDAV_TEST_URL` to an existing loopback test folder, for example `https://127.0.0.1:8443/storage`, and supply `ELEMENTLEY_WEBDAV_TEST_USER` and `ELEMENTLEY_WEBDAV_TEST_PASSWORD` in the test process. Run `pytest tests/test_webdav_live.py -q`. When the server uses HTTPS, the suite also tests saving a test app password in Windows Credential Manager and signing in through Elementley's Settings API.

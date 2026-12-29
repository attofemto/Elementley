# Elementley for Android

This standalone reader connects to the same WebDAV sync folder as Elementley for Windows. It reads the format 1 `library.json` and the change records under `commits/`, checks their identities, and rebuilds the catalog on the phone. Refresh reuses verified metadata and rejects incomplete histories.

## Connect your library

1. Sync the library from Windows once. The server must provide a dedicated HTTPS WebDAV folder with Basic authentication and support for `GET` and `PROPFIND`. Publishing annotations also requires `HEAD`, `MKCOL`, `PUT`, `MOVE` with overwrite disabled, and `DELETE` for staging cleanup.
2. In Android 0.2.6, enter the final **WebDAV folder URL or share link**. For a direct folder such as `https://dav.example.org/libraries/Elementley/`, supply your **Username** and **Password** or app password. For supported share links ending in `/s/token` or `/index.php/s/token`, leave the username blank and use the share password. A regular web page or a folder of loose PDFs cannot serve as the sync folder.
3. Tap **Connect to WebDAV**. The app downloads catalog records first. It fetches a PDF only when you open it or select **Make available offline**. Use **Settings → Sign in again** if your credentials change.

After a successful descriptor check, the app encrypts the URL, username, password and library ID using an Android Keystore key. They are stored in the app’s private no-backup directory. Disconnect removes the saved connection and its key. Installing the APK over a signed release preserves the existing sign-in. If the older version never finished connecting, enter the password once after upgrading.

During the initial load, a foreground service keeps metadata transfers running when you lock the screen. The library displays batches of verified changes once their parents are available. The read-only preview uses a separate checkpoint. Only a complete history can replace the writable index or acknowledge pending annotations. Pause saves progress, and an interrupted load resumes when you reopen the app. A network failure leaves the cached library available. Tap **Resume** if automatic retries run out.

Opening a file fetches the selected `objects/<sha256>.pdf` into private temporary storage and checks its SHA-256. Closing the reader removes the temporary download. Startup clears interrupted downloads. Explicit downloads live in private app storage with a snapshot of the paper title and filename. They stay available if a desktop edit replaces the source PDF.

Open the collection drawer with the menu button or a swipe from the left. Check that the right-hand letter index jumps to visible folders and updates when branches collapse. In the library, check both alphabetical orders and the chronological view. Opening and dismissing the drawer should preserve your place in the results.

With Wi-Fi off, test both **Open PDF** and **Make available offline**. Cancel a request, then try **Download once** and check that the following request still prompts. Turn off the prompt in **Settings** to allow downloads on any network. Pin a paper using **Add to Home screen** and approve it in a compatible launcher. Its title and an opaque identifier go to the launcher. Disconnecting invalidates old shortcuts.

The reader draws a strip of pages behind a tap-to-toggle overlay. A small cache prioritizes pages near the viewport. Drag slowly through a page break, then flick in each direction and touch to stop. While two pages are visible, place a note below the break and a highlight above it. Verify the page numbers in **Notes**. Landscape starts at page width. To check the reader, open a paper, rotate to landscape and drag down the page. Show and hide the controls, checking that the visible text stays in place. Double-tap to check the whole page. Start a comment and rotate before saving. The editor should keep the text and target, and Save should produce one note. Check two records sharing identical PDF bytes by saving the second record offline and adding a note through **Offline**. The second record should receive the note.

Android draws the shared annotations over the original PDF. PDFBox supplies text positions and crop geometry. Text selection requires a text layer. Scans support point comments. Signed, locked, conflicted and detached revisions are read-only.

Each local mark is saved as a durable, immutable change with the attachment ID, PDF hash and observed parent changes. A persisted Android job binds requests to an active Wi-Fi network. Android must identify Wi-Fi as the transport, including when a VPN is in use. The job checks the existing object with HEAD, stages the change, verifies its bytes and publishes it using MOVE with overwrite disabled. Retries reuse the change ID. The queue retains the edit until a verified remote record is present in the local catalog. The PDF download preference is independent of Wi-Fi-only annotation uploads. Manual catalog refreshes work on any network.

### Field filters

**All fields** searches the same metadata as before. In a specific field, all words must match within that field in any order, ignoring case and accent marks. The plus button keeps the current query while you choose another field. The results and drawer counts use the same filter snapshot, and rotating the device preserves both the input and the applied filters.

Offline downloads store title, authors, year, publication, DOI, tags and citation key separately. Downloads saved before 0.2.5 grouped the last four fields together. For these, individual filters use the local catalog when the exact copy can be linked unambiguously. **All fields** still searches the saved keywords and filename.

### Collection icons

The drawer and active collection label use the desktop collection’s synced icon. Missing, cleared or unknown icon IDs use the standard folder. The 14 Lucide icons are bundled as Android vector drawables with their license, so they also work offline. To refresh the bundled artwork after editing the desktop catalog, run `python android/collection_icons.py` from the repository root. Add `--check` to check for differences without writing files.

## Build

Open this directory in Android Studio or use the Gradle wrapper. The build uses a JDK compatible with Gradle 9.3.1 and Android Gradle Plugin 9.0.1, Android SDK Platform 36 and Build Tools 36.0.0. It was tested with JDK 25 on Windows. Set `JAVA_HOME` and `ANDROID_HOME` to those installations. The initial build downloads the pinned build dependencies.

```powershell
.\gradlew.bat testDebugUnitTest lintDebug assembleDebug
```

The debug APK is written to `app/build/outputs/apk/debug/app-debug.apk`. For a signed build on Windows, run the following command in this directory.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\build-apk.ps1
```

The script runs the tests and lint, builds and signs the release, verifies its signature and places the APK and SHA-256 file in the project’s `dist` directory. It accepts explicit `-Sdk` and `-Jdk` paths. On first use it generates a local signing identity in `%LOCALAPPDATA%\ElementleySigning`. The password file uses Windows Data Protection for the current Windows user. Keep access to this identity for in-place upgrades. A different signing identity requires uninstalling the app and downloading any offline copies again. Keep signing material out of Git.

## Test with an emulator

Use a disposable emulator with Android 8 or later. From the repository root, use the Windows app’s Python environment to run a synthetic WebDAV library. The fixture accepts annotation changes through the Windows store and validates their coordinates against the source PDF.

```powershell
.\.venv\Scripts\python.exe android\tests\serve_library.py --port 19281
```

In a second terminal, install the debug build on the emulator and forward its loopback port to the test server.

```powershell
adb -e install -r android\app\build\outputs\apk\debug\app-debug.apk
adb -e reverse tcp:19281 tcp:19281
```

1. Connect to `http://127.0.0.1:19281/s/demo` with username blank and password `test`. Only the debug build permits HTTP for the loopback fixture. The release uses HTTPS.
2. Check that the library shows three papers and the server logs zero PDF requests. Choose **Author**, type `franco chen` and check for one result. Switch to **Title** without changing the text and check for zero. Return to **Author**, tap the filter plus icon, choose **Title** and type `light`. Check for one result after rotation, then choose **Clear all** and open **Collections**. Check the atom beside **Photonics**, the microscope beside **Waveguides**, and the plain folder beside **Reading list**. Select **Photonics** and verify that the atom appears above the two results, including the paper in **Waveguides**.
3. Open and close the supplementary PDF for **Mapping light in optical fibers**. Save its main PDF using the download icon. Check for one request per PDF in the server log.
4. Run `adb -e reverse --remove tcp:19281` and `adb -e shell am force-stop io.elementley.mobile`. Launch Elementley again. Open the saved file in **Offline**, change pages and check the page 2 note. Refresh should report a connection error and preserve the catalog.
5. Restore the port forward with `adb -e reverse tcp:19281 tcp:19281`. Run `adb -e shell svc wifi disable`. Select a phrase using **Highlight**, attach a comment and add a standalone comment. Confirm that the queue survives a restart and no changes upload over mobile data.
6. Put Elementley in the background and run `adb -e shell svc wifi enable`. Check the server log for one accepted change per edit, zero PDF transfers during publication and an empty pending queue after refresh.
7. Remove the download. Check that **Offline** is empty and the paper remains in **Library**. Stop the fixture with Ctrl+C.

### Rehearse a large library and interrupted sign-in

Use a fresh disposable emulator or disconnect from the synthetic library. Run the fixture below instead of the three-paper example and use the same port forwarding and sign-in instructions.

```powershell
.\.venv\Scripts\python.exe android\tests\serve_library.py --port 19281 --papers 2000 --batch-size 1 --delay 0.07
```

- Search for `franco` and open the PDF while the paper count is still growing. Editing should be disabled during the initial import.
- Pause, relaunch and resume. Lock the screen for several seconds and verify that the count advances. Run `adb -e shell am force-stop io.elementley.mobile` mid-transfer. Reopen the app and check that the cached papers appear without entering credentials.
- Remove the port forward for several seconds, then restore it. The app should show the interruption, keep partial results and eventually show 2,000 papers. Disconnect and verify that relaunching shows an empty sign-in form.

To exercise a single large desktop import, repeat with `--papers 2000 --batch-size 1997 --keep-alive`. The server should log one GET for the large record. This mode keeps the connection open because some emulator port forwards truncate multi-megabyte responses when the test server closes the socket immediately after sending them.

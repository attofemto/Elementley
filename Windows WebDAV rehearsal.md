# Elementley rehearsal on three Windows PCs

Use the same archive on a workstation, a laptop, and a third Windows PC. Compare each archive's SHA-256 with the package checksum. Have two empty, dedicated writable WebDAV folders ready, one for each reconnect order. All edits below use the included synthetic PDFs and disposable library homes.

## Create the archive once

On the build PC, run `tests\package_windows_rehearsal.py` from the repository root with the development Python environment, including Playwright, and a destination ZIP path. The packager reads the version from `pyproject.toml`, verifies the corresponding Windows MSI against its SHA-256 file in `dist`, and prints the resulting archive checksum. The archive includes the MSI and checksum, this guide, the verifier and six synthetic PDFs.

## Set up each PC

Have Microsoft Edge or Google Chrome available. Extract the archive and open 64-bit PowerShell in its `Elementley` folder. Check the installer before opening it.

```powershell
$msi = @(Get-ChildItem -LiteralPath .\dist -Filter 'Elementley-*-win-x64.msi' -File)
if ($msi.Count -ne 1) { throw 'Expected one Windows MSI in the rehearsal archive.' }
$msi = $msi[0]
$expected = (Get-Content -LiteralPath ($msi.FullName + '.sha256') -Raw).Trim()
$actual = (Get-FileHash -LiteralPath $msi.FullName -Algorithm SHA256).Hash
if ($expected -ne "$actual  $($msi.Name)") { throw 'Installer checksum mismatch.' }
Invoke-Item -LiteralPath $msi.FullName
```

Finish the installer and choose a writable application folder. Try a custom folder with spaces on at least one PC. The MSI includes Python and all runtime dependencies. Leave the Start menu shortcut closed until you have prepared the test library. In the same PowerShell window, find the selected installation and check that it contains the launcher and Python.

```powershell
$install = Get-ItemPropertyValue -LiteralPath 'HKCU:\Software\Elementley\Installer' -Name InstallFolder -ErrorAction Stop
$python = Join-Path $install 'runtime\python.exe'
$launcher = Join-Path $install 'Elementley.exe'
foreach ($file in @($python, $launcher)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing installed file $file" }
}
$verify = 'tests\verify_windows_webdav_hosts.py'
```

Use one shared rehearsal UUID for three PCs and a different UUID for the other reconnect order. Set the role independently on each PC. Use `workstation` and `laptop` as the first editor in the two runs. Give each run and role an empty library home.

```powershell
$rehearsal = '<shared-UUID>'
$first = 'workstation'
$role = 'workstation'
$env:PAPER_LIBRARY_HOME = Join-Path $env:LOCALAPPDATA "Elementley-Rehearsal-$rehearsal-$role"
& $python -I -B $verify prepare $env:PAPER_LIBRARY_HOME $rehearsal $first $role
if ($LASTEXITCODE -ne 0) { throw 'Could not prepare an empty rehearsal home.' }
& $launcher
```

Wait for the empty library to open before capturing the initial receipt.

```powershell
& $python -I -B $verify capture $env:PAPER_LIBRARY_HOME empty "$first-$role-empty.json"
```

If port 8765 is already in use by Elementley, close that backend before launching a rehearsal home. After identifying the empty library, enter the test WebDAV folder URL and its credentials in **Settings → WebDAV sync** when that PC is ready for its initial sync.

## Seed, edit offline, and reconnect

1. On the workstation, create a parent collection called **Rehearsal** with children **Workstation** and **Laptop**. Import **Merge.pdf**, **Note conflict.pdf**, **Revision conflict.pdf**, and **Trash conflict.pdf**. File them in the parent and add a sticky note named `Agreed note` to **Note conflict.pdf**. Sync the workstation to the test share, then configure the laptop and sync it from the empty home. Wait for the four papers and the note to reach the laptop.
2. Disconnect both editors from the network, or block only the test WebDAV endpoint when using remote Windows access. Open **Sync** on each editor and confirm the failed attempt. Make the edits below and capture the `offline` receipt on each PC using the same command as for `empty`, with a distinct output filename. Keep the two revision replacements in the fixture folder until used.

| Paper | Workstation edits | Laptop edits |
| --- | --- | --- |
| Merge | Set publication to `Workstation journal`, change the title to `Workstation title`, add to **Workstation**, and highlight `Workstation highlight phrase`. | Set year to `2002`, change the title to `Laptop title`, add to **Laptop**, and highlight `Laptop highlight phrase`. |
| Note conflict | Edit the agreed note to `Workstation note edit`. | Delete the agreed note. |
| Revision conflict | Choose **Contents → Replace PDF** and use **Workstation revision.pdf**. | Choose **Contents → Replace PDF** and use **Laptop revision.pdf**. |
| Trash conflict | Move the paper to Trash. | Add a tag named `Laptop edit`. |

3. Reconnect only the declared first editor and confirm its sync completes while the other remains offline. Reconnect the second editor and sync both. Capture `conflicted` receipts and the visible choices on each PC before resolving. Check the agreed title, agreed note, and agreed PDF while the alternatives are open. Check that the publication, year, collection memberships, and both highlights survived. Open the managed merge PDF in a separate reader and confirm both highlights.
4. Resolve the conflicts through Elementley. Sync both editors and repeat **Sync** with no edits. Record the second sync result and verify the journal and PDF marks stayed the same.
5. On the third PC set `$role = 'fresh'`, prepare the empty home, and capture `empty`. Connect it to the same test share. Wait for the complete library, searchable text, organized PDFs, and BibTeX outputs. Gate WebDAV on this PC and confirm a failed sync. Open the merge paper and add the sticky note `Fresh PC offline`. Open the physical managed PDF in a separate reader to confirm the new note and both earlier highlights. Capture `offline`. Reconnect this PC, publish the note, and sync all three PCs.
6. On each PC capture `converged`. Give the three converged receipts to the comparison command below. Keep the empty, offline, and conflicted receipts, the screenshots of the conflict choices and reconnect order, and the synthetic managed PDFs or PDFium fingerprints with the result.

```powershell
& $python -I -B $verify compare "$first-workstation-converged.json" "$first-laptop-converged.json" "$first-fresh-converged.json"
```

Repeat with the laptop reconnecting first in a second test share. Keep both sets of receipts with the archive checksum.

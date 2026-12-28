# Elementley rehearsal on three Windows PCs

Use the same archive on a workstation, a laptop, and a third Windows PC. Compare each archive's SHA-256 with the package checksum. Have two empty, dedicated writable Nextcloud shares ready, one for each reconnect order. All edits below use the included synthetic PDFs and disposable library homes.

## Set up each PC

Have Microsoft Edge or Google Chrome available. Extract the entire archive and open PowerShell in its `Elementley` folder. Setup uses the bundled launcher, PDF.js, and citation assets. It prepares a private 64-bit Python runtime if needed and downloads Python dependencies on the first run. Use the command below so you can set the rehearsal library home before launching Elementley.

```powershell
PowerShell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup.ps1 -BundledAssets
```

Use one shared rehearsal UUID for three PCs and a different UUID for the other reconnect order. Set the role independently on each PC. Use `workstation` and `laptop` as the first editor in the two runs. Give each run and role an empty library home.

```powershell
$rehearsal = '<shared-UUID>'
$first = 'workstation'
$role = 'workstation'
$env:PAPER_LIBRARY_HOME = Join-Path $env:LOCALAPPDATA "Elementley-Rehearsal-$rehearsal-$role"
$python = '.\.venv\Scripts\python.exe'
$verify = 'tests\verify_windows_nextcloud_hosts.py'
& $python $verify prepare $env:PAPER_LIBRARY_HOME $rehearsal $first $role
& .\Elementley.exe
```

Wait for the empty library to open before capturing the initial receipt.

```powershell
& $python $verify capture $env:PAPER_LIBRARY_HOME empty "$first-$role-empty.json"
```

If port 8765 is already in use by Elementley, close that backend before launching a rehearsal home. After identifying the empty library, enter the disposable WebDAV share and password directly in **Settings** when that PC is ready for its initial sync.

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
& $python $verify compare "$first-workstation-converged.json" "$first-laptop-converged.json" "$first-fresh-converged.json"
```

Repeat with the laptop reconnecting first in a second test share. Keep both sets of receipts with the archive checksum.

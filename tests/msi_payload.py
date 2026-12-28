"""Extract a trusted Elementley MSI for Windows tests without running any installer actions."""

import ctypes
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


def _check(code):
    if code:
        raise ctypes.WinError(code)


class _Database:
    def __init__(self, path):
        self.api = ctypes.WinDLL("msi")
        self.handle = ctypes.c_uint()
        # A null persistence argument opens the database read-only.
        _check(self.api.MsiOpenDatabaseW(str(path), None, ctypes.byref(self.handle)))

    def _records(self, sql):
        view = ctypes.c_uint()
        _check(self.api.MsiDatabaseOpenViewW(self.handle, sql, ctypes.byref(view)))
        try:
            _check(self.api.MsiViewExecute(view, 0))
            while True:
                record = ctypes.c_uint()
                code = self.api.MsiViewFetch(view, ctypes.byref(record))
                if code == 259:  # ERROR_NO_MORE_ITEMS
                    return
                _check(code)
                try:
                    yield record
                finally:
                    self.api.MsiCloseHandle(record)
        finally:
            self.api.MsiViewClose(view)
            self.api.MsiCloseHandle(view)

    def rows(self, table, *fields):
        columns = ", ".join(f"`{key}`" for key in fields)
        result = []
        buffer = ctypes.create_unicode_buffer(8192)
        for record in self._records(f"SELECT {columns} FROM `{table}`"):
            values = []
            for index in range(1, len(fields) + 1):
                length = ctypes.c_uint(len(buffer))
                _check(self.api.MsiRecordGetStringW(record, index, buffer, ctypes.byref(length)))
                values.append(buffer.value)
            result.append(tuple(values))
        return result

    def extract_stream(self, name, destination):
        if not name or "'" in name:
            raise ValueError("Invalid MSI stream name")
        buffer = ctypes.create_string_buffer(256 * 1024)
        for record in self._records(f"SELECT `Data` FROM `_Streams` WHERE `Name`='{name}'"):
            with destination.open("xb") as output:
                while True:
                    size = ctypes.c_uint(len(buffer))
                    _check(self.api.MsiRecordReadStream(record, 1, buffer, ctypes.byref(size)))
                    if not size.value:
                        break
                    output.write(buffer.raw[:size.value])
        if not destination.is_file():
            raise ValueError(f"MSI stream is missing: {name}")


@contextmanager
def open_msi(path):
    database = _Database(Path(path).resolve(strict=True))
    try:
        yield database
    finally:
        database.api.MsiCloseHandle(database.handle)


def _payload_files(database):
    directories = {key: (parent, name.split(":")[0].split("|")[-1]) for key, parent, name in
                   database.rows("Directory", "Directory", "Directory_Parent", "DefaultDir")}
    components = dict(database.rows("Component", "Component", "Directory_"))
    for file_id, component, name, size in database.rows("File", "File", "Component_", "FileName", "FileSize"):
        key = components[component]
        parts = [name.split("|")[-1]]  # Use long names, not the optional 8.3 alias.
        seen = set()
        while key != "INSTALLFOLDER":
            if key not in directories or key in seen:
                raise ValueError(f"File outside INSTALLFOLDER: {file_id}")
            seen.add(key)
            key, child = directories[key]
            parts.append(child)
        if any(not part or part in {".", ".."} or any(ch in part for ch in "/\\:")
               for part in [file_id, *parts]):
            raise ValueError(f"Invalid MSI file path: {file_id}")
        yield file_id, Path(*reversed(parts)), int(size)


def extract_payload(msi: Path, destination: Path):
    """Reconstruct INSTALLFOLDER from its embedded cabinet in a new directory."""
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="elementley-cab-", dir=destination.parent) as directory:
        work = Path(directory).resolve()
        cabinet, raw, staged = work / "files.cab", work / "raw", work / "app"
        with open_msi(msi) as database:
            [(name,)] = database.rows("Media", "Cabinet")
            if not name.startswith("#"):
                raise ValueError("Expected an embedded cabinet")
            database.extract_stream(name[1:], cabinet)
            files = list(_payload_files(database))
        raw.mkdir()
        staged.mkdir()
        expand = Path(os.environ["WINDIR"]) / "System32/expand.exe"
        subprocess.run([expand, "-F:*", cabinet, raw], capture_output=True, check=True, timeout=120)
        if {path.name for path in raw.iterdir()} != {key for key, _, _ in files}:
            raise ValueError("Cabinet contents differ from the MSI File table")
        for key, relative, size in files:
            source, target = raw / key, staged / relative
            if not source.is_file() or source.stat().st_size != size:
                raise ValueError(f"MSI file size mismatch: {relative}")
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
        staged.rename(destination)
    return destination

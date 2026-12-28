"""Stage the pinned Windows x64 Python runtime and locked Elementley wheels."""

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile


PYTHON_VERSION = "3.13.17"
PYTHON_SHA256 = "dce409744b088f94c6e37ba41f8100c384c27e029e843237364c602d30d475e5"
PYTHON_URL = f"https://api.nuget.org/v3-flatcontainer/python/{PYTHON_VERSION}/python.{PYTHON_VERSION}.nupkg"
REQUIREMENTS = Path(__file__).with_name("requirements-win-x64.txt").resolve()
RUNTIME_ROOTS = {
    "DLLs", "Lib", "LICENSE.txt", "python.exe", "pythonw.exe",
    "python3.dll", "python313.dll", "vcruntime140.dll", "vcruntime140_1.dll",
}


def stage_python(archive, runtime):
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != PYTHON_SHA256:
            raise ValueError("The private Python download failed SHA-256 verification.")
        stream.seek(0)
        with ZipFile(stream) as package:
            for entry in package.infolist():
                parts = entry.filename.split("/")
                if entry.is_dir() or len(parts) < 2 or parts[0] != "tools" or parts[1] not in RUNTIME_ROOTS:
                    continue
                if any(not re.fullmatch(r"[A-Za-z0-9._-]+", part) or part.endswith(".") for part in parts):
                    raise ValueError(f"Unsafe path in the private Python archive: {entry.filename}")
                target = runtime.joinpath(*parts[1:])
                target.parent.mkdir(parents=True, exist_ok=True)
                with package.open(entry) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
    for name in ("python.exe", "pythonw.exe", "python313.dll", "LICENSE.txt"):
        if not (runtime / name).is_file():
            raise ValueError(f"The private Python archive is missing {name}.")


def install_wheels(runtime):
    python = runtime / "python.exe"
    site_packages = runtime / "Lib" / "site-packages"
    subprocess.run([python, "-I", "-B", "-m", "ensurepip"], check=True, timeout=120)
    pip = [python, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check"]
    subprocess.run([
        *pip, "install", "--index-url", "https://pypi.org/simple", "--no-compile",
        "--only-binary=:all:", "--require-hashes", "--target", str(site_packages),
        "--requirement", str(REQUIREMENTS),
    ], check=True, timeout=300)
    subprocess.run([*pip, "check"], check=True, timeout=60)

    # Entry point executables and the build-only pip carry no runtime responsibilities.
    build_files = [
        runtime / "Scripts", site_packages / "bin", site_packages / "pip",
        runtime / "Lib" / "ensurepip", *site_packages.glob("pip-*.dist-info"),
        *runtime.rglob("__pycache__"),
    ]
    for path in build_files:
        if path.is_dir():
            if not path.resolve().is_relative_to(runtime):
                raise ValueError(f"Build-only path is outside the private runtime: {path.name}")
            shutil.rmtree(path)


def stage_runtime(destination):
    destination = destination.absolute()
    parent = destination.parent.resolve()
    target = parent / destination.name
    if destination.resolve() != target or destination.is_symlink():
        raise ValueError("Choose a runtime destination that is not a linked directory.")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ValueError("Choose an empty or nonexistent runtime destination.")
    parent.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix="elementley-stage-runtime-", dir=parent) as directory:
        work = Path(directory)
        archive = work / f"python-{PYTHON_VERSION}-win-x64.nupkg"
        runtime = work / "python"
        print(f"Preparing private Python {PYTHON_VERSION} and the locked Windows wheels.", flush=True)
        with urlopen(PYTHON_URL, timeout=45) as response, archive.open("xb") as target_file:
            if response.geturl() != PYTHON_URL:
                raise ValueError("The private Python download redirected to an unexpected URL.")
            shutil.copyfileobj(response, target_file)
        stage_python(archive, runtime)
        install_wheels(runtime)
        if target.is_dir():
            target.rmdir()
        runtime.rename(target)
    print(f"Staged the offline runtime at {target}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime_destination", type=Path)
    arguments = parser.parse_args()
    if sys.platform != "win32":
        parser.exit(1, "The Windows x64 runtime must be staged on Windows.\n")
    try:
        stage_runtime(arguments.runtime_destination)
    except (OSError, ValueError, BadZipFile, subprocess.SubprocessError) as error:
        parser.exit(1, f"Could not stage the Elementley Python runtime. {error}\n")

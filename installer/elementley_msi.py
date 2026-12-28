"""Build a self-contained, per-user MSI from a staged Elementley payload."""

import argparse
import hashlib
from io import BytesIO
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from urllib.request import urlopen
import uuid
from xml.etree import ElementTree as ET
from zipfile import ZipFile


WIX_VERSION = "5.0.2"
WIX_SHA256 = "f30ef0c74e2a986126539c5780be93ac24e8136eaf723b1937b26272703ae173"
WIX_UI_SHA256 = "5ef2c707614b9f70b6bbadd2d4abcb4124efee215e9b16bfbc80113079a604c7"
WIX_NAMESPACE = "http://wixtoolset.org/schemas/v4/wxs"
PRODUCT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://github.com/attofemto/Elementley/installer")
INSTALLER_KEY = r"Software\Elementley\Installer"
REGISTRY_KEY = INSTALLER_KEY + r"\Components"


def identifier(kind, relative_path):
    return kind + "_" + uuid.uuid5(PRODUCT_NAMESPACE, f"{kind}/{relative_path.casefold()}").hex


def component(parent, key):
    component_id = identifier("component", key)
    item = ET.SubElement(parent, "Component", Id=component_id,
                         Guid=str(uuid.uuid5(PRODUCT_NAMESPACE, component_id)))
    ET.SubElement(item, "RegistryValue", Root="HKCU", Key=REGISTRY_KEY,
                  Name=component_id, Value="1", Type="integer", KeyPath="yes")
    ET.SubElement(item, "RemoveFolder", Id=identifier("remove", key), On="uninstall")
    return item


def add_payload(destination, source, root):
    key = source.relative_to(root).as_posix()
    item = component(destination, key)
    components = [item.attrib["Id"]]
    for entry in sorted(source.iterdir(), key=lambda path: path.name.casefold()):
        info = entry.lstat()
        if (stat.S_ISLNK(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(f"Payload contains a linked or redirected path {entry}")
        relative = entry.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            subdirectory = ET.SubElement(destination, "Directory",
                                         Id=identifier("directory", relative), Name=entry.name)
            components.extend(add_payload(subdirectory, entry, root))
        elif stat.S_ISREG(info.st_mode):
            file_id = "ElementleyExecutable" if relative == "Elementley.exe" else identifier("file", relative)
            ET.SubElement(item, "File", Id=file_id, Source=str(entry))
        else:
            raise ValueError(f"Payload contains an unsupported file {entry}")
    return components


def add_folder_picker(installer, directory, ui):
    ET.SubElement(installer, "ui:WixUI", Id="WixUI_InstallDir", InstallDirectory="INSTALLFOLDER")
    # Override the standard UI's sample license step in both directions.
    ET.SubElement(ui, "Publish", Dialog="WelcomeDlg", Control="Next", Event="NewDialog",
                  Value="InstallDirDlg", Condition="NOT Installed", Order="100")
    ET.SubElement(ui, "Publish", Dialog="InstallDirDlg", Control="Back", Event="NewDialog",
                  Value="WelcomeDlg", Order="100")

    # Read the previous choice before a major upgrade removes the old product.
    # A command-line path or one already selected in the UI takes precedence.
    ET.SubElement(installer, "Property", Id="INSTALLFOLDER", Secure="yes")
    previous = ET.SubElement(installer, "Property", Id="PREVIOUSINSTALLFOLDER", Secure="yes")
    ET.SubElement(previous, "RegistrySearch", Id="FindInstallFolder", Root="HKCU",
                  Key=INSTALLER_KEY, Name="InstallFolder", Type="raw", Bitness="always64")
    ET.SubElement(installer, "SetProperty", Id="INSTALLFOLDER", Value="[PREVIOUSINSTALLFOLDER]",
                  After="AppSearch", Sequence="both",
                  Condition="PREVIOUSINSTALLFOLDER AND NOT INSTALLFOLDER")
    ET.SubElement(installer, "SetProperty", Id="ARPINSTALLLOCATION", Value="[INSTALLFOLDER]",
                  After="CostFinalize", Sequence="execute")
    location = component(directory, "install-location")
    ET.SubElement(location, "RegistryValue", Root="HKCU", Key=INSTALLER_KEY,
                  Name="InstallFolder", Type="string", Value="[INSTALLFOLDER]")
    return location.attrib["Id"]


def add_backend_shutdown(installer, ui, stop_backend):
    # Version 0.1.0 used a fixed location and did not store it in HKCU. Do not
    # apply that fallback to INSTALLFOLDER, which may be a new user selection.
    action = "StopElementleyBackend"
    ET.SubElement(installer, "SetProperty", Id="PREVIOUSINSTALLFOLDER",
                  Value=r"[LocalAppDataFolder]Programs\Elementley", Sequence="execute",
                  Before=action, Condition="NOT PREVIOUSINSTALLFOLDER")
    ET.SubElement(installer, "Binary", Id="StopBackendExe", SourceFile=str(stop_backend))
    # Directory properties can end in a backslash. A final dot keeps that
    # backslash from escaping the closing quote in the Windows command line.
    ET.SubElement(installer, "CustomAction", Id=action, BinaryRef="StopBackendExe",
                  ExeCommand=r'"[PREVIOUSINSTALLFOLDER]\." "[INSTALLFOLDER]\." [UILevel]',
                  Execute="immediate", Return="check", Impersonate="yes")
    # InstallValidate checks files in use. Run once in the execute sequence
    # for interactive and quiet installs, upgrades, repairs and removals.
    execute = ET.SubElement(installer, "InstallExecuteSequence")
    ET.SubElement(execute, "Custom", Action=action, Before="InstallValidate")
    ET.SubElement(ui, "ProgressText", Action=action, Message="Waiting for Elementley to close safely")


def write_package(source, payload, version, stop_backend):
    wix = ET.Element("Wix", xmlns=WIX_NAMESPACE, **{"xmlns:ui": WIX_NAMESPACE + "/ui"})
    installer = ET.SubElement(
        wix, "Package", Name="Elementley", Manufacturer="Elementley", Language="1033",
        Version=version, Scope="perUser", InstallerVersion="500", Compressed="yes",
        UpgradeCode=str(uuid.uuid5(PRODUCT_NAMESPACE, "upgrade")),
        ProductCode=str(uuid.uuid5(PRODUCT_NAMESPACE, f"product/{version}")),
    )
    ET.SubElement(installer, "MajorUpgrade", Schedule="afterInstallInitialize",
                  DowngradeErrorMessage="A newer version of Elementley is already installed.")
    ET.SubElement(installer, "MediaTemplate", EmbedCab="yes", CompressionLevel="high")
    local = ET.SubElement(installer, "StandardDirectory", Id="LocalAppDataFolder")
    programs = ET.SubElement(local, "Directory", Id="LocalPrograms", Name="Programs")
    directory = ET.SubElement(programs, "Directory", Id="INSTALLFOLDER", Name="Elementley")
    components = add_payload(directory, payload, payload)
    ui = ET.SubElement(installer, "UI")
    components.append(add_folder_picker(installer, directory, ui))
    add_backend_shutdown(installer, ui, stop_backend)

    menu = ET.SubElement(installer, "StandardDirectory", Id="ProgramMenuFolder")
    menu_folder = ET.SubElement(menu, "Directory", Id="ElementleyMenuFolder", Name="Elementley")
    shortcut = component(menu_folder, "start-menu")
    ET.SubElement(shortcut, "Shortcut", Id="OpenElementley", Name="Elementley",
                  Target="[#ElementleyExecutable]", WorkingDirectory="INSTALLFOLDER")
    components.append(shortcut.attrib["Id"])

    feature = ET.SubElement(installer, "Feature", Id="ElementleyFeature", Title="Elementley")
    for component_id in components:
        ET.SubElement(feature, "ComponentRef", Id=component_id)
    ET.indent(wix)
    ET.ElementTree(wix).write(source, encoding="utf-8", xml_declaration=True)


def unpack_wix_package(destination, name, expected):
    url = f"https://api.nuget.org/v3-flatcontainer/{name}/{WIX_VERSION}/{name}.{WIX_VERSION}.nupkg"
    with urlopen(url, timeout=45) as response:
        package = response.read()
    if hashlib.sha256(package).hexdigest() != expected:
        raise ValueError(f"The downloaded {name} package did not match its pinned SHA-256.")
    with ZipFile(BytesIO(package)) as archive:
        archive.extractall(destination)


def build(payload, version, output, stop_backend):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Use a three-part MSI version such as 0.1.0.")
    major, minor, build_number = (int(value) for value in version.split("."))
    if major > 255 or minor > 255 or build_number > 65535:
        raise ValueError("The MSI version exceeds the allowed major, minor, or build number.")
    version = f"{major}.{minor}.{build_number}"
    payload = payload.resolve(strict=True)
    stop_backend = stop_backend.resolve(strict=True)
    if not stop_backend.is_file() or stop_backend.is_relative_to(payload):
        raise ValueError("Provide the shutdown helper executable outside the installed payload.")
    for name in ("Elementley.exe", "launcher/start_backend.py", "paper_library/static/vendor/pdf.mjs"):
        if not (payload / name).is_file():
            raise ValueError(f"Payload is missing {name}.")
    if not (payload / "runtime").is_dir():
        raise ValueError("Payload is missing the app-local Python runtime.")
    output = output.resolve()
    if output.suffix.casefold() != ".msi" or output.is_relative_to(payload):
        raise ValueError("Choose an MSI output path outside the staged payload.")
    dotnet = shutil.which("dotnet.exe")
    if dotnet is None:
        raise ValueError("Install the .NET runtime on the Windows build PC to run WiX.")
    output.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix="elementley-msi-", dir=output.parent) as directory:
        staging = Path(directory).resolve(strict=True)
        if staging.parent != output.parent:
            raise ValueError("MSI build directory is outside the output folder.")
        source = staging / "Elementley.wxs"
        write_package(source, payload, version, stop_backend)
        unpack_wix_package(staging / "wix", "wix", WIX_SHA256)
        unpack_wix_package(staging / "ui", "wixtoolset.ui.wixext", WIX_UI_SHA256)
        wix = staging / "wix" / "tools" / "net6.0" / "any" / "wix.dll"
        ui = staging / "ui" / "wixext5" / "WixToolset.UI.wixext.dll"
        msi = staging / output.name
        subprocess.run([dotnet, "--roll-forward", "Major", wix, "build", "-arch", "x64",
                        "-ext", ui, "-o", msi, source], check=True)
        msi.replace(output)
    print(f"Built {output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path)
    parser.add_argument("version")
    parser.add_argument("output", type=Path)
    parser.add_argument("--stop-backend", type=Path, required=True)
    args = parser.parse_args()
    build(args.payload, args.version, args.output, args.stop_backend)


if __name__ == "__main__":
    main()

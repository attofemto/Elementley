"""Check MSI folder selection and backend shutdown without installing anything or downloading WiX."""

import ctypes
import sys
from pathlib import PureWindowsPath
from xml.etree import ElementTree as ET

import pytest

from installer.elementley_msi import WIX_NAMESPACE, write_package


NS = {"": WIX_NAMESPACE, "ui": WIX_NAMESPACE + "/ui"}


@pytest.fixture
def package(tmp_path):
    payload = tmp_path / "Staged files"
    for relative in ("Elementley.exe", "runtime/python.exe", "launcher/start_backend.py"):
        path = payload / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    source = tmp_path / "Elementley.wxs"
    helper = tmp_path / "StopBackend.exe"
    helper.touch()
    write_package(source, payload, "1.2.3", helper)
    return ET.parse(source).find("Package", NS)


def test_install_folder_dialog_is_reachable_and_allows_going_back(package):
    chooser = package.find(".//ui:WixUI[@Id='WixUI_InstallDir']", NS)
    assert chooser is not None
    assert chooser.get("InstallDirectory") == "INSTALLFOLDER"
    navigation = {
        (event.get("Dialog"), event.get("Control"), event.get("Value"))
        for event in package.findall(".//Publish[@Event='NewDialog']", NS)
    }
    assert ("WelcomeDlg", "Next", "InstallDirDlg") in navigation
    assert ("InstallDirDlg", "Back", "WelcomeDlg") in navigation


def test_chosen_folder_contains_payload_and_is_shortcut_working_directory(package):
    assert package.get("Scope") == "perUser"
    assert package.find("Property[@Id='INSTALLFOLDER'][@Secure='yes']", NS) is not None
    folder = package.find(
        "StandardDirectory[@Id='LocalAppDataFolder']/Directory[@Name='Programs']"
        "/Directory[@Id='INSTALLFOLDER'][@Name='Elementley']", NS,
    )
    assert folder is not None
    assert folder.find("Component/File[@Id='ElementleyExecutable']", NS) is not None
    assert folder.find("Directory[@Name='runtime']/Component/File", NS) is not None
    assert folder.find("Directory[@Name='launcher']/Component/File", NS) is not None
    assert len(package.findall(".//File", NS)) == len(folder.findall(".//File", NS))
    components = {component.get("Id") for component in package.findall(".//Component", NS)}
    assert components == {ref.get("Id") for ref in package.findall("Feature/ComponentRef", NS)}
    shortcut = package.find(".//Shortcut[@Id='OpenElementley']", NS)
    assert shortcut is not None
    assert shortcut.get("Target") == "[#ElementleyExecutable]"
    assert shortcut.get("WorkingDirectory") == "INSTALLFOLDER"


def test_saved_folder_is_an_upgrade_default_and_never_overrides_an_explicit_path(package):
    saved = package.find(".//RegistryValue[@Value='[INSTALLFOLDER]']", NS)
    assert saved is not None
    assert saved.get("Root") == "HKCU"
    assert saved.get("Type") == "string"
    restore = package.find("SetProperty[@Id='INSTALLFOLDER']", NS)
    assert restore is not None
    assert restore.get("Sequence", "both") == "both"
    assert restore.get("After") == "AppSearch" or restore.get("Before") == "CostFinalize"
    prop = restore.get("Value").removeprefix("[").removesuffix("]")
    assert prop and prop != "INSTALLFOLDER"
    assert set(restore.get("Condition", "").split(" AND ")) == {"NOT INSTALLFOLDER", prop}
    search = package.find(f"Property[@Id='{prop}']/RegistrySearch", NS)
    assert search is not None
    assert search.get("Type") == "raw"
    for key in ("Root", "Key", "Name"):
        assert search.get(key) == saved.get(key)


def test_shutdown_uses_embedded_helper_and_blocks_validation_on_failure(package, tmp_path):
    helper = package.find("Binary[@Id='StopBackendExe']", NS)
    assert helper is not None
    assert helper.get("SourceFile") == str(tmp_path / "StopBackend.exe")
    assert all(item.get("Source") != helper.get("SourceFile") for item in package.findall(".//File", NS))
    action = package.find("CustomAction[@Id='StopElementleyBackend']", NS)
    assert action is not None
    assert action.get("BinaryRef") == helper.get("Id")
    assert action.get("Execute") == "immediate"
    assert action.get("Impersonate") == "yes"
    assert action.get("Return") == "check"
    steps = package.findall(".//Custom[@Action='StopElementleyBackend']", NS)
    assert steps == package.findall("InstallExecuteSequence/Custom[@Action='StopElementleyBackend']", NS)
    assert len(steps) == 1
    assert steps[0].get("Before") == "InstallValidate"
    assert not steps[0].get("Condition")  # Must also cover repair and removal.
    assert package.find("UI/ProgressText[@Action='StopElementleyBackend']", NS) is not None


def test_shutdown_receives_both_folders_and_ui_level_even_for_legacy_upgrades(package):
    assert package.find("Property[@Id='PREVIOUSINSTALLFOLDER'][@Secure='yes']", NS) is not None
    fallback = package.find("SetProperty[@Id='PREVIOUSINSTALLFOLDER']", NS)
    assert fallback is not None
    assert fallback.get("Condition") == "NOT PREVIOUSINSTALLFOLDER"
    assert fallback.get("Value") == r"[LocalAppDataFolder]Programs\Elementley"
    assert fallback.get("Sequence") == "execute"
    assert fallback.get("Before") == "StopElementleyBackend"
    action = package.find("CustomAction[@Id='StopElementleyBackend']", NS)
    assert action.get("ExeCommand") == r'"[PREVIOUSINSTALLFOLDER]\." "[INSTALLFOLDER]\." [UILevel]'


@pytest.mark.skipif(sys.platform != "win32", reason="Uses Windows command-line parsing")
@pytest.mark.parametrize("old", ["C:\\Users\\Test User\\Programs\\Elementley\\", r"D:\Previous App"])
def test_shutdown_command_preserves_spaced_paths_and_trailing_backslashes(package, old):
    target = "C:\\Install Folder\\Elementley\\"
    command = package.find("CustomAction[@Id='StopElementleyBackend']", NS).get("ExeCommand")
    args = (command.replace("[PREVIOUSINSTALLFOLDER]", old)
            .replace("[INSTALLFOLDER]", target).replace("[UILevel]", "2"))
    parse = ctypes.WinDLL("shell32").CommandLineToArgvW
    parse.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    parse.restype = ctypes.POINTER(ctypes.c_wchar_p)
    count = ctypes.c_int()
    parsed = parse("StopBackend.exe " + args, ctypes.byref(count))
    assert parsed
    try:
        assert count.value == 4
        assert PureWindowsPath(parsed[1]) == PureWindowsPath(old)
        assert PureWindowsPath(parsed[2]) == PureWindowsPath(target)
        assert parsed[3] == "2"
    finally:
        ctypes.WinDLL("kernel32").LocalFree(parsed)

"""Check MSI folder selection without installing anything or downloading WiX."""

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
    write_package(source, payload, "1.2.3")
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

"""Regression tests for safe, transactional self-updates."""

import zipfile
from pathlib import Path

import pytest

from layrd_sync.main import _check_and_apply_update
from layrd_sync.updater import (
    ASSET_NAME,
    _build_windows_update_script,
    _safe_extract_zip,
    _validate_update_bundle,
)


def _make_valid_bundle(root: Path) -> None:
    for relative_path in (
        "LayrdSync.exe",
        "_internal/_tcl_data/init.tcl",
        "_internal/_tk_data/tk.tcl",
        "_internal/tcl86t.dll",
        "_internal/tk86t.dll",
    ):
        path = root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test")


def test_new_update_channel_is_incompatible_with_legacy_updater():
    assert ASSET_NAME == "LayrdSync-v2.zip"


def test_validate_update_bundle_accepts_complete_onedir(tmp_path):
    _make_valid_bundle(tmp_path)
    _validate_update_bundle(tmp_path)


def test_validate_update_bundle_rejects_missing_tcl_runtime(tmp_path):
    _make_valid_bundle(tmp_path)
    (tmp_path / "_internal/_tcl_data/init.tcl").unlink()

    with pytest.raises(ValueError, match="_tcl_data/init.tcl"):
        _validate_update_bundle(tmp_path)


def test_safe_extract_zip_rejects_path_traversal(tmp_path):
    archive = tmp_path / "update.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../outside.txt", "bad")

    with pytest.raises(ValueError, match="Unsafe path"):
        _safe_extract_zip(archive, tmp_path / "staging")
    assert not (tmp_path / "outside.txt").exists()


def test_transactional_script_publishes_runtime_before_executable(tmp_path):
    script = _build_windows_update_script(
        pid=123,
        source_dir=tmp_path / "staging",
        app_dir=tmp_path / "app",
        current_exe=tmp_path / "app/LayrdSync.exe",
        tmp_dir=tmp_path,
    )

    remove_launchable = script.index("Move-Item -Force $installed")
    publish_runtime = script.index(
        "Move-Item -Force (Join-Path $sourceDir '_internal') $installedInternal"
    )
    publish_executable = script.index("Copy-Item -Force $staged")
    launch = script.index("Start-Process -FilePath $currentExe")

    assert remove_launchable < publish_runtime < publish_executable < launch
    assert "Update failed; rolling back" in script
    assert "_tcl_data\\init.tcl" in script


def test_scheduled_update_requests_main_shutdown_instead_of_system_exit():
    class FakeUpdater:
        def check_for_update(self):
            return {"version": "9.9.9"}

        def download_and_apply(self, info):
            return True

    shutdown_requests = []
    _check_and_apply_update(FakeUpdater(), lambda: shutdown_requests.append(True))

    assert shutdown_requests == [True]


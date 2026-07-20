"""Self-updater — checks GitHub Releases for new versions and applies updates.

Flow:
1. GET https://api.github.com/repos/{owner}/{repo}/releases/latest
2. Parse version tag, compare to current
3. Download the LayrdSync.zip asset from the release
4. Verify SHA-256 if provided in release body
5. On Windows: write a batch script that waits for this process to exit,
   replaces the app folder, and relaunches. Then exit.
"""

import logging
import hashlib
import re
import sys
import os
import tempfile
import subprocess
import zipfile
from pathlib import Path

import httpx

from . import __version__

logger = logging.getLogger(__name__)

GITHUB_REPO = "layrd-health/sync-agent"
GITHUB_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
# Deliberately different from the legacy LayrdSync.zip channel. Versions <=0.7.1
# use a non-transactional updater and must never be offered another compatible
# archive. They migrate once through the full installer; versions >=0.7.2 use
# this channel for safe automatic updates.
ASSET_NAME = "LayrdSync-v2.zip"

REQUIRED_BUNDLE_PATHS = (
    "LayrdSync.exe",
    "_internal",
    "_internal/_tcl_data/init.tcl",
    "_internal/_tk_data/tk.tcl",
    "_internal/tcl86t.dll",
    "_internal/tk86t.dll",
)


def _version_tuple(v: str) -> tuple[int, ...]:
    clean = v.lstrip("vV").strip()
    return tuple(int(x) for x in clean.split("."))


def _extract_sha256(body: str | None, asset_name: str) -> str | None:
    """Try to extract a SHA-256 hash from the release body for a given asset."""
    if not body:
        return None
    for line in body.splitlines():
        if asset_name in line:
            match = re.search(r"[a-f0-9]{64}", line, re.IGNORECASE)
            if match:
                return match.group(0).lower()
    match = re.search(r"sha256[:\s]+([a-f0-9]{64})", body, re.IGNORECASE)
    if match:
        return match.group(1).lower()
    return None


def _safe_extract_zip(archive: Path, destination: Path) -> None:
    """Extract an update archive without allowing paths outside destination."""
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with zipfile.ZipFile(archive, "r") as zf:
        for member in zf.infolist():
            target = (destination / member.filename).resolve()
            if target != root and root not in target.parents:
                raise ValueError(f"Unsafe path in update archive: {member.filename}")
        zf.extractall(destination)


def _validate_update_bundle(source_dir: Path) -> None:
    """Reject incomplete onedir bundles before the running app is stopped."""
    missing = [path for path in REQUIRED_BUNDLE_PATHS if not (source_dir / path).exists()]
    if missing:
        raise ValueError("Incomplete update bundle; missing: " + ", ".join(missing))


class Updater:
    def __init__(self, update_url: str | None = None):
        self._update_url = update_url
        self._client = httpx.Client(
            timeout=120,
            headers={"Accept": "application/vnd.github+json"},
            follow_redirects=True,
        )

    def check_for_update(self) -> dict | None:
        """Check GitHub Releases for a newer version. Returns info dict or None."""
        try:
            resp = self._client.get(GITHUB_API)
            resp.raise_for_status()
            release = resp.json()

            tag = release.get("tag_name", "v0.0.0")
            remote_version = _version_tuple(tag)
            current_version = _version_tuple(__version__)

            if remote_version <= current_version:
                logger.debug("Up to date (current=%s, latest=%s)", __version__, tag)
                return None

            assets = release.get("assets", [])
            download_url = None
            for asset in assets:
                if asset.get("name") == ASSET_NAME:
                    download_url = asset.get("browser_download_url")
                    break

            if not download_url:
                logger.warning("Release %s has no %s asset", tag, ASSET_NAME)
                return None

            expected_hash = _extract_sha256(release.get("body"), ASSET_NAME)

            logger.info("Update available: %s -> %s", __version__, tag)
            return {
                "version": tag.lstrip("vV"),
                "download_url": download_url,
                "sha256": expected_hash,
                "release_url": release.get("html_url"),
            }

        except Exception as e:
            logger.warning("Update check failed: %s", e)
            return None

    def download_and_apply(self, update_info: dict) -> bool:
        """Download the update, verify it, and apply it."""
        download_url = update_info.get("download_url")
        expected_hash = update_info.get("sha256")
        new_version = update_info.get("version", "unknown")

        if not download_url:
            logger.error("No download URL in update info")
            return False

        try:
            tmp_dir = Path(tempfile.mkdtemp(prefix="layrd_update_"))
            tmp_path = tmp_dir / ASSET_NAME

            logger.info("Downloading update v%s from %s", new_version, download_url)
            with self._client.stream("GET", download_url) as resp:
                resp.raise_for_status()
                h = hashlib.sha256()
                with open(tmp_path, "wb") as f:
                    for chunk in resp.iter_bytes(8192):
                        f.write(chunk)
                        h.update(chunk)

            actual_hash = h.hexdigest()
            if expected_hash and actual_hash != expected_hash:
                logger.error("Hash mismatch! Expected %s, got %s", expected_hash, actual_hash)
                tmp_path.unlink()
                return False

            logger.info("Download complete (%s), applying update", actual_hash[:12])

            if sys.platform == "win32" and getattr(sys, "frozen", False):
                return self._apply_windows_update(tmp_path, tmp_dir)
            else:
                logger.info("Non-frozen or non-Windows: update at %s (manual replacement)", tmp_path)
                return True

        except Exception as e:
            logger.exception("Failed to download/apply update: %s", e)
            return False

    def _apply_windows_update(self, downloaded_path: Path, tmp_dir: Path) -> bool:
        """Windows: extract zip, write a batch script to swap the app folder and relaunch."""
        current_exe = Path(sys.executable)
        app_dir = current_exe.parent
        pid = os.getpid()

        # Fully extract and validate before asking the current process to exit.
        staging_dir = tmp_dir / "staging"
        if downloaded_path.suffix.lower() != ".zip":
            raise ValueError("Automatic updates require a complete onedir ZIP bundle")
        logger.info("Extracting update zip to %s", staging_dir)
        _safe_extract_zip(downloaded_path, staging_dir)
        _validate_update_bundle(staging_dir)

        script_path = tmp_dir / "layrd_update.ps1"
        script_path.write_text(
            _build_windows_update_script(
                pid=pid,
                source_dir=staging_dir,
                app_dir=app_dir,
                current_exe=current_exe,
                tmp_dir=tmp_dir,
            ),
            encoding="utf-8-sig",
        )

        logger.info("Launching transactional update script: %s", script_path)
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
            ],
            creationflags=subprocess.CREATE_NO_WINDOW,
            close_fds=True,
        )
        return True

    def close(self):
        self._client.close()


def _ps_quote(path: Path) -> str:
    return str(path).replace("'", "''")


def _build_windows_update_script(
    *,
    pid: int,
    source_dir: Path,
    app_dir: Path,
    current_exe: Path,
    tmp_dir: Path,
) -> str:
    """Build a rollback-capable updater that publishes the executable last."""
    source = _ps_quote(source_dir)
    app = _ps_quote(app_dir)
    exe = _ps_quote(current_exe)
    temp = _ps_quote(tmp_dir)
    return f"""$ErrorActionPreference = 'Stop'
$sourceDir = '{source}'
$appDir = '{app}'
$currentExe = '{exe}'
$tempDir = '{temp}'
$backupDir = Join-Path $tempDir 'backup'
$stateDir = Join-Path $env:LOCALAPPDATA 'LayrdSync'
$logFile = Join-Path $stateDir 'update.log'
$exeNames = @('LayrdSync.exe', 'LayrdSyncDebug.exe')
$backedUpExeNames = @()
$publishedExeNames = @()
$runtimeBackedUp = $false
$newRuntimePublished = $false

New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
function Write-UpdateLog([string]$message) {{
    Add-Content -Path $logFile -Value "$(Get-Date -Format o) $message"
}}

Write-UpdateLog 'Waiting for PID {pid} to exit'
Wait-Process -Id {pid} -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2
New-Item -ItemType Directory -Force -Path $backupDir | Out-Null

try {{
    # Remove every launchable executable before touching the runtime. A user
    # can never start Layrd Sync against a half-published _internal directory.
    foreach ($name in $exeNames) {{
        $installed = Join-Path $appDir $name
        if (Test-Path $installed) {{
            Move-Item -Force $installed (Join-Path $backupDir $name)
            $backedUpExeNames += $name
        }}
    }}

    $installedInternal = Join-Path $appDir '_internal'
    if (Test-Path $installedInternal) {{
        Move-Item -Force $installedInternal (Join-Path $backupDir '_internal')
        $runtimeBackedUp = $true
    }}

    # The staged runtime is complete and validated. Publish it before the EXE.
    Move-Item -Force (Join-Path $sourceDir '_internal') $installedInternal
    $newRuntimePublished = $true
    Get-ChildItem -File $sourceDir | Where-Object {{ $exeNames -notcontains $_.Name }} |
        Copy-Item -Force -Destination $appDir
    foreach ($name in $exeNames) {{
        $staged = Join-Path $sourceDir $name
        if (Test-Path $staged) {{
            Copy-Item -Force $staged (Join-Path $appDir $name)
            $publishedExeNames += $name
        }}
    }}

    $required = @(
        (Join-Path $appDir 'LayrdSync.exe'),
        (Join-Path $appDir '_internal\\_tcl_data\\init.tcl'),
        (Join-Path $appDir '_internal\\_tk_data\\tk.tcl'),
        (Join-Path $appDir '_internal\\tcl86t.dll'),
        (Join-Path $appDir '_internal\\tk86t.dll')
    )
    foreach ($path in $required) {{
        if (-not (Test-Path $path)) {{ throw "Published update is missing $path" }}
    }}

    Write-UpdateLog 'Update published; launching new version'
    $process = Start-Process -FilePath $currentExe -WorkingDirectory $appDir -PassThru
    Start-Sleep -Seconds 5
    if ($process.HasExited) {{ throw "Updated process exited with code $($process.ExitCode)" }}

    Remove-Item -Recurse -Force $backupDir -ErrorAction SilentlyContinue
    Write-UpdateLog 'Update completed successfully'
}} catch {{
    Write-UpdateLog "Update failed; rolling back: $($_.Exception.Message)"
    foreach ($name in $publishedExeNames) {{
        Remove-Item -Force (Join-Path $appDir $name) -ErrorAction SilentlyContinue
    }}
    if ($newRuntimePublished) {{
        Remove-Item -Recurse -Force (Join-Path $appDir '_internal') -ErrorAction SilentlyContinue
    }}
    if ($runtimeBackedUp -and (Test-Path (Join-Path $backupDir '_internal'))) {{
        Move-Item -Force (Join-Path $backupDir '_internal') (Join-Path $appDir '_internal')
    }}
    foreach ($name in $backedUpExeNames) {{
        $backupExe = Join-Path $backupDir $name
        if (Test-Path $backupExe) {{
            Move-Item -Force $backupExe (Join-Path $appDir $name)
        }}
    }}
    if (Test-Path $currentExe) {{
        Start-Process -FilePath $currentExe -WorkingDirectory $appDir
    }}
    exit 1
}}
"""

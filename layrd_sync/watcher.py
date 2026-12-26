"""Polling-based folder watcher. Reliable on SMB/network shares."""

import logging
import os
import time
from pathlib import Path
from dataclasses import dataclass

from .database import Database, WatchedFolder, hash_file
from .hash_cache import MAX_RECHECK_SECONDS, HashCache

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {".pdf", ".tif", ".tiff", ".png", ".jpg", ".jpeg"}

# Freshly-arriving faxes may still be written to disk. Wait this long after
# the last modification before considering a file "stable" and ready to upload.
STABILITY_WINDOW_SECONDS = 5


@dataclass
class NewFile:
    folder: WatchedFolder
    path: Path
    file_hash: str
    file_size: int
    modified_at: float


class FolderWatcher:
    """Scans watched folders for new/modified files on each poll cycle."""

    def __init__(self, db: Database):
        self.db = db
        self._hashes = HashCache(hash_file)
        self._recheck = 0.0  # for the current poll, so a remote change applies from the next one

    def recheck_seconds(self) -> float:
        """How often unchanged files are read again anyway, or 0 to read every file on every poll.

        0 unless the config key "file_recheck_seconds" holds a positive number. The set_config
        command sets it on one PC at a time.
        """
        try:
            seconds = float(self.db.get_config("file_recheck_seconds", "0"))
        except ValueError:
            return 0
        return min(seconds, MAX_RECHECK_SECONDS) if seconds > 0 else 0

    @property
    def may_skip_reads(self) -> bool:
        """Whether this poll may have used a hash remembered from an earlier one."""
        return self._recheck > 0

    def read_hash(self, path: Path) -> str:
        """Hash a file from its contents, never from memory."""
        return self._hashes.read_now(path)

    def scan_folder(self, folder: WatchedFolder) -> list[NewFile]:
        """Scan a single folder and return files that need uploading."""
        folder_path = Path(folder.path)
        if not folder_path.exists():
            logger.warning("Watched folder does not exist: %s", folder.path)
            return []

        new_files: list[NewFile] = []
        now = time.time()

        for file_path in self._iter_files(folder_path, use_listing=self.may_skip_reads):
            try:
                stat = file_path.stat()

                if now - stat.st_mtime < STABILITY_WINDOW_SECONDS:
                    logger.debug("Skipping (still being written): %s", file_path)
                    continue

                rel_path = str(file_path.relative_to(folder_path))

                file_hash = self._hashes.get(file_path, self._recheck, stat)

                if not self.db.has_file_changed(folder.id, rel_path, file_hash):
                    continue

                new_files.append(
                    NewFile(
                        folder=folder,
                        path=file_path,
                        file_hash=file_hash,
                        file_size=stat.st_size,
                        modified_at=stat.st_mtime,
                    )
                )
            except OSError as e:
                logger.warning("Error reading %s: %s", file_path, e)
                continue

        logger.info(
            "Scanned %s (%s): %d new file(s)",
            folder.label,
            folder.path,
            len(new_files),
        )
        return new_files

    def scan_all(self) -> list[NewFile]:
        """Scan all enabled watched folders. This starts a poll."""
        self._recheck = self.recheck_seconds()
        folders = self.db.get_folders(enabled_only=True)
        all_new: list[NewFile] = []
        for folder in folders:
            all_new.extend(self.scan_folder(folder))
        return all_new

    def get_all_inbox_hashes(self) -> list[str]:
        """Return the SHA-256 hash of every supported file currently on disk.

        Unlike :meth:`scan_all`, this does **not** skip already-uploaded files
        or apply a stability window — it is a raw snapshot of what is in the
        inbox right now, used for backend reconciliation.
        """
        hashes: list[str] = []
        present: list[Path] = []
        for folder in self.db.get_folders(enabled_only=True):
            folder_path = Path(folder.path)
            if not folder_path.exists():
                continue
            for file_path in self._iter_files(folder_path, use_listing=self.may_skip_reads):
                present.append(file_path)
                try:
                    hashes.append(self._hashes.get(file_path, self._recheck))
                except OSError as e:
                    logger.warning("Error hashing %s: %s", file_path, e)
        self._hashes.keep_only(present)
        return hashes

    def find_files_by_hashes(self, file_hashes: list[str]) -> list[tuple[int, str]]:
        """Return local database keys for physical files with target hashes.

        Used for repairs, so it reads every file, and so does the next scan.
        """
        self._hashes.clear()
        targets = set(file_hashes)
        matches: list[tuple[int, str]] = []
        if not targets:
            return matches

        for folder in self.db.get_folders(enabled_only=True):
            folder_path = Path(folder.path)
            if not folder_path.exists():
                continue
            for file_path in self._iter_files(folder_path):
                try:
                    if hash_file(file_path) in targets:
                        matches.append(
                            (folder.id, str(file_path.relative_to(folder_path)))
                        )
                except OSError as e:
                    logger.warning("Error hashing %s: %s", file_path, e)
        return matches

    def _iter_files(self, root: Path, use_listing: bool = False):
        """Yield supported files in the top-level directory only (no recursion).

        ``use_listing`` tells files from folders by the listing alone, without asking the share
        about each one.
        """
        try:
            if use_listing:
                with os.scandir(root) as listing:
                    entries = list(listing)
                for entry in entries:
                    path = root / entry.name
                    if path.suffix.lower() in SUPPORTED_EXTENSIONS and entry.is_file():
                        yield path
                return
            for entry in root.iterdir():
                if entry.is_file() and entry.suffix.lower() in SUPPORTED_EXTENSIONS:
                    yield entry
        except PermissionError as e:
            logger.warning("Permission denied: %s", e)
        except OSError as e:
            logger.warning("OS error scanning %s: %s", root, e)

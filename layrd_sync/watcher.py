"""Polling-based folder watcher. Reliable on SMB/network shares."""

import logging
import os
import time
from pathlib import Path
from dataclasses import dataclass

from .database import Database, WatchedFolder, hash_file
from .hash_cache import DEFAULT_RECHECK_SECONDS, HashCache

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

    def _recheck_seconds(self) -> float:
        """How often unchanged files are read again anyway; 0 reads every file on every poll.

        Can be changed remotely with the set_config command, key "file_recheck_seconds".
        """
        value = self.db.get_config("file_recheck_seconds")
        if value is None:
            return DEFAULT_RECHECK_SECONDS
        try:
            seconds = float(value)
        except ValueError:
            return 0
        return min(seconds, DEFAULT_RECHECK_SECONDS) if seconds > 0 else 0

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
        recheck = self._recheck_seconds()

        for file_path in self._iter_files(folder_path):
            try:
                stat = file_path.stat()

                if now - stat.st_mtime < STABILITY_WINDOW_SECONDS:
                    logger.debug("Skipping (still being written): %s", file_path)
                    continue

                rel_path = str(file_path.relative_to(folder_path))

                file_hash = self._hashes.get(file_path, recheck, stat)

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
        """Scan all enabled watched folders."""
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
        recheck = self._recheck_seconds()
        for folder in self.db.get_folders(enabled_only=True):
            folder_path = Path(folder.path)
            if not folder_path.exists():
                continue
            for file_path in self._iter_files(folder_path):
                present.append(file_path)
                try:
                    hashes.append(self._hashes.get(file_path, recheck))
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

    def _iter_files(self, root: Path):
        """Yield supported files in the top-level directory only (no recursion)."""
        try:
            # scandir answers is_file() from the listing, without asking the share about each file.
            with os.scandir(root) as listing:
                entries = list(listing)
            for entry in entries:
                path = root / entry.name
                if path.suffix.lower() in SUPPORTED_EXTENSIONS and entry.is_file():
                    yield path
        except PermissionError as e:
            logger.warning("Permission denied: %s", e)
        except OSError as e:
            logger.warning("OS error scanning %s: %s", root, e)

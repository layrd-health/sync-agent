"""Remembers file hashes between polls so unchanged files aren't read again.

Off unless "file_recheck_seconds" is set; see FolderWatcher.recheck_seconds.

Every poll needs the hash of every file in the inbox. Reading them all each time keeps an office
share busy all day, so a hash is reused while the file looks the same: size, modified time, creation
or change time, and file ID. Anything doubtful means a full read, as if there were no cache.
"""

import logging
import os
import stat
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# A hash is reused only if the file was read again at least this long after it was first seen. Some
# shares keep times to only 2 seconds and Windows caches file details for about 10, so an early
# change may not show.
SETTLE_SECONDS = 300

# Read every file again at least this often, to catch one replaced with the same size and times.
MAX_RECHECK_SECONDS = 3600

Signature = tuple[int, int, int, int]


@dataclass(slots=True)
class _Known:
    signature: Signature
    file_hash: str
    first_seen: float  # monotonic: when this content was first read
    read_at: float  # monotonic: when it was last read


def _signature(path: Path, st: os.stat_result | None = None) -> Signature | None:
    """What identifies this version of the file, or None if the details can't be trusted."""
    if st is None:
        try:
            st = os.stat(path)
        except (OSError, ValueError):
            return None
    if not stat.S_ISREG(st.st_mode) or not 0 < st.st_mtime_ns <= time.time_ns():
        return None  # no modified time, or one in the future: a clock is wrong
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino


class HashCache:
    """In memory only: after a restart every file is read again."""

    def __init__(self, read_hash: Callable[[Path], str]):
        self._read_hash = read_hash
        self._known: dict[str, _Known] = {}
        self._trusted = True

    def get(self, path: Path, recheck_seconds: float, st: os.stat_result | None = None) -> str:
        """Return the file's hash, reading the file unless it is known and unchanged.

        Pass ``st`` if the file's details were just fetched, to save asking the share again.
        """
        if recheck_seconds <= 0:
            self._known.clear()  # switched off: start afresh if it is switched on again
        if recheck_seconds <= 0 or not self._trusted:
            return self._read_hash(path)

        key = str(path)
        before = _signature(path, st)
        known = self._known.get(key)
        started = time.monotonic()
        settled = (
            known is not None
            and known.signature == before
            and known.read_at - known.first_seen >= SETTLE_SECONDS
        )
        if settled and 0 <= started - known.read_at < recheck_seconds:
            return known.file_hash

        file_hash = self._read_hash(path)
        if before is None or _signature(path) != before:
            self._known.pop(key, None)  # changed while being read
        elif known is not None and known.signature == before and known.file_hash == file_hash:
            known.read_at = started
        elif settled:
            # Neither size nor times showed the change, so they can't be relied on here.
            logger.warning(
                "%s changed without a new size or date; reading every file on every poll from now on",
                path,
            )
            self._trusted = False
            self._known.clear()
        else:
            self._known[key] = _Known(before, file_hash, started, started)
        return file_hash

    def read_now(self, path: Path) -> str:
        """Read the file whatever is remembered, and make the next poll read it again."""
        self._known.pop(str(path), None)
        return self._read_hash(path)

    def keep_only(self, paths: Iterable[Path]) -> None:
        """Forget files that have left the inbox."""
        current = {str(path) for path in paths}
        for key in list(self._known):
            if key not in current:
                self._known.pop(key, None)

    def clear(self) -> None:
        self._known.clear()

"""An unchanged file is read once, and anything doubtful is read in full."""

import os
import random
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from layrd_sync import hash_cache, watcher
from layrd_sync.database import Database, hash_file
from layrd_sync.hash_cache import MAX_RECHECK_SECONDS, SETTLE_SECONDS, HashCache
from layrd_sync.sync_engine import RECYCLE_FOLDER_NAME, SyncEngine
from layrd_sync.uploader import UploadResult

OLD = time.time() - 86_400


@pytest.fixture
def clock(monkeypatch):
    """The cache's clocks: ``mono`` for elapsed time, ``skew`` added to the PC's date."""
    clock = SimpleNamespace(mono=1000.0, skew=0.0)
    fake = SimpleNamespace(
        monotonic=lambda: clock.mono, time_ns=lambda: time.time_ns() + int(clock.skew * 1e9)
    )
    monkeypatch.setattr(hash_cache, "time", fake)
    return clock


@pytest.fixture
def reads():
    return []


@pytest.fixture
def cache(reads):
    def read(path):
        reads.append(Path(path).name)
        return hash_file(path)

    return HashCache(read)


def write(path: Path, content: bytes, modified: float = OLD) -> Path:
    path.write_bytes(content)
    os.utime(path, (modified, modified))
    return path


def settle(cache, clock, path):
    """Read a file, wait until it counts as settled, and read it once more."""
    cache.get(path, MAX_RECHECK_SECONDS)
    clock.mono += SETTLE_SECONDS
    cache.get(path, MAX_RECHECK_SECONDS)


def test_unchanged_file_is_not_read_again_once_settled(cache, reads, clock, tmp_path):
    path = write(tmp_path / "fax.pdf", b"one")
    expected = hash_file(path)
    for _ in range(3):  # not settled yet: read every time
        assert cache.get(path, MAX_RECHECK_SECONDS) == expected
        clock.mono += 30
    assert len(reads) == 3
    clock.mono += SETTLE_SECONDS
    for _ in range(5):  # one last read, then none
        assert cache.get(path, MAX_RECHECK_SECONDS) == expected
    assert len(reads) == 4


def test_every_file_is_read_again_after_the_recheck_time(cache, reads, clock, tmp_path, monkeypatch):
    """A replacement with the same size, times and file ID is still found."""
    path = write(tmp_path / "fax.pdf", b"one")
    same = hash_cache._signature(path)
    monkeypatch.setattr(hash_cache, "_signature", lambda *_: same)
    settle(cache, clock, path)
    old_hash = cache.get(path, 3600)
    write(path, b"two")
    assert cache.get(path, 3600) == old_hash
    clock.mono += 3600
    assert cache.get(path, 3600) == hash_file(path) != old_hash
    # Its size and times can't be relied on, so nothing is skipped from now on.
    for _ in range(3):
        clock.mono += SETTLE_SECONDS
        cache.get(path, 3600)
    reads.clear()
    for _ in range(3):
        clock.mono += 30
        cache.get(path, 3600)
    assert len(reads) == 3


@pytest.mark.parametrize("change", ["size", "modified", "replaced"])
def test_changed_file_is_read(cache, clock, tmp_path, change):
    path = write(tmp_path / "fax.pdf", b"one")
    settle(cache, clock, path)
    if change == "size":
        write(path, b"longer")
    elif change == "modified":
        write(path, b"two", OLD + 0.000_1)
    else:  # another file moved over it, with the same size and modified time
        os.replace(write(tmp_path / "other.pdf", b"two"), path)
    assert cache.get(path, MAX_RECHECK_SECONDS) == hash_file(path)


@pytest.mark.parametrize("wait", [30, SETTLE_SECONDS * 2])  # the second: the PC slept, or a slow poll
def test_coarse_share_times_are_covered_by_settling(cache, clock, tmp_path, monkeypatch, wait):
    """Two versions written within one 2-second tick of the share look identical."""
    path = write(tmp_path / "fax.pdf", b"one")
    same = hash_cache._signature(path)
    monkeypatch.setattr(hash_cache, "_signature", lambda *_: same)
    cache.get(path, MAX_RECHECK_SECONDS)
    write(path, b"two")
    clock.mono += wait
    assert cache.get(path, MAX_RECHECK_SECONDS) == hash_file(path)


def test_slowly_written_file_is_read_until_it_stops_changing(cache, clock, tmp_path, monkeypatch):
    """Windows can hold back size and date changes while the writer still has the file open."""
    path = write(tmp_path / "fax.pdf", b"part 0")
    same = hash_cache._signature(path)
    monkeypatch.setattr(hash_cache, "_signature", lambda *_: same)
    for part in range(60):  # 30 minutes
        write(path, b"part %d" % part)
        assert cache.get(path, MAX_RECHECK_SECONDS) == hash_file(path)
        clock.mono += 30


@pytest.mark.parametrize("skew", [-2 * 86_400, -90_000])
def test_file_dated_in_the_future_is_always_read(cache, reads, clock, tmp_path, skew):
    path = write(tmp_path / "fax.pdf", b"one")
    settle(cache, clock, path)
    clock.skew = skew  # the PC's date jumped back
    reads.clear()
    for _ in range(3):
        cache.get(path, MAX_RECHECK_SECONDS)
    assert len(reads) == 3


def test_elapsed_time_running_backwards_means_a_read(cache, reads, clock, tmp_path):
    path = write(tmp_path / "fax.pdf", b"one")
    settle(cache, clock, path)
    clock.mono += 1000
    cache.get(path, 100)
    clock.mono -= 500
    reads.clear()
    cache.get(path, 100)
    assert len(reads) == 1


def test_failed_file_details_mean_a_read(cache, reads, clock, tmp_path, monkeypatch):
    path = write(tmp_path / "fax.pdf", b"one")
    settle(cache, clock, path)
    real, reads[:] = os.stat, []
    monkeypatch.setattr(
        hash_cache, "os", SimpleNamespace(stat=lambda p: (_ for _ in ()).throw(OSError("share error")))
    )
    assert cache.get(path, MAX_RECHECK_SECONDS) == hash_file(path)
    monkeypatch.setattr(hash_cache, "os", SimpleNamespace(stat=real))
    cache.get(path, MAX_RECHECK_SECONDS)  # nothing was remembered from the doubtful read
    assert len(reads) == 2


def test_file_changed_while_being_read_is_not_remembered(clock, tmp_path):
    path = write(tmp_path / "fax.pdf", b"one")

    def slow_read(p):
        result = hash_file(p)
        write(path, b"longer")
        return result

    cache = HashCache(slow_read)
    cache.get(path, MAX_RECHECK_SECONDS)
    assert cache._known == {}


def test_missing_file_still_raises(cache, clock, tmp_path):
    with pytest.raises(OSError):
        cache.get(tmp_path / "gone.pdf", MAX_RECHECK_SECONDS)


@pytest.mark.parametrize("value,expected", [
    (None, 0), ("0", 0), ("-5", 0), ("", 0), ("abc", 0), ("nan", 0), ("None", 0), ("True", 0),
    ("600", 600), ("3600", 3600), ("3600.0", 3600), ("999999", MAX_RECHECK_SECONDS),
    ("inf", MAX_RECHECK_SECONDS),
])
def test_recheck_setting(tmp_path, value, expected):
    """Off unless it is a positive number. set_config stores str(value), so null becomes "None"."""
    db = Database(db_path=tmp_path / "test.db")
    if value is not None:
        db.set_config("file_recheck_seconds", value)
    db.close()
    db = Database(db_path=tmp_path / "test.db")  # kept over a restart
    assert watcher.FolderWatcher(db).recheck_seconds() == expected
    db.close()


class FakeServer:
    """Keeps uploads by content, like the backend."""

    def __init__(self):
        self.stored, self.ready, self.log = set(), set(), []

    def upload(self, new_file):
        self.stored.add(new_file.file_hash)
        self.log.append(("upload", new_file.path.name, new_file.file_hash))
        return UploadResult(success=True, remote_id="remote")

    def check_exists(self, hashes):
        return [h for h in hashes if h in self.stored]

    def check_cleanup(self, hashes):
        return [h for h in hashes if h in self.ready]

    def reconcile(self, hashes):
        self.log.append(("inbox", sorted(hashes)))
        return {}


def run_history(root: Path, seed: int, clock, recheck: str | None):
    """Play a random folder history through the real engine and return everything it did."""
    rng, inbox = random.Random(seed), root / "inbox"
    inbox.mkdir(parents=True)
    server, count, modified = FakeServer(), 0, OLD

    def start():
        db = Database(db_path=root / "state.db")
        db.add_folder(str(inbox), "fax")
        if recheck is not None:
            db.set_config("file_recheck_seconds", recheck)
        return SyncEngine(db, server)

    engine = start()
    for _ in range(60):
        for _ in range(rng.randint(0, 3)):
            count += 1
            modified += 7
            files = sorted(p for p in inbox.iterdir() if p.is_file())
            action = rng.choice("nnnnomcdrsb") if files else "n"
            chosen = rng.choice(files) if files else None
            if action == "n":
                write(inbox / f"new{count}.pdf", b"%05d" % count, modified)
            elif action == "o":  # overwritten in place, same size
                write(chosen, b"%05d" % count, modified)
            elif action == "m":
                chosen.rename(inbox / f"moved{count}.pdf")
            elif action == "c":
                shutil.copy2(chosen, inbox / f"copy{count}.pdf")
            elif action == "d":  # filed by staff
                chosen.unlink()
            elif action == "r":  # filed by Layrd
                server.ready.add(hash_file(chosen))
            elif action == "s":  # lost on the server
                server.stored.discard(hash_file(chosen))
            elif action == "b":  # agent restarted
                engine.db.close()
                engine = start()
        engine.run_sync_cycle()
        clock.mono += rng.choice([30, 30, 30, 400])
        recycled = inbox / RECYCLE_FOLDER_NAME
        # Recycled names can carry a row number, which depends on folder listing order.
        moved = sorted(p.name.split("_")[0].split(".")[0] for p in recycled.iterdir()) if recycled.exists() else []
        server.log.append(("disk", sorted(p.name for p in inbox.iterdir()), moved))
    engine.db.close()
    return server.log


@pytest.mark.parametrize("seed", range(25))
def test_same_uploads_moves_and_reports_as_reading_every_file(tmp_path, clock, seed):
    always_read = run_history(tmp_path / "a", seed, clock, recheck=None)
    skipping = run_history(tmp_path / "b", seed, clock, recheck="3600")

    def comparable(log):  # uploads within one poll follow the folder's listing order
        polls, uploads = [], []
        for entry in log:
            uploads.append(entry[1:]) if entry[0] == "upload" else polls.append(entry)
            if entry[0] == "disk":
                polls.append(sorted(uploads))
                uploads = []
        return polls

    assert comparable(skipping) == comparable(always_read)


def test_repair_reads_every_file(tmp_path, clock, monkeypatch):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = write(inbox / "fax.pdf", b"one")
    db = Database(db_path=tmp_path / "state.db")
    db.add_folder(str(inbox), "fax")
    db.set_config("file_recheck_seconds", "3600")
    server = FakeServer()
    engine = SyncEngine(db, server)
    for _ in range(3):
        engine.run_sync_cycle()
        clock.mono += SETTLE_SECONDS
    same = hash_cache._signature(path)
    monkeypatch.setattr(hash_cache, "_signature", lambda *_: same)
    write(path, b"two")
    engine.repair_hashes([hash_file(path)])
    assert [e[2] for e in server.log if e[0] == "upload"][-1] == hash_file(path)
    db.close()


def test_files_that_left_the_inbox_are_forgotten(tmp_path, clock):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    write(inbox / "a.pdf", b"a")
    write(inbox / "b.pdf", b"b")
    db = Database(db_path=tmp_path / "state.db")
    db.add_folder(str(inbox), "fax")
    db.set_config("file_recheck_seconds", "3600")
    engine = SyncEngine(db, FakeServer())
    engine.run_sync_cycle()
    (inbox / "a.pdf").unlink()
    engine.run_sync_cycle()
    assert [Path(p).name for p in engine.watcher._hashes._known] == ["b.pdf"]
    db.close()


def test_replaced_file_is_uploaded_and_not_moved_to_recycle(tmp_path, clock, monkeypatch):
    """The backend finished with the old fax, but another one now sits under its name."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = write(inbox / "fax.pdf", b"one")
    old_hash = hash_file(path)
    db = Database(db_path=tmp_path / "state.db")
    db.add_folder(str(inbox), "fax")
    db.set_config("file_recheck_seconds", "3600")
    server = FakeServer()
    engine = SyncEngine(db, server)
    for _ in range(3):
        engine.run_sync_cycle()
        clock.mono += SETTLE_SECONDS

    same = hash_cache._signature(path)
    monkeypatch.setattr(hash_cache, "_signature", lambda *_: same)
    write(path, b"two")
    server.ready.add(old_hash)
    engine.run_sync_cycle()
    assert path.read_bytes() == b"two"
    engine.run_sync_cycle()
    assert [e[2] for e in server.log if e[0] == "upload"] == [old_hash, hash_file(path)]
    server.ready.add(hash_file(path))
    engine.run_sync_cycle()
    assert [p.read_bytes() for p in (inbox / RECYCLE_FOLDER_NAME).iterdir()] == [b"two"]
    db.close()


def test_switching_on_and_off_applies_from_the_next_poll(tmp_path, clock, monkeypatch):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    write(inbox / "fax.pdf", b"one")
    db = Database(db_path=tmp_path / "state.db")
    db.add_folder(str(inbox), "fax")
    engine = SyncEngine(db, FakeServer())
    reads, real = [], engine.watcher._hashes._read_hash
    engine.watcher._hashes._read_hash = lambda p: reads.append(p) or real(p)

    def reads_in_last_of(polls):
        for _ in range(polls):
            clock.mono += SETTLE_SECONDS
            reads.clear()
            engine.run_sync_cycle()
        return len(reads)

    assert reads_in_last_of(5) == 2  # off: the scan and the inbox report, on every poll
    db.set_config("file_recheck_seconds", "3600")
    assert reads_in_last_of(1) == 2  # nothing was remembered while it was off
    assert reads_in_last_of(3) == 0
    db.set_config("file_recheck_seconds", "0")
    assert reads_in_last_of(1) == 2
    assert engine.watcher._hashes._known == {}
    db.close()


def test_switching_off_during_a_poll_keeps_that_poll_safe(tmp_path, clock, monkeypatch):
    """The scan used a remembered hash, so the clean-up after it must still check the file."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = write(inbox / "fax.pdf", b"one")
    db = Database(db_path=tmp_path / "state.db")
    db.add_folder(str(inbox), "fax")
    db.set_config("file_recheck_seconds", "3600")
    server = FakeServer()
    engine = SyncEngine(db, server)
    for _ in range(3):
        engine.run_sync_cycle()
        clock.mono += SETTLE_SECONDS
    server.ready.add(hash_file(path))
    same = hash_cache._signature(path)
    monkeypatch.setattr(hash_cache, "_signature", lambda *_: same)
    write(path, b"two")
    server.reconcile = lambda hashes: db.set_config("file_recheck_seconds", "0")
    engine.run_sync_cycle()
    assert path.read_bytes() == b"two"
    db.close()


@pytest.mark.parametrize("value", [None, "0"])
def test_nothing_new_runs_while_it_is_off(tmp_path, clock, monkeypatch, value):
    def unexpected(*args, **kwargs):
        raise AssertionError("only used when skipping is on")

    monkeypatch.setattr(watcher, "os", SimpleNamespace(scandir=unexpected))
    monkeypatch.setattr(hash_cache, "_signature", unexpected)
    monkeypatch.setattr(watcher.FolderWatcher, "read_hash", unexpected)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = write(inbox / "fax.pdf", b"one")
    db = Database(db_path=tmp_path / "state.db")
    db.add_folder(str(inbox), "fax")
    if value is not None:
        db.set_config("file_recheck_seconds", value)
    server = FakeServer()
    engine = SyncEngine(db, server)
    engine.run_sync_cycle()
    server.ready.add(hash_file(path))
    engine.run_sync_cycle()
    assert [p.name for p in (inbox / RECYCLE_FOLDER_NAME).iterdir()] == ["fax.pdf"]
    db.close()


def test_nothing_is_stored_in_the_local_database(tmp_path, clock):
    """So an older version can open it, and an upgrade starts by reading every file."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    write(inbox / "fax.pdf", b"one")
    db = Database(db_path=tmp_path / "state.db")
    db.add_folder(str(inbox), "fax")
    db.set_config("file_recheck_seconds", "3600")
    engine = SyncEngine(db, FakeServer())
    engine.run_sync_cycle()
    before = list(db.conn.iterdump())
    for _ in range(5):
        clock.mono += SETTLE_SECONDS
        engine.run_sync_cycle()
    assert list(db.conn.iterdump()) == before
    db.close()

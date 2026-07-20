"""Tests for targeted remote repair behavior."""

import os
import threading
import time

from layrd_sync.database import Database, hash_file
from layrd_sync.sync_engine import SyncEngine
from layrd_sync.uploader import UploadResult


class FakeUploader:
    def __init__(self):
        self.uploaded = []

    def upload(self, new_file):
        self.uploaded.append(new_file)
        return UploadResult(success=True, remote_id="remote-1")

    def reconcile(self, inbox_hashes):
        return {
            "inbox_count": len(inbox_hashes),
            "active_count": len(inbox_hashes),
            "reconciled_count": 0,
        }

    def check_exists(self, file_hashes):
        return file_hashes

    def check_cleanup(self, file_hashes):
        return []


def test_repair_hashes_reuploads_cleaned_file(tmp_path):
    db = Database(db_path=tmp_path / "test.db")
    folder_path = tmp_path / "inbox"
    folder_path.mkdir()
    file_path = folder_path / "fax.pdf"
    file_path.write_bytes(b"fax contents")
    old_time = time.time() - 60
    os.utime(file_path, (old_time, old_time))

    folder = db.add_folder(str(folder_path), "fax")
    file_hash = hash_file(file_path)
    db.record_upload(
        folder.id,
        file_path.name,
        file_hash,
        file_path.stat().st_size,
        file_path.stat().st_mtime,
        "cleaned",
    )
    uploader = FakeUploader()
    engine = SyncEngine(db, uploader)

    assert engine.repair_hashes([file_hash]) == 1
    assert [item.file_hash for item in uploader.uploaded] == [file_hash]
    assert db.is_file_uploaded(folder.id, file_path.name)

    db.close()


def test_wait_until_idle_waits_for_active_cycle(tmp_path):
    db = Database(db_path=tmp_path / "test.db")
    engine = SyncEngine(db, FakeUploader())
    engine._lock.acquire()

    timer = threading.Timer(0.05, engine._lock.release)
    timer.start()
    try:
        assert engine.wait_until_idle(timeout=1)
    finally:
        timer.join()
        if engine._lock.locked():
            engine._lock.release()
        db.close()

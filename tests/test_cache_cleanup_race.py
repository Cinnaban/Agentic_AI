import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from shared_storage.storage_manager import StorageManager


@pytest.mark.parametrize("suffix", [".json", ".tmp"])
def test_cache_cleanup_tolerates_another_process_removing_expired_file(
    tmp_path, monkeypatch, suffix
):
    cache_file = tmp_path / f"expired{suffix}"
    old = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
    cache_file.write_text(json.dumps({"created_at": old, "expires_at": old}), encoding="utf-8")
    storage = object.__new__(StorageManager)
    storage.directories = {"cache": tmp_path}
    storage._cache_lock = threading.RLock()
    monkeypatch.setattr(storage, "is_older_than", lambda path, days: True)
    unlink = Path.unlink

    def competing_unlink(path, *args, **kwargs):
        if path == cache_file:
            unlink(path)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", competing_unlink)
    assert storage.cleanup_expired_cache() == {"deleted": 0}


def test_cache_cleanup_does_not_hide_unlink_errors(tmp_path, monkeypatch):
    cache_file = tmp_path / "expired.tmp"
    cache_file.touch()
    storage = object.__new__(StorageManager)
    storage.directories = {"cache": tmp_path}
    storage._cache_lock = threading.RLock()
    monkeypatch.setattr(storage, "is_older_than", lambda path, days: True)

    def denied_unlink(path):
        raise PermissionError("permission denied")

    monkeypatch.setattr(Path, "unlink", denied_unlink)
    with pytest.raises(PermissionError):
        storage.cleanup_expired_cache()

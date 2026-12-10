import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from changedetectionio.model.Watch import model as watch_model
from changedetectionio.snapshot_retention import (
    COUNT_MODE,
    DAYS_MODE,
    RetentionPolicy,
    SnapshotReferenceRegistry,
    SnapshotRetentionCleaner,
    cleanup_watch,
    resolve_retention_policy,
)

DAY = 86400


def make_watch(tmp_path):
    datastore_path = tmp_path / "datastore"
    datastore_path.mkdir()
    datastore = {"settings": {"application": {}}, "watching": {}}
    watch = watch_model(
        datastore_path=str(datastore_path),
        __datastore=datastore,
        default={"url": "https://example.com", "title": "Retention test"},
    )
    datastore["watching"][watch["uuid"]] = watch
    return watch, datastore


def add_snapshot(watch, timestamp, content=None, snapshot_id=None):
    return watch.save_history_blob(
        contents=content or f"snapshot content for {timestamp}",
        timestamp=timestamp,
        snapshot_id=snapshot_id or f"snap-{timestamp}",
    )


def make_cleaner(datastore, **kwargs):
    store = SimpleNamespace(data=datastore, lock=threading.Lock())
    return SnapshotRetentionCleaner(
        store, interval_seconds=3600, startup_delay_seconds=0, is_busy=lambda _uuid: False, **kwargs
    )


def test_count_retention_keeps_newest_n_and_rewrites_index(tmp_path):
    watch, datastore = make_watch(tmp_path)
    now = 1_000_000
    timestamps = [now - 400, now - 300, now - 200, now - 100, now]
    for timestamp in timestamps:
        add_snapshot(watch, timestamp)

    watch["history_snapshot_max_length"] = 2
    stats = make_cleaner(datastore).run_once(now=now)

    assert stats["watches_scanned"] == 1
    assert stats["entries_deleted"] == 3
    assert stats["files_deleted"] == 3
    assert stats["bytes_freed"] == sum(
        len(f"snapshot content for {timestamp}".encode()) for timestamp in timestamps[:3]
    )
    assert stats["bytes_freed"] > 0
    assert list(watch.history.keys()) == [str(now - 100), str(now)]
    assert watch.get_history_snapshot(timestamp=str(now)) == f"snapshot content for {now}"

    remaining_files = {path.name for path in Path(watch.data_dir).iterdir()}
    assert "snap-1000000.txt" in remaining_files
    assert "snap-999900.txt" in remaining_files
    assert "snap-999600.txt" not in remaining_files


def test_days_retention_deletes_only_expired_snapshots(tmp_path):
    watch, datastore = make_watch(tmp_path)
    now = 10_000_000
    timestamps = [now - 10 * DAY, now - 5 * DAY, now - 2 * DAY, now - DAY, now]
    for timestamp in timestamps:
        add_snapshot(watch, timestamp)

    watch["history_snapshot_retention_days"] = 3
    stats = make_cleaner(datastore).run_once(now=now)

    assert stats["entries_deleted"] == 2
    assert list(watch.history.keys()) == [
        str(now - 2 * DAY),
        str(now - DAY),
        str(now),
    ]
    assert not (tmp_path / "datastore" / watch["uuid"] / f"snap-{now - 10 * DAY}.txt").exists()
    assert not (tmp_path / "datastore" / watch["uuid"] / f"snap-{now - 5 * DAY}.txt").exists()
    assert (tmp_path / "datastore" / watch["uuid"] / f"snap-{now - 2 * DAY}.txt").exists()


def test_day_retention_never_deletes_newest_snapshot_even_if_expired(tmp_path):
    watch, _datastore = make_watch(tmp_path)
    now = 20_000_000
    old_timestamp = now - 10 * DAY
    newest_timestamp = now - 9 * DAY
    add_snapshot(watch, old_timestamp)
    add_snapshot(watch, newest_timestamp)

    watch["history_snapshot_retention_days"] = 1
    result = cleanup_watch(watch, now=now)

    assert result.entries_deleted == 1
    assert list(watch.history.keys()) == [str(newest_timestamp)]
    assert (tmp_path / "datastore" / watch["uuid"] / f"snap-{newest_timestamp}.txt").exists()
    assert watch.get_history_snapshot(timestamp=str(newest_timestamp)) == (
        f"snapshot content for {newest_timestamp}"
    )


def test_referenced_snapshot_is_not_deleted(tmp_path):
    watch, _datastore = make_watch(tmp_path)
    now = 30_000_000
    old_timestamp = now - 10 * DAY
    newest_timestamp = now - 9 * DAY
    add_snapshot(watch, old_timestamp)
    add_snapshot(watch, newest_timestamp)

    policy = RetentionPolicy(DAYS_MODE, 1, source="test")
    registry = SnapshotReferenceRegistry()
    old_path = watch.history[str(old_timestamp)]

    with registry.reference(old_path):
        result = cleanup_watch(watch, policy=policy, now=now, registry=registry)
        assert result.entries_deleted == 0
        assert result.protected_count == 2
        assert list(watch.history.keys()) == [str(old_timestamp), str(newest_timestamp)]

    result = cleanup_watch(watch, policy=policy, now=now, registry=registry)
    assert result.entries_deleted == 1
    assert list(watch.history.keys()) == [str(newest_timestamp)]


def test_running_watch_is_skipped_without_deletion(tmp_path):
    watch, _datastore = make_watch(tmp_path)
    now = 40_000_000
    add_snapshot(watch, now - 10 * DAY)
    add_snapshot(watch, now - 9 * DAY)
    policy = RetentionPolicy(DAYS_MODE, 1, source="test")

    result = cleanup_watch(watch, policy=policy, now=now, is_running=lambda _uuid: True)

    assert result.skipped_reason == "watch_running"
    assert result.entries_deleted == 0
    assert len(watch.history) == 2


def test_registry_deletes_plain_and_brotli_pair_as_one_group(tmp_path):
    plain = tmp_path / "snapshot.txt"
    compressed = Path(str(plain) + ".br")
    plain.write_text("plain", encoding="utf-8")
    compressed.write_bytes(b"compressed")
    registry = SnapshotReferenceRegistry()

    removed, files_deleted, bytes_freed = registry.delete_paths_if_unreferenced([plain, compressed])
    assert removed is True
    assert files_deleted == 2
    assert bytes_freed == len(b"plain") + len(b"compressed")
    assert not plain.exists()
    assert not compressed.exists()

    plain.write_text("plain", encoding="utf-8")
    compressed.write_bytes(b"compressed")
    with registry.reference(compressed):
        removed, files_deleted, _bytes_freed = registry.delete_paths_if_unreferenced(
            [plain, compressed]
        )
    assert removed is False
    assert files_deleted == 0
    assert plain.exists()
    assert compressed.exists()


def test_watch_policy_overrides_global_and_empty_values_inherit(tmp_path):
    watch, _datastore = make_watch(tmp_path)
    watch["history_snapshot_retention_days"] = 7
    global_settings = {"history_snapshot_max_length": 3}

    policy = resolve_retention_policy(watch, global_settings)
    assert policy.mode == DAYS_MODE
    assert policy.limit == 7
    assert policy.source.startswith("watch:")

    watch["history_snapshot_retention_days"] = None
    policy = resolve_retention_policy(watch, global_settings)
    assert policy.mode == COUNT_MODE
    assert policy.limit == 3
    assert policy.source.startswith("global:")


def test_invalid_retention_value_raises_config_error(tmp_path):
    watch, _datastore = make_watch(tmp_path)
    watch["history_snapshot_max_length"] = 0
    with pytest.raises(ValueError, match="history_snapshot_max_length"):
        resolve_retention_policy(watch, {})


def test_scanner_aggregates_multiple_processor_indexes(tmp_path):
    watch, datastore = make_watch(tmp_path)
    now = 50_000_000
    add_snapshot(watch, now - 10 * DAY, snapshot_id="text-old")
    add_snapshot(watch, now - 9 * DAY, snapshot_id="text-new")

    watch_dir = tmp_path / "datastore" / watch["uuid"]
    restock_old = now - 12 * DAY
    restock_new = now - 11 * DAY
    (watch_dir / f"restock-{restock_old}.txt").write_text("old restock", encoding="utf-8")
    (watch_dir / f"restock-{restock_new}.txt").write_text("new restock", encoding="utf-8")
    (watch_dir / "history-restock_diff.txt").write_text(
        f"{restock_old},restock-{restock_old}.txt\n{restock_new},restock-{restock_new}.txt\n",
        encoding="utf-8",
    )

    watch["history_snapshot_retention_days"] = 1
    stats = make_cleaner(datastore).run_once(now=now)

    assert stats["entries_deleted"] == 2
    assert not (watch_dir / f"restock-{restock_old}.txt").exists()
    assert (watch_dir / f"restock-{restock_new}.txt").exists()
    assert not (watch_dir / "text-old.txt").exists()
    assert (watch_dir / "text-new.txt").exists()


def test_dry_run_does_not_change_files_or_index(tmp_path):
    watch, datastore = make_watch(tmp_path)
    now = 60_000_000
    old_timestamp = now - 10 * DAY
    newest_timestamp = now - 9 * DAY
    add_snapshot(watch, old_timestamp)
    add_snapshot(watch, newest_timestamp)
    watch["history_snapshot_retention_days"] = 1

    stats = make_cleaner(datastore).run_once(now=now, dry_run=True)

    assert stats["entries_deleted"] == 1
    assert stats["files_deleted"] == 0
    assert len(watch.history) == 2
    assert (tmp_path / "datastore" / watch["uuid"] / f"snap-{old_timestamp}.txt").exists()

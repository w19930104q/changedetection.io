"""Snapshot retention policy planning and background cleanup.

The module is intentionally independent of Flask and the worker event loop.  The
long-running scanner owns one watch at a time and performs only file/index work,
so detection workers continue to fetch and process checks in their own threads.

Safety rules implemented here:

* The newest snapshot in each history index is always retained.  A day-based
  policy can therefore age out older snapshots without ever removing the current
  snapshot that watch state and detection use.
* Snapshots currently being read through ``Watch.get_history_snapshot()`` are
  registered in :class:`SnapshotReferenceRegistry` and are skipped.
* A watch claimed by a detection worker is skipped by the whole-instance scan;
  the next scan revisits it.
* History indexes are rewritten atomically after files are removed.  A failed
  deletion keeps its index line, so the index never points at a snapshot that
  was not actually removed.
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

COUNT_MODE = "count"
DAYS_MODE = "days"
RETENTION_MODES = (COUNT_MODE, DAYS_MODE)

DAY_SECONDS = 86400
MIN_RETENTION_VALUE = 1
MAX_RETENTION_COUNT = 1_000_000
MAX_RETENTION_DAYS = 36_500

COUNT_FIELD = "history_snapshot_max_length"
DAYS_FIELD = "history_snapshot_retention_days"
MODE_FIELD = "history_snapshot_retention_mode"

COUNT_FIELD_ALIASES = (
    COUNT_FIELD,
    "history_snapshot_keep_count",
    "history_retention_count",
    "snapshot_keep_count",
)
DAYS_FIELD_ALIASES = (
    DAYS_FIELD,
    "history_snapshot_max_age_days",
    "history_retention_days",
    "snapshot_retention_days",
    "history_snapshot_max_days",
)
MODE_FIELD_ALIASES = (
    MODE_FIELD,
    "retention_mode",
    "snapshot_retention_mode",
)

HISTORY_INDEX_RE = re.compile(r"^history(?:-[^/\\]+)?\.txt$")


class RetentionConfigError(ValueError):
    """A retention value is missing, invalid, or uses an unknown mode."""


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning(f"Invalid integer in {name}={raw!r}; using {default}")
        return default
    return max(minimum, value)


DEFAULT_SCAN_INTERVAL_SECONDS = _env_int(
    "SNAPSHOT_RETENTION_SCAN_INTERVAL_SECONDS", 3600, minimum=60
)
DEFAULT_STARTUP_DELAY_SECONDS = _env_int("SNAPSHOT_RETENTION_STARTUP_DELAY_SECONDS", 60, minimum=0)


def _coerce_positive_int(value: Any, *, minimum: int, maximum: int, field_name: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise RetentionConfigError(f"{field_name} must be an integer, got boolean")
    if isinstance(value, float):
        if not value.is_integer():
            raise RetentionConfigError(f"{field_name} must be a whole number")
        number = int(value)
    elif isinstance(value, int):
        number = value
    else:
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise RetentionConfigError(f"{field_name} must be an integer") from exc

    if not minimum <= number <= maximum:
        raise RetentionConfigError(f"{field_name} must be between {minimum} and {maximum}")
    return number


def normalize_retention_mode(value: Any) -> str | None:
    if value is None or value == "":
        return None
    mode = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    if mode in {COUNT_MODE, "counts", "number", "n", "newest_n", "latest_n", "snapshots"}:
        return COUNT_MODE
    if mode in {DAYS_MODE, "days", "day", "age", "time", "last_n_days", "rolling_days"}:
        return DAYS_MODE
    raise RetentionConfigError(f"Unknown snapshot retention mode: {value!r}")


def _first_mapping_value(mapping: Mapping[str, Any], names: tuple[str, ...]) -> Any:
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    nested = mapping.get("history_retention")
    if isinstance(nested, Mapping):
        for name in names:
            if name in nested and nested[name] is not None:
                return nested[name]
    return None


@dataclass(frozen=True)
class RetentionPolicy:
    """Resolved retention rule for one watch or the global defaults."""

    mode: str | None = None
    limit: int | None = None
    source: str = "disabled"

    @property
    def enabled(self) -> bool:
        return self.mode in RETENTION_MODES and bool(self.limit)

    def cutoff_timestamp(self, now: int) -> int | None:
        if self.mode != DAYS_MODE or not self.limit:
            return None
        return int(now) - int(self.limit) * DAY_SECONDS

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "limit": self.limit, "source": self.source}


def retention_policy_from_mapping(
    mapping: Mapping[str, Any], scope: str = "watch"
) -> RetentionPolicy:
    """Build a policy from watch/settings fields.

    The canonical fields are ``history_snapshot_max_length`` (count) and
    ``history_snapshot_retention_days`` (age).  A small set of aliases and a
    nested ``history_retention`` object are accepted so API clients and tests
    can use descriptive names without coupling storage to one spelling.
    """
    if not isinstance(mapping, Mapping):
        return RetentionPolicy()

    mode_raw = _first_mapping_value(mapping, MODE_FIELD_ALIASES)
    nested = mapping.get("history_retention")
    nested_value = None
    if isinstance(nested, Mapping):
        mode_raw = mode_raw or nested.get("mode") or nested.get("type")
        nested_value = nested.get("value", nested.get("limit"))
        if nested_value is None:
            nested_value = nested.get("count") or nested.get("days")

    mode = normalize_retention_mode(mode_raw)
    count_raw = _first_mapping_value(mapping, COUNT_FIELD_ALIASES)
    days_raw = _first_mapping_value(mapping, DAYS_FIELD_ALIASES)

    if nested_value is not None:
        if mode == DAYS_MODE:
            days_raw = nested_value
        elif mode == COUNT_MODE:
            count_raw = nested_value

    count_limit = _coerce_positive_int(
        count_raw,
        minimum=MIN_RETENTION_VALUE,
        maximum=MAX_RETENTION_COUNT,
        field_name=COUNT_FIELD,
    )
    days_limit = _coerce_positive_int(
        days_raw,
        minimum=MIN_RETENTION_VALUE,
        maximum=MAX_RETENTION_DAYS,
        field_name=DAYS_FIELD,
    )

    return _policy_from_limits(mode, count_limit, days_limit, scope)


def _policy_from_limits(
    mode: str | None, count_limit: int | None, days_limit: int | None, scope: str
) -> RetentionPolicy:
    if mode == COUNT_MODE:
        if count_limit is None:
            raise RetentionConfigError(
                f"{scope} count retention requires {COUNT_FIELD} to be a positive integer"
            )
        return RetentionPolicy(COUNT_MODE, count_limit, f"{scope}:{COUNT_FIELD}")

    if mode == DAYS_MODE:
        if days_limit is None:
            raise RetentionConfigError(
                f"{scope} day retention requires {DAYS_FIELD} to be a positive integer"
            )
        return RetentionPolicy(DAYS_MODE, days_limit, f"{scope}:{DAYS_FIELD}")

    # Backward-compatible precedence: an explicit count is the long-standing
    # setting.  A day value is used only when no count is configured.
    if count_limit is not None:
        return RetentionPolicy(COUNT_MODE, count_limit, f"{scope}:{COUNT_FIELD}")
    if days_limit is not None:
        return RetentionPolicy(DAYS_MODE, days_limit, f"{scope}:{DAYS_FIELD}")
    return RetentionPolicy()


def resolve_retention_policy(
    watch: Any, application_settings: Mapping[str, Any] | None = None
) -> RetentionPolicy:
    """Resolve watch-specific configuration first, then global application defaults."""
    watch_mapping = watch if isinstance(watch, Mapping) else {}
    watch_policy = retention_policy_from_mapping(watch_mapping, "watch")
    if watch_policy.enabled:
        return watch_policy

    if application_settings is None:
        datastore = getattr(watch, "_datastore", None)
        if isinstance(datastore, Mapping):
            application_settings = datastore.get("settings", {}).get("application", {})

    if isinstance(application_settings, Mapping):
        return retention_policy_from_mapping(application_settings, "global")
    return RetentionPolicy()


def validate_retention_data(data: Mapping[str, Any]) -> str | None:
    """Return an API error message for invalid retention fields, or None."""
    try:
        retention_policy_from_mapping(data, "request")
    except RetentionConfigError as exc:
        return str(exc)
    return None


class SnapshotReferenceRegistry:
    """Track snapshot paths currently in use by reads.

    The lock covers the reference-count update and the check-and-unlink in
    :meth:`delete_if_unreferenced`.  A reader registers its final physical path
    before opening it and keeps the reference until the read finishes.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._references: dict[str, int] = {}

    @staticmethod
    def key_for(path: str | os.PathLike[str]) -> str:
        return os.path.realpath(os.fspath(path))

    @contextmanager
    def reference(self, path: str | os.PathLike[str]) -> Iterator[None]:
        key = self.key_for(path)
        with self._lock:
            self._references[key] = self._references.get(key, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                count = self._references.get(key, 0) - 1
                if count <= 0:
                    self._references.pop(key, None)
                else:
                    self._references[key] = count

    def is_referenced(self, path: str | os.PathLike[str]) -> bool:
        key = self.key_for(path)
        with self._lock:
            return self._references.get(key, 0) > 0

    def delete_if_unreferenced(
        self, path: str | os.PathLike[str], unlink: Callable[[str], None] = os.unlink
    ) -> bool:
        key = self.key_for(path)
        with self._lock:
            if self._references.get(key, 0) > 0:
                return False
            try:
                unlink(os.fspath(path))
            except FileNotFoundError:
                pass
            return True

    def delete_paths_if_unreferenced(
        self, paths: list[str | os.PathLike[str]]
    ) -> tuple[bool, int, int]:
        """Delete a snapshot's physical files as one reference-checked group.

        The check and unlinks happen under the registry lock, so a reader cannot
        register one member of a plain/``.br`` pair after another member has
        already been removed.
        """
        prepared: list[tuple[str, int]] = []
        for path in paths:
            path_text = os.fspath(path)
            try:
                size = os.stat(path_text).st_size
            except FileNotFoundError:
                size = 0
            prepared.append((path_text, size))

        keys = [self.key_for(path) for path, _size in prepared]
        with self._lock:
            if any(self._references.get(key, 0) > 0 for key in keys):
                return False, 0, 0

            files_deleted = 0
            bytes_freed = 0
            for path_text, size in prepared:
                try:
                    os.unlink(path_text)
                except FileNotFoundError:
                    pass
                files_deleted += 1
                bytes_freed += size
            return True, files_deleted, bytes_freed


snapshot_reference_registry = SnapshotReferenceRegistry()


_watch_locks_guard = threading.Lock()
_watch_history_locks: dict[str, threading.RLock] = {}


def get_watch_history_lock(watch: Any) -> threading.RLock:
    """Return a process-wide lock for one watch's history index mutations."""
    if hasattr(watch, "get"):
        key = str(watch.get("uuid") or id(watch))
    else:
        key = str(getattr(watch, "uuid", None) or id(watch))
    with _watch_locks_guard:
        lock = _watch_history_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _watch_history_locks[key] = lock
        return lock


@dataclass(frozen=True)
class SnapshotEntry:
    key: str
    file_name: str
    path: Path
    timestamp: int | None
    order: int
    safe: bool = True


@dataclass
class IndexCleanupResult:
    index_name: str
    entries_scanned: int = 0
    entries_deleted: int = 0
    files_deleted: int = 0
    bytes_freed: int = 0
    protected_count: int = 0
    dry_run: bool = False
    skipped_reason: str | None = None
    deleted_keys: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index_name": self.index_name,
            "entries_scanned": self.entries_scanned,
            "entries_deleted": self.entries_deleted,
            "files_deleted": self.files_deleted,
            "bytes_freed": self.bytes_freed,
            "protected_count": self.protected_count,
            "dry_run": self.dry_run,
            "skipped_reason": self.skipped_reason,
            "deleted_keys": list(self.deleted_keys),
            "errors": list(self.errors),
        }


@dataclass
class WatchCleanupResult:
    uuid: str
    data_dir: str | None
    policy: dict[str, Any] | None = None
    indexes: list[IndexCleanupResult] = field(default_factory=list)
    skipped_reason: str | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def entries_scanned(self) -> int:
        return sum(index.entries_scanned for index in self.indexes)

    @property
    def entries_deleted(self) -> int:
        return sum(index.entries_deleted for index in self.indexes)

    @property
    def files_deleted(self) -> int:
        return sum(index.files_deleted for index in self.indexes)

    @property
    def bytes_freed(self) -> int:
        return sum(index.bytes_freed for index in self.indexes)

    @property
    def protected_count(self) -> int:
        return sum(index.protected_count for index in self.indexes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid,
            "data_dir": self.data_dir,
            "policy": self.policy,
            "skipped_reason": self.skipped_reason,
            "entries_scanned": self.entries_scanned,
            "entries_deleted": self.entries_deleted,
            "files_deleted": self.files_deleted,
            "bytes_freed": self.bytes_freed,
            "protected_count": self.protected_count,
            "errors": list(self.errors + [e for i in self.indexes for e in i.errors]),
            "indexes": [index.to_dict() for index in self.indexes],
        }


def iter_history_indexes(data_dir: str | os.PathLike[str]) -> Iterator[Path]:
    root = Path(data_dir)
    if not root.is_dir():
        return
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if entry.is_file() and HISTORY_INDEX_RE.match(entry.name):
            yield entry


def _parse_timestamp(key: str) -> int | None:
    try:
        return int(str(key).strip())
    except (TypeError, ValueError):
        return None


def _parse_history_index(index_path: Path, data_dir: Path) -> list[SnapshotEntry]:
    root = data_dir.resolve()
    entries: list[SnapshotEntry] = []
    with index_path.open("r", encoding="utf-8") as handle:
        lines = handle.readlines()

    for order, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or "," not in stripped:
            continue
        key, raw_file_name = stripped.split(",", 1)
        file_name = os.path.basename(raw_file_name.strip())
        if not file_name or file_name in {".", ".."}:
            continue

        path = data_dir / file_name
        try:
            resolved = path.resolve(strict=False)
        except OSError:
            resolved = path.absolute()
        safe = resolved == root or root in resolved.parents
        entries.append(
            SnapshotEntry(
                key=key.strip(),
                file_name=file_name,
                path=path,
                timestamp=_parse_timestamp(key),
                order=order,
                safe=safe,
            )
        )
    return entries


def _physical_snapshot_paths(entry: SnapshotEntry) -> list[Path]:
    """Return the indexed file plus its brotli/plain counterpart when present."""
    paths = [entry.path]
    name = entry.file_name
    if name.endswith(".br"):
        plain = Path(str(entry.path)[:-3])
        if plain != entry.path and plain.exists():
            paths.append(plain)
    else:
        compressed = Path(str(entry.path) + ".br")
        if compressed.exists():
            paths.append(compressed)
    return paths


def _entry_is_referenced(entry: SnapshotEntry, registry: SnapshotReferenceRegistry | None) -> bool:
    if registry is None:
        return False
    return any(registry.is_referenced(path) for path in _physical_snapshot_paths(entry))


def select_expired_entries(
    entries: list[SnapshotEntry],
    policy: RetentionPolicy,
    now: int,
    protected_keys: set[str] | None = None,
    registry: SnapshotReferenceRegistry | None = None,
) -> tuple[list[SnapshotEntry], list[SnapshotEntry]]:
    """Return ``(deletable, protected)`` entries for one index.

    Sorting is by snapshot timestamp, with index order as a stable tie breaker.
    The last sorted entry is the newest snapshot and is always protected.
    """
    protected_keys = set(protected_keys or ())
    ordered = sorted(
        entries,
        key=lambda entry: (
            entry.timestamp is None,
            entry.timestamp if entry.timestamp is not None else 0,
            entry.order,
        ),
    )
    if not ordered:
        return [], []

    newest = ordered[-1]
    candidates: list[SnapshotEntry] = []
    if policy.mode == COUNT_MODE:
        keep_count = max(MIN_RETENTION_VALUE, int(policy.limit or MIN_RETENTION_VALUE))
        if len(ordered) > keep_count:
            candidates = ordered[:-keep_count]
    elif policy.mode == DAYS_MODE:
        cutoff = policy.cutoff_timestamp(now)
        if cutoff is not None:
            candidates = [
                entry
                for entry in ordered
                if entry.timestamp is not None and entry.timestamp < cutoff
            ]
    else:
        return [], []

    deletable: list[SnapshotEntry] = []
    protected: list[SnapshotEntry] = []
    for entry in candidates:
        if (
            not entry.safe
            or entry.key == newest.key
            or entry.key in protected_keys
            or _entry_is_referenced(entry, registry)
        ):
            protected.append(entry)
        else:
            deletable.append(entry)
    return deletable, protected


def _delete_entry_files(
    entry: SnapshotEntry, registry: SnapshotReferenceRegistry | None
) -> tuple[int, int, bool]:
    paths = _physical_snapshot_paths(entry)
    if registry is not None:
        removed, files_deleted, bytes_freed = registry.delete_paths_if_unreferenced(paths)
        return bytes_freed, files_deleted, removed

    bytes_freed = 0
    files_deleted = 0
    for path in paths:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            size = 0
        try:
            path.unlink()
            removed = True
        except FileNotFoundError:
            removed = True
        except OSError:
            raise

        if not removed:
            return bytes_freed, files_deleted, False
        files_deleted += 1
        bytes_freed += size
    return bytes_freed, files_deleted, True


def _atomic_write_index(index_path: Path, lines: list[str]) -> None:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{index_path.name}.", suffix=".tmp", dir=index_path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(line + "\n" for line in lines)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, index_path)
    except Exception:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def cleanup_history_index(
    index_path: str | os.PathLike[str],
    policy: RetentionPolicy,
    *,
    now: int | None = None,
    protected_keys: set[str] | None = None,
    registry: SnapshotReferenceRegistry | None = None,
    dry_run: bool = False,
) -> IndexCleanupResult:
    """Apply a policy to one ``history-*.txt`` index and its snapshot files."""
    index_path = Path(index_path)
    result = IndexCleanupResult(index_name=index_path.name, dry_run=dry_run)
    data_dir = index_path.parent
    current_time = int(time.time() if now is None else now)

    try:
        entries = _parse_history_index(index_path, data_dir)
    except Exception as exc:
        result.skipped_reason = "index_parse_error"
        result.errors.append(f"Could not parse {index_path}: {type(exc).__name__}: {exc}")
        logger.opt(exception=True).error(f"Snapshot retention could not read {index_path}")
        return result

    result.entries_scanned = len(entries)
    if not policy.enabled:
        result.skipped_reason = "policy_disabled"
        return result

    deletable, protected = select_expired_entries(
        entries,
        policy,
        current_time,
        protected_keys=protected_keys,
        registry=registry,
    )
    result.protected_count = len(protected)
    if not deletable:
        return result

    deleted_identities: set[tuple[str, str]] = set()
    for entry in deletable:
        if dry_run:
            result.entries_deleted += 1
            result.deleted_keys.append(entry.key)
            continue
        try:
            bytes_freed, files_deleted, removed = _delete_entry_files(entry, registry)
        except OSError as exc:
            result.errors.append(
                f"Could not delete snapshot {entry.file_name}: {type(exc).__name__}: {exc}"
            )
            logger.error(f"Snapshot retention failed deleting {entry.path}: {exc}")
            continue

        if not removed:
            result.protected_count += 1
            continue

        result.entries_deleted += 1
        result.files_deleted += files_deleted
        result.bytes_freed += bytes_freed
        result.deleted_keys.append(entry.key)
        deleted_identities.add((entry.key, entry.file_name))

    if dry_run or not deleted_identities:
        return result

    rewrite_error = _rewrite_index_without_deleted(index_path, deleted_identities)
    if rewrite_error:
        result.errors.append(rewrite_error)
        logger.opt(exception=True).error(
            f"Snapshot retention deleted files but could not rewrite {index_path}"
        )

    return result


def _rewrite_index_without_deleted(
    index_path: Path, deleted_identities: set[tuple[str, str]]
) -> str | None:
    """Rewrite an index, dropping only successfully deleted entries."""
    try:
        with index_path.open("r", encoding="utf-8") as handle:
            original_lines = handle.readlines()
        kept_lines: list[str] = []
        for line in original_lines:
            stripped = line.strip()
            if not stripped or "," not in stripped:
                kept_lines.append(line.rstrip("\r\n"))
                continue
            key, raw_name = stripped.split(",", 1)
            file_name = os.path.basename(raw_name.strip())
            if (key.strip(), file_name) in deleted_identities:
                continue
            kept_lines.append(stripped)
        _atomic_write_index(index_path, kept_lines)
        return None
    except Exception as exc:
        return f"Could not rewrite index {index_path}: {type(exc).__name__}: {exc}"


def cleanup_watch(
    watch: Any,
    *,
    policy: RetentionPolicy | None = None,
    application_settings: Mapping[str, Any] | None = None,
    now: int | None = None,
    registry: SnapshotReferenceRegistry | None = None,
    dry_run: bool = False,
    is_running: Callable[[str], bool] | None = None,
) -> WatchCleanupResult:
    """Clean every history index belonging to one watch."""
    uuid = str(watch.get("uuid") if hasattr(watch, "get") else getattr(watch, "uuid", "unknown"))
    data_dir = getattr(watch, "data_dir", None)
    result = WatchCleanupResult(
        uuid=uuid,
        data_dir=str(data_dir) if data_dir is not None else None,
        policy=(policy or RetentionPolicy()).to_dict(),
    )

    if not data_dir or not Path(data_dir).is_dir():
        result.skipped_reason = "missing_data_dir"
        return result

    lock = get_watch_history_lock(watch)
    with lock:
        if is_running is not None:
            try:
                running = bool(is_running(uuid))
            except Exception as exc:
                logger.warning(f"Retention busy check failed for {uuid}: {exc}")
                running = False
            if running:
                result.skipped_reason = "watch_running"
                return result

        resolved_policy = policy or resolve_retention_policy(watch, application_settings)
        result.policy = resolved_policy.to_dict()
        if not resolved_policy.enabled:
            result.skipped_reason = "policy_disabled"
            return result

        protected_keys = _protected_history_keys(watch)
        index_results = _cleanup_watch_indexes(
            watch_uuid=uuid,
            data_dir=data_dir,
            policy=resolved_policy,
            now=now,
            registry=registry or snapshot_reference_registry,
            dry_run=dry_run,
            protected_keys=protected_keys,
        )
        result.indexes.extend(index_results)
        result.errors.extend(
            error for index_result in index_results for error in index_result.errors
        )

        # Refresh the Watch object's cached history counts/key for the current
        # processor index when this is the live datastore object.
        if not dry_run and hasattr(watch, "history") and callable(watch.history):
            try:
                _ = watch.history
            except Exception:
                logger.debug(f"Could not refresh history cache for watch {uuid}")

    if result.entries_deleted:
        logger.debug(
            f"[{uuid}] Snapshot retention ({resolved_policy.mode}="
            f"{resolved_policy.limit}) removed {result.entries_deleted} snapshot(s), "
            f"{result.files_deleted} file(s), {result.bytes_freed} bytes"
        )
    return result


def _protected_history_keys(watch: Any) -> set[str]:
    """Collect non-policy keys that still point at a referenced snapshot."""
    protected_keys: set[str] = set()
    if hasattr(watch, "get"):
        last_viewed = watch.get("last_viewed")
    else:
        last_viewed = getattr(watch, "last_viewed", None)
    if last_viewed not in (None, "", 0, "0"):
        protected_keys.add(str(last_viewed))

    # The model caches the current processor index's newest key.  Each index
    # also protects its own newest entry during planning.
    try:
        newest_key = getattr(watch, "newest_history_key", None)
        if newest_key not in (None, "", 0, "0"):
            protected_keys.add(str(newest_key))
    except Exception:
        pass
    return protected_keys


def _cleanup_watch_indexes(
    *,
    watch_uuid: str,
    data_dir: str | os.PathLike[str],
    policy: RetentionPolicy,
    now: int | None,
    registry: SnapshotReferenceRegistry,
    dry_run: bool,
    protected_keys: set[str],
) -> list[IndexCleanupResult]:
    index_results: list[IndexCleanupResult] = []
    for index_path in iter_history_indexes(data_dir):
        try:
            index_result = cleanup_history_index(
                index_path,
                policy,
                now=now,
                protected_keys=protected_keys,
                registry=registry,
                dry_run=dry_run,
            )
        except Exception as exc:
            index_result = IndexCleanupResult(
                index_name=index_path.name,
                skipped_reason="unexpected_error",
                errors=[f"{type(exc).__name__}: {exc}"],
            )
            logger.opt(exception=True).error(
                f"Snapshot retention failed for watch {watch_uuid}, index {index_path}"
            )
        index_results.append(index_result)
    return index_results


class SnapshotRetentionCleaner:
    """Whole-datastore scanner intended to run in a dedicated daemon thread."""

    def __init__(
        self,
        datastore: Any,
        *,
        interval_seconds: int | None = None,
        startup_delay_seconds: int | None = None,
        registry: SnapshotReferenceRegistry | None = None,
        is_busy: Callable[[str], bool] | None = None,
    ) -> None:
        self.datastore = datastore
        self.interval_seconds = int(
            DEFAULT_SCAN_INTERVAL_SECONDS if interval_seconds is None else interval_seconds
        )
        self.startup_delay_seconds = int(
            DEFAULT_STARTUP_DELAY_SECONDS
            if startup_delay_seconds is None
            else startup_delay_seconds
        )
        self.registry = registry or snapshot_reference_registry
        self.is_busy = is_busy
        self._run_lock = threading.Lock()
        self._exit_event: threading.Event | None = None
        self.last_stats: dict[str, Any] | None = None

    def is_running(self) -> bool:
        return self._run_lock.locked()

    def status(self) -> dict[str, Any]:
        last_run = self.last_stats
        if last_run is not None:
            # Per-watch details are useful to callers of run_once()/CLI, but the
            # HTTP status endpoint should not serialize 10k result objects.
            last_run = {key: value for key, value in last_run.items() if key != "watch_results"}
        return {
            "running": self.is_running(),
            "interval_seconds": self.interval_seconds,
            "startup_delay_seconds": self.startup_delay_seconds,
            "last_run": last_run,
        }

    def _busy_check(self) -> Callable[[str], bool] | None:
        if self.is_busy is not None:
            return self.is_busy
        try:
            from changedetectionio import worker_pool

            return worker_pool.is_watch_running
        except Exception:
            return None

    def run_once(
        self,
        *,
        now: int | None = None,
        dry_run: bool = False,
        max_watches: int | None = None,
    ) -> dict[str, Any]:
        if not self._run_lock.acquire(blocking=False):
            return {"status": "already_running", "last_run": self.last_stats}

        started_monotonic = time.monotonic()
        started_wall = int(time.time())
        stats: dict[str, Any] = {
            "status": "completed",
            "started_at": started_wall,
            "finished_at": None,
            "duration_seconds": 0.0,
            "watches_scanned": 0,
            "watches_changed": 0,
            "watches_skipped_running": 0,
            "entries_scanned": 0,
            "entries_deleted": 0,
            "files_deleted": 0,
            "bytes_freed": 0,
            "protected_count": 0,
            "errors": 0,
            "dry_run": dry_run,
            "stopped": False,
            "watch_results": [],
        }

        try:
            data = getattr(self.datastore, "data", None) or {}
            watching = data.get("watching", {}) if isinstance(data, Mapping) else {}
            datastore_lock = getattr(self.datastore, "lock", None)
            if datastore_lock is not None:
                with datastore_lock:
                    uuids = list(watching.keys())
            else:
                uuids = list(watching.keys())
            if max_watches is not None:
                uuids = uuids[: max(0, int(max_watches))]

            busy_check = self._busy_check()
            exit_event = self._exit_event
            for index, uuid in enumerate(uuids):
                if exit_event is not None and exit_event.is_set():
                    stats["stopped"] = True
                    break

                watch = watching.get(uuid)
                if watch is None:
                    continue
                stats["watches_scanned"] += 1
                try:
                    result = cleanup_watch(
                        watch,
                        now=now,
                        dry_run=dry_run,
                        registry=self.registry,
                        is_running=busy_check,
                    )
                except Exception as exc:
                    stats["errors"] += 1
                    logger.opt(exception=True).error(
                        f"Snapshot retention scan failed for watch {uuid}: {exc}"
                    )
                    continue

                result_dict = result.to_dict()
                stats["watch_results"].append(result_dict)
                stats["entries_scanned"] += result.entries_scanned
                stats["entries_deleted"] += result.entries_deleted
                stats["files_deleted"] += result.files_deleted
                stats["bytes_freed"] += result.bytes_freed
                stats["protected_count"] += result.protected_count
                stats["errors"] += len(result.errors)
                if result.skipped_reason == "watch_running":
                    stats["watches_skipped_running"] += 1
                if result.entries_deleted:
                    stats["watches_changed"] += 1

                # Yield to other Python threads periodically.  File operations
                # already release the GIL; this also keeps the scanner cooperative
                # with tests and shutdown.
                if index % 25 == 24:
                    time.sleep(0)

            stats["duration_seconds"] = round(time.monotonic() - started_monotonic, 3)
            stats["finished_at"] = int(time.time())
            self.last_stats = stats
            logger.info(
                "Snapshot retention scan complete: "
                f"{stats['watches_scanned']} watches in {stats['duration_seconds']}s, "
                f"removed {stats['entries_deleted']} snapshots / "
                f"{stats['bytes_freed']} bytes, {stats['errors']} errors"
            )
            return stats
        finally:
            self._run_lock.release()

    def run_forever(self, exit_event: threading.Event | None = None) -> None:
        self._exit_event = exit_event
        if exit_event is not None and self.startup_delay_seconds > 0:
            if exit_event.wait(self.startup_delay_seconds):
                return

        while exit_event is None or not exit_event.is_set():
            try:
                self.run_once()
            except Exception as exc:
                logger.opt(exception=True).error(f"Snapshot retention scan loop failed: {exc}")

            if exit_event is None:
                time.sleep(self.interval_seconds)
            elif exit_event.wait(self.interval_seconds):
                return

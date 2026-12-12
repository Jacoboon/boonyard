"""Housekeeping the hosted layer owes its own promises (boonyard #178, #179).

Two jobs. Each is a function of the filesystem, run by a timer on the box, and each
exists because a sentence on the privacy page was true only for as long as somebody
remembered to do something by hand.

* :func:`rollup_meters` folds read-heat rows older than :data:`HEAT_RETENTION_DAYS`
  into per-entry counts, for every meter under the data root. ADR-0013 says of its
  own sidecar that the roll-up "is not optional"; until this module nothing ran it.
  One node whose seat polled ``recent`` every ten seconds grew an 877 MB ``meter.db``
  beside a 6.6 MB wall in ninety-two days (boonyard #179).
* :func:`retire_bundles` deletes the backup bundles of nodes that have left the
  nightly's config. Rotation happens when a node is backed up, so a node that stops
  being backed up kept its last copies for ever: two test nodes removed on
  2026-09-08 still had twelve bundles on the box on 2026-12-11.

The two numbers below are quoted by the privacy page (``legal.py`` imports them), so
the page cannot say one thing while the timers do another.
"""

import sqlite3
import tomllib
from datetime import datetime, timedelta
from pathlib import Path

from . import adapter

# How long a per-read row (an entry id a read returned) is kept as its own row before
# it is folded into that entry's count. ADR-0013 §2a's figure is 180 days and remains
# the package default for a self-hosted node; the hosted layer keeps sixty, which is
# Professor's number ("Let's go 60", 2026-12-11, boonyard #182). Nothing reads the raw
# rows by date: ``entry_heat`` adds raw and rolled-up reads together and ``ghosts`` asks
# only for an entry's newest read, so a shorter window loses no answer any tool gives.
HEAT_RETENTION_DAYS = 60

# The privacy page's promise for a removed node: "the last copy rotates out within 7
# days". See :func:`retire_bundles` for why the cut is one day inside this number.
BUNDLE_RETIRE_WITHIN_DAYS = 7

_BUNDLE_SUFFIXES = (".zip.age", ".zip")
_BUSY_TIMEOUT_MS = 5000
# VACUUM rewrites the whole file under an exclusive lock, so it is worth doing only
# when it gives real space back: at least 8 MiB, and at least a quarter of the file.
_VACUUM_MIN_FREE_BYTES = 8 * 1024 * 1024
_VACUUM_MIN_FREE_FRACTION = 0.25


class UpkeepError(ValueError):
    """A housekeeping run refused to start, because starting would have been destructive."""


# --------------------------------------------------------------------------
# Meters
# --------------------------------------------------------------------------
def find_meters(root: str | Path) -> list[Path]:
    """Every ``meter.db`` the hosted layer writes under ``root``, sorted.

    Three homes: each node's own (``users/<id>/nodes/<slug>/``), each account door's
    (``users/<id>/``) and the aggregate door's (``system/``). Tombstoned nodes live
    outside ``users/`` and are left alone.

    Example:
        find_meters("/var/lib/boonyard")  # -> [Path(".../system/meter.db"), ...]
    """
    base = Path(root)
    found = [
        *base.glob("users/*/nodes/*/meter.db"),
        *base.glob("users/*/meter.db"),
        *base.glob("system/meter.db"),
    ]
    return sorted(p for p in found if p.is_file())


def _check_is_a_database(meter: Path) -> None:
    """Raise ``sqlite3.Error`` unless ``meter`` opens and reads as SQLite. Read-only.

    Asked before the package is handed the file, because the package's own opener does
    not close its connection when the file turns out not to be a database: the handle
    lingers until the garbage collector finds it, and on Windows a file with an open
    handle cannot be moved or deleted (measured 2026-12-11, boonyard #179).
    """
    conn = sqlite3.connect(f"file:{meter.as_posix()}?mode=ro", uri=True)
    try:
        conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    finally:
        conn.close()


def _free_and_total_bytes(meter: Path) -> tuple[int, int]:
    conn = sqlite3.connect(f"file:{meter.as_posix()}?mode=ro", uri=True)
    try:
        page = conn.execute("PRAGMA page_size").fetchone()[0]
        total = conn.execute("PRAGMA page_count").fetchone()[0]
        free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    finally:
        conn.close()
    return free * page, total * page


def _vacuum_if_sparse(meter: Path) -> int:
    """VACUUM ``meter`` when enough of it is free pages; return the bytes given back.

    Deleting rows frees pages inside the file but never shrinks it, so the first
    roll-up of a large meter leaves a file the same size and mostly empty.
    """
    free, total = _free_and_total_bytes(meter)
    if free < _VACUUM_MIN_FREE_BYTES or free < total * _VACUUM_MIN_FREE_FRACTION:
        return 0
    before = meter.stat().st_size
    # isolation_level=None is autocommit: VACUUM cannot run inside a transaction.
    conn = sqlite3.connect(str(meter), isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        conn.execute("VACUUM")
    finally:
        conn.close()
    return max(before - meter.stat().st_size, 0)


def rollup_meters(
    root: str | Path,
    older_than_days: int = HEAT_RETENTION_DAYS,
    *,
    vacuum: bool = False,
    today=None,
) -> list[dict]:
    """Roll up every meter under ``root``; one result row per meter, in path order.

    Each row is ``{"meter": path relative to root, "moved": raw rows folded, "entries":
    distinct ids they belonged to, "cutoff": date, "reclaimed": bytes VACUUM gave back,
    "error": None or a message}``. The fold is the package's own ``meter.rollup``:
    counts and the newest read survive, only the per-read rows go.

    **One bad meter does not stop the rest.** A file that cannot be opened or is not
    a database is reported in its row's ``error`` and the run moves on, which is the
    same degrade-do-not-crash posture the meter itself takes on the read path.

    Example:
        rollup_meters("/var/lib/boonyard", vacuum=True)
    """
    if int(older_than_days) < 0:
        raise UpkeepError(f"older_than_days must be 0 or more, not {older_than_days}")
    base = Path(root)
    rows: list[dict] = []
    for meter in find_meters(base):
        row = {
            "meter": meter.relative_to(base).as_posix(),
            "moved": 0,
            "entries": 0,
            "cutoff": None,
            "reclaimed": 0,
            "error": None,
        }
        try:
            _check_is_a_database(meter)
            result = adapter.meter_rollup(meter, int(older_than_days), today=today)
            row.update(moved=result["moved"], entries=result["entries"], cutoff=result["cutoff"])
            if vacuum:
                row["reclaimed"] = _vacuum_if_sparse(meter)
        except (sqlite3.Error, OSError) as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"
        rows.append(row)
    return rows


# --------------------------------------------------------------------------
# Backup bundles of nodes that are gone
# --------------------------------------------------------------------------
def live_bundle_keys(config_path: str | Path) -> set[str]:
    """The ``[nodes]`` keys of the nightly's generated config: the nodes still backed up.

    **An empty table is refused, not obeyed.** With no live nodes named, every bundle
    directory on the box would look orphaned, and a config that failed to generate
    would turn into the deletion of every backup older than the cut. The same reasoning
    as ``backup-config`` refusing an empty base.

    Example:
        live_bundle_keys("/var/lib/boonyard/system/backup-nodes.toml")
    """
    with open(config_path, "rb") as fh:
        table = tomllib.load(fh).get("nodes")
    if not table:
        raise UpkeepError(
            f"{config_path} has no [nodes] rows. Refusing to retire anything: with no "
            "live nodes named, every bundle on the box would look orphaned."
        )
    return set(table)


def _is_bundle(path: Path, key: str) -> bool:
    """True for a file the nightly wrote for ``key``: ``<key>_<stamp>.zip[.age]``."""
    return path.name.startswith(f"{key}_") and path.name.endswith(_BUNDLE_SUFFIXES)


def retire_bundles(
    config_path: str | Path,
    roots: list[str | Path],
    within_days: int = BUNDLE_RETIRE_WITHIN_DAYS,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict:
    """Delete old bundles of nodes that are no longer in the nightly's config.

    A directory directly under one of ``roots`` whose name is not a ``[nodes]`` key is
    an orphan: its node was removed, so nothing rotates it any more. Its bundles older
    than ``within_days - 1`` days are deleted, and the directory itself once it is
    empty.

    **Why one day inside the promise.** This runs once a night. A bundle written at
    03:00 for a node removed that afternoon is a few seconds short of seven days old
    at the run seven nights later, and would live to an eighth day. Cutting at six days
    means the newest bundle of a removed node is gone at most seven days after the
    removal, which is what the page says.

    **Only what the nightly wrote is ever deleted.** A file that is not
    ``<dir>_<stamp>.zip`` or ``.zip.age`` is counted as ``foreign`` and left where it
    is, and a directory holding one is never removed. Symlinks are not followed. A live
    node's directory is not opened at all.

    Returns ``{"live": n, "cutoff": iso time, "dry_run": bool, "retired": [{"root",
    "dir", "deleted", "kept", "foreign", "removed_dir"}], "skipped": [{"root", "why"}]}``.
    With ``dry_run`` the counts are what would happen and nothing is touched.

    Example:
        retire_bundles("backup-nodes.toml", ["/var/lib/boonyard/backups"], dry_run=True)
    """
    if int(within_days) < 1:
        raise UpkeepError(f"within_days must be 1 or more, not {within_days}")
    live = live_bundle_keys(config_path)
    moment = now or datetime.now()
    cutoff = moment - timedelta(days=int(within_days) - 1)
    cut = cutoff.timestamp()
    report: dict = {
        "live": len(live),
        "cutoff": cutoff.isoformat(timespec="seconds"),
        "dry_run": dry_run,
        "retired": [],
        "skipped": [],
    }
    for raw_root in roots:
        root = Path(raw_root)
        if not root.is_dir():
            report["skipped"].append({"root": root.as_posix(), "why": "not a directory"})
            continue
        for folder in sorted(root.iterdir()):
            if folder.is_symlink() or not folder.is_dir() or folder.name in live:
                continue
            deleted = kept = foreign = 0
            for item in sorted(folder.iterdir()):
                if item.is_symlink() or not item.is_file() or not _is_bundle(item, folder.name):
                    foreign += 1
                elif item.stat().st_mtime < cut:
                    if not dry_run:
                        item.unlink()
                    deleted += 1
                else:
                    kept += 1
            removed_dir = kept == 0 and foreign == 0
            if removed_dir and not dry_run:
                folder.rmdir()
            report["retired"].append(
                {
                    "root": root.as_posix(),
                    "dir": folder.name,
                    "deleted": deleted,
                    "kept": kept,
                    "foreign": foreign,
                    "removed_dir": removed_dir,
                }
            )
    return report

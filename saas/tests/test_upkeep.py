"""Housekeeping: the meter roll-up and the retirement of dead nodes' bundles.

Both jobs delete things, so most of what is pinned here is what they must NOT touch:
a fresh read row, a live node's bundles, a file that is not a bundle, anything at all
when the config that names the live nodes is empty.
"""

import os
import sqlite3
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from boonyardnn import adapter, upkeep
from boonyardnn.cli import EXIT_OK, EXIT_PARTIAL, EXIT_USAGE, build_parser
from boonyardnn.legal import PRIVACY_HTML
from boonyardnn.upkeep import (
    BUNDLE_RETIRE_WITHIN_DAYS,
    HEAT_RETENTION_DAYS,
    UpkeepError,
    find_meters,
    retire_bundles,
    rollup_meters,
)

from .support import TmpRoot
from .test_cli import run

DAY = 86400


def _served_node(tmp: TmpRoot, user: str, node: str, entries: int = 3) -> Path:
    """Provision a node, write ``entries`` rows and read them once through the real
    server, so its ``meter.db`` exists with real rows in it. Returns the meter path."""
    tmp.provision(user, node)
    reg = tmp.registry
    owner = reg.get_user(user)
    ndir = reg.node_dir(owner, reg.get_node(owner, node))
    meter = ndir / "meter.db"
    server = adapter.make_server(
        ndir / "journal.db", profile_path=ndir / "boonyard.toml", meter_path=meter
    )
    for i in range(entries):
        adapter.call_tool(
            server, "log_entry", agent="code", entry_type="note", content=f"row {i}", tags="note"
        )
    adapter.call_tool(server, "recent", limit=entries)
    return meter


def _add_old_hits(meter: Path, entry_ids: list[int], days_old: int, copies: int = 1) -> int:
    """Insert read rows dated ``days_old`` days ago, shaped like the ones already there."""
    stamp = (datetime.now() - timedelta(days=days_old)).isoformat(timespec="seconds")
    conn = sqlite3.connect(str(meter))
    try:
        tool, node = conn.execute("SELECT tool, node FROM read_hit LIMIT 1").fetchone()
        rows = [(stamp, tool, node, eid) for eid in entry_ids] * copies
        conn.executemany(
            "INSERT INTO read_hit (ts, tool, node, entry_id) VALUES (?, ?, ?, ?)", rows
        )
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def _heat(meter: Path) -> dict[int, int]:
    """Total reads per entry id, raw rows and rolled-up counts added together."""
    conn = sqlite3.connect(str(meter))
    try:
        total: dict[int, int] = {}
        for eid, n in conn.execute("SELECT entry_id, COUNT(*) FROM read_hit GROUP BY entry_id"):
            total[eid] = total.get(eid, 0) + n
        for eid, n in conn.execute("SELECT entry_id, reads FROM read_hit_rollup"):
            total[eid] = total.get(eid, 0) + n
        return total
    finally:
        conn.close()


def _raw_rows(meter: Path) -> int:
    conn = sqlite3.connect(str(meter))
    try:
        return conn.execute("SELECT COUNT(*) FROM read_hit").fetchone()[0]
    finally:
        conn.close()


class MeterRollupTests(unittest.TestCase):
    def test_old_rows_fold_into_counts_and_fresh_rows_stay(self):
        with TmpRoot() as tmp:
            meter = _served_node(tmp, "mike-jones", "studio-telephony")
            fresh = _raw_rows(meter)
            self.assertEqual(fresh, 3)
            added = _add_old_hits(meter, [1, 2, 3], days_old=HEAT_RETENTION_DAYS + 5, copies=40)
            before = _heat(meter)

            rows = rollup_meters(tmp.root)

            row = next(r for r in rows if r["meter"].endswith("studio-telephony/meter.db"))
            self.assertIsNone(row["error"])
            self.assertEqual(row["moved"], added)
            self.assertEqual(row["entries"], 3)
            self.assertEqual(_raw_rows(meter), fresh, "only the old rows may go")
            self.assertEqual(_heat(meter), before, "no entry may lose a read to the fold")

    def test_a_row_younger_than_the_window_is_not_touched(self):
        with TmpRoot() as tmp:
            meter = _served_node(tmp, "alice", "wall-one")
            _add_old_hits(meter, [1, 2], days_old=HEAT_RETENTION_DAYS - 2)
            rows = rollup_meters(tmp.root)
            self.assertEqual(sum(r["moved"] for r in rows), 0)
            self.assertEqual(_raw_rows(meter), 5)

    def test_a_second_run_moves_nothing_and_keeps_the_counts(self):
        with TmpRoot() as tmp:
            meter = _served_node(tmp, "alice", "wall-one")
            _add_old_hits(meter, [1, 2, 3], days_old=90, copies=7)
            rollup_meters(tmp.root)
            after_first = _heat(meter)
            again = rollup_meters(tmp.root)
            self.assertEqual(sum(r["moved"] for r in again), 0)
            self.assertEqual(_heat(meter), after_first)

    def test_every_home_of_a_meter_is_found(self):
        with TmpRoot() as tmp:
            node_meter = _served_node(tmp, "alice", "wall-one")
            user_dir = tmp.registry.user_dir(tmp.registry.get_user("alice"))
            for extra in (user_dir / "meter.db", tmp.root / "system" / "meter.db"):
                extra.parent.mkdir(parents=True, exist_ok=True)
                sqlite3.connect(str(extra)).close()
            grave = tmp.root / ".tombstoned" / "someone" / "20260908T000000Z-gone"
            grave.mkdir(parents=True)
            sqlite3.connect(str(grave / "meter.db")).close()

            found = [p.relative_to(tmp.root).as_posix() for p in find_meters(tmp.root)]

            self.assertIn(node_meter.relative_to(tmp.root).as_posix(), found)
            self.assertIn("system/meter.db", found)
            self.assertEqual(len(found), 3)
            self.assertFalse(any(".tombstoned" in p for p in found))

    def test_one_broken_meter_is_reported_and_the_rest_still_run(self):
        with TmpRoot() as tmp:
            good = _served_node(tmp, "alice", "wall-one")
            added = _add_old_hits(good, [1, 2, 3], days_old=90)
            broken = tmp.root / "system" / "meter.db"
            broken.parent.mkdir(parents=True, exist_ok=True)
            broken.write_bytes(b"this is not a database\n" * 200)

            rows = rollup_meters(tmp.root)

            by_meter = {r["meter"]: r for r in rows}
            self.assertIn("DatabaseError", by_meter["system/meter.db"]["error"])
            ok = by_meter[good.relative_to(tmp.root).as_posix()]
            self.assertIsNone(ok["error"])
            self.assertEqual(ok["moved"], added)

    def test_vacuum_gives_the_space_back_only_when_asked(self):
        with TmpRoot() as tmp:
            meter = _served_node(tmp, "mike-jones", "studio-telephony")
            _add_old_hits(meter, [1, 2, 3], days_old=90, copies=20000)
            full = meter.stat().st_size
            with mock.patch.object(upkeep, "_VACUUM_MIN_FREE_BYTES", 64 * 1024):
                kept = rollup_meters(tmp.root)
                self.assertEqual(sum(r["reclaimed"] for r in kept), 0)
                self.assertEqual(meter.stat().st_size, full, "deleting rows does not shrink a file")

                _add_old_hits(meter, [1], days_old=90)  # something for the second run to fold
                shrunk = rollup_meters(tmp.root, vacuum=True)

            row = next(r for r in shrunk if r["meter"].endswith("studio-telephony/meter.db"))
            self.assertGreater(row["reclaimed"], full // 2)
            self.assertLess(meter.stat().st_size, full // 2)
            self.assertEqual(_heat(meter)[1], 20002)  # 1 real read + 20000 + 1, none lost

    def test_a_small_meter_is_not_vacuumed(self):
        with TmpRoot() as tmp:
            meter = _served_node(tmp, "alice", "wall-one")
            _add_old_hits(meter, [1, 2, 3], days_old=90, copies=50)
            rows = rollup_meters(tmp.root, vacuum=True)
            self.assertEqual(sum(r["reclaimed"] for r in rows), 0)

    def test_a_negative_window_is_refused(self):
        with TmpRoot() as tmp:
            _served_node(tmp, "alice", "wall-one")
            with self.assertRaises(UpkeepError):
                rollup_meters(tmp.root, -1)


class MeterRollupCliTests(unittest.TestCase):
    def test_the_command_reports_what_it_folded(self):
        with TmpRoot() as tmp:
            meter = _served_node(tmp, "mike-jones", "studio-telephony")
            _add_old_hits(meter, [1, 2, 3], days_old=90, copies=4)
            code, out, err = run(["--root", str(tmp.root), "meter-rollup"])
            self.assertEqual(code, EXIT_OK, err)
            self.assertIn("folded 12 read rows of 3 entries", out)
            self.assertIn("0 failed", out)
            self.assertEqual(_raw_rows(meter), 3)

    def test_a_meter_it_could_not_open_makes_the_run_exit_3(self):
        with TmpRoot() as tmp:
            _served_node(tmp, "alice", "wall-one")
            broken = tmp.root / "system" / "meter.db"
            broken.parent.mkdir(parents=True, exist_ok=True)
            broken.write_bytes(b"junk" * 500)
            code, out, err = run(["--root", str(tmp.root), "meter-rollup"])
            self.assertEqual(code, EXIT_PARTIAL)
            self.assertIn("system/meter.db: FAILED", err)
            self.assertIn("1 failed", out)

    def test_no_root_is_a_usage_error(self):
        saved = os.environ.pop("BOONYARDNN_DATA_ROOT", None)
        try:
            code, _out, err = run(["meter-rollup"])
        finally:
            if saved is not None:
                os.environ["BOONYARDNN_DATA_ROOT"] = saved
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("BOONYARDNN_DATA_ROOT", err)


# --------------------------------------------------------------------------
# Bundles of nodes that are gone
# --------------------------------------------------------------------------
def _bundle(folder: Path, age_days: float, *, suffix: str = ".zip.age", tag: str = "") -> Path:
    """A bundle file in ``folder`` whose mtime is ``age_days`` days ago."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{folder.name}_{int(age_days * 100):06d}{tag}{suffix}"
    path.write_bytes(b"ciphertext")
    stamp = time.time() - age_days * DAY
    os.utime(path, (stamp, stamp))
    return path


def _config(tmp: Path, keys: list[str]) -> Path:
    path = tmp / "backup-nodes.toml"
    rows = "\n".join(f"{k} = '/var/lib/x/{k}/journal.db'" for k in keys)
    path.write_text(f"[nodes]\n{rows}\n\n[backup]\nheartbeat_node = 'x'\n", encoding="utf-8")
    return path


class BundleRetireTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "backups"
        self.mirror = self.tmp / "mirror"
        self.root.mkdir()
        self.mirror.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_dead_nodes_old_bundles_go_and_its_young_one_waits(self):
        gone = self.root / "jacoboon__test-0"
        young = _bundle(gone, 1)
        old_a = _bundle(gone, 6.5)
        old_b = _bundle(gone, 94)
        config = _config(self.tmp, ["jacoboon__umbrella"])

        report = retire_bundles(config, [self.root])

        self.assertTrue(young.exists())
        self.assertFalse(old_a.exists())
        self.assertFalse(old_b.exists())
        self.assertTrue(gone.is_dir(), "a directory still holding a bundle stays")
        (row,) = report["retired"]
        self.assertEqual((row["deleted"], row["kept"], row["removed_dir"]), (2, 1, False))

    def test_the_directory_goes_once_it_is_empty_at_every_root(self):
        for base in (self.root, self.mirror):
            for age in (94, 95, 96):
                _bundle(base / "jacoboon__test-1", age)
        config = _config(self.tmp, ["jacoboon__umbrella"])

        report = retire_bundles(config, [self.root, self.mirror])

        self.assertFalse((self.root / "jacoboon__test-1").exists())
        self.assertFalse((self.mirror / "jacoboon__test-1").exists())
        self.assertEqual([r["removed_dir"] for r in report["retired"]], [True, True])
        self.assertEqual(sum(r["deleted"] for r in report["retired"]), 6)

    def test_a_live_nodes_directory_is_never_opened(self):
        live = self.root / "mike-jones__studio-telephony"
        ancient = _bundle(live, 400)
        stray = live / "something-else.txt"
        stray.write_text("not ours", encoding="utf-8")
        config = _config(self.tmp, ["mike-jones__studio-telephony"])

        report = retire_bundles(config, [self.root])

        self.assertTrue(ancient.exists())
        self.assertTrue(stray.exists())
        self.assertEqual(report["retired"], [])

    def test_a_file_that_is_not_a_bundle_is_left_and_keeps_the_directory(self):
        gone = self.root / "alice__wall-one"
        old = _bundle(gone, 30)
        notes = gone / "README.txt"
        notes.write_text("someone put this here", encoding="utf-8")
        other_nodes = gone / "bob__wall-two_000100.zip.age"
        other_nodes.write_bytes(b"x")
        os.utime(other_nodes, (time.time() - 30 * DAY,) * 2)
        config = _config(self.tmp, ["jacoboon__umbrella"])

        report = retire_bundles(config, [self.root])

        self.assertFalse(old.exists())
        self.assertTrue(notes.exists())
        self.assertTrue(other_nodes.exists(), "a bundle named for another node is not ours")
        self.assertTrue(gone.is_dir())
        (row,) = report["retired"]
        self.assertEqual((row["deleted"], row["foreign"], row["removed_dir"]), (1, 2, False))

    def test_plaintext_bundles_are_retired_too(self):
        gone = self.root / "alice__wall-one"
        plain = _bundle(gone, 30, suffix=".zip")
        retire_bundles(_config(self.tmp, ["jacoboon__umbrella"]), [self.root])
        self.assertFalse(plain.exists())
        self.assertFalse(gone.exists())

    def test_an_empty_live_set_is_refused_and_nothing_is_deleted(self):
        old = _bundle(self.root / "jacoboon__umbrella", 30)
        empty = self.tmp / "empty.toml"
        for text in ("", "[nodes]\n", "[backup]\nheartbeat_node = 'x'\n"):
            empty.write_text(text, encoding="utf-8")
            with self.assertRaises(UpkeepError):
                retire_bundles(empty, [self.root])
        self.assertTrue(old.exists())

    def test_a_missing_config_raises_and_nothing_is_deleted(self):
        old = _bundle(self.root / "jacoboon__test-0", 30)
        with self.assertRaises(OSError):
            retire_bundles(self.tmp / "nope.toml", [self.root])
        self.assertTrue(old.exists())

    def test_dry_run_reports_and_touches_nothing(self):
        gone = self.root / "jacoboon__test-0"
        files = [_bundle(gone, age) for age in (94, 95)]
        config = _config(self.tmp, ["jacoboon__umbrella"])

        report = retire_bundles(config, [self.root], dry_run=True)

        self.assertTrue(all(f.exists() for f in files))
        (row,) = report["retired"]
        self.assertEqual((row["deleted"], row["removed_dir"]), (2, True))
        self.assertTrue(report["dry_run"])

    def test_a_root_that_is_not_there_is_skipped_not_fatal(self):
        _bundle(self.root / "jacoboon__test-0", 94)
        config = _config(self.tmp, ["jacoboon__umbrella"])
        report = retire_bundles(config, [self.tmp / "no-such-root", self.root])
        self.assertEqual(len(report["skipped"]), 1)
        self.assertFalse((self.root / "jacoboon__test-0").exists())

    def test_a_symlinked_directory_is_not_followed(self):
        target = self.tmp / "elsewhere" / "jacoboon__test-0"
        precious = _bundle(target, 94)
        link = self.root / "jacoboon__test-0"
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("this platform will not make a symlink here")
        retire_bundles(_config(self.tmp, ["jacoboon__umbrella"]), [self.root])
        self.assertTrue(precious.exists())

    def test_within_days_below_one_is_refused(self):
        with self.assertRaises(UpkeepError):
            retire_bundles(_config(self.tmp, ["a__b"]), [self.root], 0)

    def test_the_promise_the_last_copy_is_gone_within_seven_days_of_removal(self):
        """Nightly at 03:00:06; the node's last bundle was written at 03:00:10 and the
        node removed that afternoon. Walk the nights and find the one it goes on."""
        night0 = datetime(2026, 12, 1, 3, 0, 6)
        gone = self.root / "alice__wall-one"
        gone.mkdir()
        bundles = []
        for back in range(7):  # the seven nightlies a live node keeps
            path = gone / f"alice__wall-one_{back}.zip.age"
            path.write_bytes(b"c")
            written = (night0 - timedelta(days=back) + timedelta(seconds=4)).timestamp()
            os.utime(path, (written, written))
            bundles.append(path)
        removed_at = night0 + timedelta(hours=12)
        config = _config(self.tmp, ["jacoboon__umbrella"])

        gone_on = None
        for night in range(1, 10):
            when = night0 + timedelta(days=night)
            retire_bundles(config, [self.root], now=when)
            if not gone.exists():
                gone_on = when
                break
            self.assertTrue(bundles[0].exists())

        self.assertIsNotNone(gone_on, "the last bundle never went")
        self.assertLessEqual(gone_on - removed_at, timedelta(days=BUNDLE_RETIRE_WITHIN_DAYS))
        self.assertGreater(gone_on - removed_at, timedelta(days=BUNDLE_RETIRE_WITHIN_DAYS - 2))


class BundleRetireCliTests(unittest.TestCase):
    def test_dry_run_then_the_real_run(self):
        import tempfile

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            root = tmp / "backups"
            for age in (94, 95):
                _bundle(root / "jacoboon__test-0", age)
            _bundle(root / "jacoboon__umbrella", 0.1)
            config = _config(tmp, ["jacoboon__umbrella"])
            argv = ["backup-retire", "--config", str(config), "--backups-root", str(root)]

            code, out, _ = run([*argv, "--dry-run"])
            self.assertEqual(code, EXIT_OK)
            self.assertIn("would delete 2", out)
            self.assertTrue((root / "jacoboon__test-0").is_dir())

            code, out, _ = run(argv)
            self.assertEqual(code, EXIT_OK)
            self.assertIn("jacoboon__test-0: deleted 2", out)
            self.assertIn("directory removed", out)
            self.assertFalse((root / "jacoboon__test-0").exists())
            self.assertTrue((root / "jacoboon__umbrella").is_dir())

            code, out, _ = run(argv)
            self.assertIn("no bundle directory belongs to a node that is gone", out)

    def test_an_empty_config_is_a_usage_error_not_a_purge(self):
        import tempfile

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            old = _bundle(tmp / "backups" / "jacoboon__umbrella", 30)
            empty = tmp / "empty.toml"
            empty.write_text("[nodes]\n", encoding="utf-8")
            code, _out, err = run(
                ["backup-retire", "--config", str(empty), "--backups-root", str(tmp / "backups")]
            )
            self.assertEqual(code, EXIT_USAGE)
            self.assertIn("Refusing to retire anything", err)
            self.assertTrue(old.exists())


class ThePageAndTheTimersAgreeTests(unittest.TestCase):
    """The privacy page prints the numbers the commands default to. One source."""

    def _default(self, command: str, flag: str) -> int:
        extra = ["--config", "x", "--backups-root", "y"] if command == "backup-retire" else []
        return getattr(build_parser().parse_args([command, *extra]), flag)

    def test_read_id_retention(self):
        page = " ".join(PRIVACY_HTML.split())
        self.assertIn(f"rolled up to counts after {HEAT_RETENTION_DAYS} days", page)
        self.assertEqual(self._default("meter-rollup", "older_than_days"), HEAT_RETENTION_DAYS)

    def test_removed_node_bundle_retirement(self):
        page = " ".join(PRIVACY_HTML.split())
        self.assertIn(f"the last copy rotates out within {BUNDLE_RETIRE_WITHIN_DAYS} days", page)
        self.assertEqual(self._default("backup-retire", "within_days"), BUNDLE_RETIRE_WITHIN_DAYS)

    def test_the_page_says_when_the_retention_changed(self):
        page = " ".join(PRIVACY_HTML.split())
        self.assertIn("where it was 180 before", page)
        self.assertNotIn("after 180 days", page)


if __name__ == "__main__":
    unittest.main()

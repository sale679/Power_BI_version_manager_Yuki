"""Tests of Report Manager actions on fake PBIP projects."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import report_manager as rm  # noqa: E402

# Never touch the queue file of the running app.
rm.QUEUE_FILE = Path(tempfile.mkdtemp()) / "pbi_queue.json"


def make_project(folder: Path, name: str, server: str = "dev") -> Path:
    """Create a minimal PBIP project in folder."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.pbip").write_text(
        json.dumps({"artifacts": [{"report": {"path": f"{name}.Report"}}]}),
        encoding="utf-8")
    report = folder / f"{name}.Report"
    (report / "definition").mkdir(parents=True)
    (report / "definition" / "report.json").write_text("{}", "utf-8")
    model = folder / f"{name}.SemanticModel" / "definition"
    model.mkdir(parents=True)
    (model / "expressions.tmdl").write_bytes(
        b"\xef\xbb\xbfexpression Server = \"" + server.encode()
        + b"\" meta [IsParameterQuery=true]\r\n")
    cache = folder / f"{name}.SemanticModel" / ".pbi"
    cache.mkdir()
    (cache / "cache.abf").write_bytes(b"data")
    return folder


class ReportManagerTest(unittest.TestCase):
    """End-to-end checks of the actions."""

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="rm_test_"))
        roots = {c: self.base / c for c in ("dev", "test", "prod")}
        for path in roots.values():
            path.mkdir()
        rm.REGISTRY_FILE = self.base / "registry.json"
        rm.apply_config({
            "server_param": "Server",
            "archive_root": str(self.base / "archive"),
            "archive_keep": 2,
            "envs": [
                {"code": "DEV", "title": "Dev", "root": str(roots["dev"]),
                 "server": "dev"},
                {"code": "TEST", "title": "Test",
                 "root": str(roots["test"]), "server": "dev"},
                {"code": "PROD", "title": "Prod",
                 "root": str(roots["prod"]), "server": "prodsrv",
                 "prod": True},
            ],
        })
        self.roots = roots
        make_project(roots["dev"] / "Sales" / "pbip", "Sales")
        rm.write_json(rm.REGISTRY_FILE, {"reports": [
            {"id": "sales", "name": "Sales",
             "instances": {"DEV": "Sales\\pbip"}}]})

    def tearDown(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)

    def instances(self) -> dict:
        return rm.build_state()["reports"][0]["instances"]

    def test_fix_version_renames_folder(self) -> None:
        res = rm.act_fix_version({"report": "sales", "env": "DEV",
                                  "version": "1.0"})
        self.assertEqual(res["version"], "1.0")
        inst = self.instances()["DEV"]
        self.assertEqual(inst["status"], "ok")
        self.assertTrue(inst["rel"].endswith("pbip Sales v1.0"))

    def _pages(self, active: str) -> Path:
        pages = (self.roots["dev"] / "Sales" / "pbip" / "Sales.Report"
                 / "definition" / "pages")
        pages.mkdir(parents=True, exist_ok=True)
        (pages / "pages.json").write_text(json.dumps(
            {"pageOrder": ["a", "b"], "activePageName": active},
            indent=2), encoding="utf-8")
        return pages / "pages.json"

    def test_hash_ignores_active_page(self) -> None:
        src = self.roots["dev"] / "Sales" / "pbip"
        self._pages("a")
        before, _ = rm.project_hash(src)
        self._pages("b")
        self.assertEqual(rm.project_hash(src)[0], before)
        pages = self._pages("b")
        pages.write_text(json.dumps(
            {"pageOrder": ["a", "b", "new"], "activePageName": "b"},
            indent=2), encoding="utf-8")
        self.assertNotEqual(rm.project_hash(src)[0], before)

    def test_hash_migration_keeps_status(self) -> None:
        src = self.roots["dev"] / "Sales" / "pbip"
        self._pages("a")
        reg = rm.load_registry()
        reg["versions"]["sales"] = [{
            "version": "1.0", "hash": rm.project_hash(src, algo=1)[0],
            "time": rm.now_iso(), "comment": ""}]
        rm.save_registry(reg)
        self.assertEqual(self.instances()["DEV"]["status"], "changed")
        reg = rm.load_registry()
        self.assertTrue(rm.migrate_hashes(reg))
        self.assertEqual(reg["hash_algo"], rm.HASH_ALGO)
        rm.save_registry(reg)
        self.assertEqual(self.instances()["DEV"]["status"], "ok")
        self._pages("b")
        self.assertEqual(self.instances()["DEV"]["status"], "ok")
        self.assertFalse(rm.migrate_hashes(rm.load_registry()))


    def test_hash_ignores_server_and_local_cache(self) -> None:
        src = self.roots["dev"] / "Sales" / "pbip"
        before, _ = rm.project_hash(src)
        rm.write_server(src, "other")
        (src / "Sales.SemanticModel" / ".pbi" / "cache.abf").write_bytes(
            b"changed")
        after, _ = rm.project_hash(src)
        self.assertEqual(before, after)
        self.assertEqual(rm.read_server(src), "other")
        raw = (src / "Sales.SemanticModel" / "definition"
               / "expressions.tmdl").read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", raw)

    def test_copy_sets_server_and_archives(self) -> None:
        rm.act_fix_version({"report": "sales", "env": "DEV",
                            "version": "1.0"})
        res = rm.act_copy({"report": "sales", "from": "DEV",
                           "targets": ["TEST", "PROD"]})
        self.assertTrue(all(r["ok"] for r in res["results"]))
        inst = self.instances()
        self.assertEqual(inst["PROD"]["server"], "prodsrv")
        self.assertEqual(inst["PROD"]["version"], "1.0")
        self.assertEqual(inst["TEST"]["server"], "dev")

        dev = rm.env_root("DEV") / inst["DEV"]["rel"]
        (dev / "Sales.Report" / "definition" / "report.json").write_text(
            '{"x": 1}', "utf-8")
        self.assertEqual(self.instances()["DEV"]["status"], "changed")
        rm.act_fix_version({"report": "sales", "env": "DEV",
                            "version": "1.1"})
        rm.act_copy({"report": "sales", "from": "DEV",
                     "targets": ["TEST"]})
        inst = self.instances()
        self.assertEqual(inst["TEST"]["version"], "1.1")
        self.assertEqual(inst["PROD"]["status"], "old")
        archived = list((self.base / "archive" / "sales" / "TEST").iterdir())
        self.assertEqual(len(archived), 1)

    def test_prod_backup_next_to_copy_keeps_five(self) -> None:
        dev = None
        for n in range(7):
            ver = f"1.{n}"
            if dev is not None:
                (dev / "Sales.Report" / "definition" / "report.json"
                 ).write_text('{"n": %d}' % n, "utf-8")
            rm.act_fix_version({"report": "sales", "env": "DEV",
                                "version": ver})
            dev = rm.env_root("DEV") / self.instances()["DEV"]["rel"]
            res = rm.act_copy({"report": "sales", "from": "DEV",
                               "targets": ["PROD"]})
            self.assertTrue(res["results"][0]["ok"])
            if n:
                self.assertIsNone(res["results"][0]["archived"])
                self.assertRegex(res["results"][0]["backup"],
                                 r"backup_\d{4}-\d{2}-\d{2}_pbip Sales "
                                 r"v1\.%d( \(\d+\))?$" % (n - 1))
        state = rm.build_state()
        self.assertEqual(state["reports"][0]["instances"]["PROD"]["version"],
                         "1.6")
        self.assertEqual(state["unassigned"], [])
        folder = self.roots["prod"] / "Sales"
        backups = sorted(rm.BACKUP_RE.match(p.name).group("base")
                         for p in folder.iterdir()
                         if rm.BACKUP_RE.match(p.name))
        self.assertEqual(len(backups), 5)
        # 6 replacements, 5 kept: FIFO dropped the oldest (v1.0)
        self.assertEqual(backups,
                         [f"pbip Sales v1.{n}" for n in range(1, 6)])
        self.assertFalse((self.base / "archive" / "sales" / "PROD").exists())

    def test_backup_names_both_conventions_skipped(self) -> None:
        for name in ("backup_2026-11-25_pbip", "backup_2026-11-26_guard",
                     "pbip Sales v1.0 backup 2026-11-29 (2)"):
            self.assertIsNotNone(rm.backup_match(name), name)
            make_project(self.roots["test"] / "Sales" / name, "Sales")
        self.assertNotIn("Sales\backup_2026-11-25_pbip",
                         rm.scan_env("TEST"))
        self.assertTrue(all("backup" not in rel
                            for rel in rm.scan_env("TEST")))
        self.assertIsNone(rm.backup_match("pbip Sales v1.0"))

    def test_duplicate_version_number_rejected(self) -> None:
        rm.act_fix_version({"report": "sales", "env": "DEV",
                            "version": "1.0"})
        dev = rm.env_root("DEV") / self.instances()["DEV"]["rel"]
        (dev / "Sales.pbip").write_text("{}", "utf-8")
        with self.assertRaises(rm.AppError) as ctx:
            rm.act_fix_version({"report": "sales", "env": "DEV",
                                "version": "1.0"})
        self.assertEqual(ctx.exception.code, "version_exists")

    def test_copy_requires_version(self) -> None:
        with self.assertRaises(rm.AppError) as ctx:
            rm.act_copy({"report": "sales", "from": "DEV",
                         "targets": ["TEST"]})
        self.assertEqual(ctx.exception.code, "source_not_versioned")

    def test_nonstandard_folder_gets_subfolder(self) -> None:
        make_project(self.roots["test"] / "Sales", "Sales")
        reg = rm.load_registry()
        reg["reports"][0]["instances"]["TEST"] = "Sales"
        rm.save_registry(reg)
        rm.act_fix_version({"report": "sales", "env": "TEST",
                            "version": "1.0"})
        rel = self.instances()["TEST"]["rel"]
        self.assertEqual(Path(rel).parent.name, "Sales")
        self.assertTrue(Path(rel).name.startswith("pbip Sales v1.0"))

    def test_autolink_groups_by_pbip_name(self) -> None:
        make_project(self.roots["test"] / "S" / "pbip", "Sales")
        make_project(self.roots["prod"] / "Other", "Finance")
        res = rm.act_autolink({})
        self.assertEqual(res["linked"], 2)
        reps = {r["name"]: r for r in rm.load_registry()["reports"]}
        self.assertIn("TEST", reps["Sales"]["instances"])
        self.assertIn("PROD", reps["Finance"]["instances"])

    def test_validate_config(self) -> None:
        with self.assertRaises(rm.AppError):
            rm.validate_config({"envs": []})
        with self.assertRaises(rm.AppError):
            rm.validate_config({"envs": [{"code": "a b", "title": "x"}]})
        cfg = rm.validate_config({"envs": [
            {"code": "prod", "title": "P", "kind": "network",
             "host": "srv.lan", "share": "Reports"}]})
        self.assertEqual(cfg["envs"][0]["root"], "\\\\srv.lan\\Reports")
        self.assertEqual(cfg["envs"][0]["code"], "PROD")
        env = [{"code": "DEV", "title": "D"}]
        with self.assertRaises(rm.AppError):
            rm.validate_config({"envs": env, "repo_url": "javascript:x"})
        cfg = rm.validate_config({"envs": env,
                                  "repo_url": "http://git.lan/u/r"})
        self.assertEqual(cfg["repo_url"], "http://git.lan/u/r")

    def test_dwh_password_hidden_and_kept(self) -> None:
        rm.CONFIG_FILE = self.base / "config.json"
        cfg = dict(rm.CONFIG, dwh=[{"title": "DWH", "server": "srv",
                                    "database": "db", "user": "etl",
                                    "password": "secret"}])
        rm.apply_config(cfg)
        public = rm.act_get_config({})["config"]["dwh"][0]
        self.assertEqual(public["password"], "")
        self.assertTrue(public["has_password"])
        sent = dict(rm.CONFIG, dwh=[dict(public)])
        rm.act_save_config({"config": sent})
        self.assertEqual(rm.CONFIG["dwh"][0]["password"], "secret")
        with self.assertRaises(rm.AppError):
            rm.normalize_dwh({"server": "s", "stale_hours": "x"})

    def test_diff_schemas(self) -> None:
        ref = {
            "core.a": {"type": "table", "cols": ["id int", "x decimal(18,6)"],
                       "def": None},
            "mart.v": {"type": "view", "cols": ["id int"], "def": "AA"},
            "mart.new": {"type": "view", "cols": ["id int"], "def": "BB"},
        }
        other = {
            "core.a": {"type": "table", "cols": ["id bigint"], "def": None},
            "mart.v": {"type": "view", "cols": ["id int"], "def": "CC"},
            "mart.old": {"type": "view", "cols": ["id int"], "def": "DD"},
        }
        d = rm.diff_schemas(ref, other)
        self.assertEqual([x["name"] for x in d["only_ref"]], ["mart.new"])
        self.assertEqual([x["name"] for x in d["only_other"]], ["mart.old"])
        self.assertEqual(d["columns"][0]["added"], ["x decimal(18,6)"])
        self.assertEqual(d["columns"][0]["changed"], ["id: bigint → int"])
        self.assertEqual(d["definitions"], ["mart.v"])
        self.assertEqual(d["total"], 4)

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_git_compare(self) -> None:
        repo = self.base / "repo"
        repo.mkdir()

        def git(*args: str) -> str:
            return rm._git(str(repo), "-c", "user.name=t",
                           "-c", "user.email=t@t", *args)

        rm._git(str(repo), "init", "-q")
        (repo / "f.txt").write_text("1", "utf-8")
        git("add", "f.txt")
        git("commit", "-q", "-m", "one")
        first = git("rev-parse", "HEAD")
        (repo / "f.txt").write_text("2", "utf-8")
        git("commit", "-q", "-am", "two")
        info = rm.git_info(str(repo))
        self.assertTrue(info["ok"])
        self.assertEqual(info["subject"], "two")
        rel = rm.compare_commits(str(repo), info["sha"], first)
        self.assertEqual(rel["relation"], "behind")
        self.assertEqual(rel["behind"], 1)
        self.assertEqual(
            rm.compare_commits(str(repo), info["sha"], "f" * 40)["relation"],
            "unknown")

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_code_sync_flow(self) -> None:
        origin, dev, prod = (self.base / n
                             for n in ("g_origin", "g_dev", "g_prod"))
        ident = ("-c", "user.name=t", "-c", "user.email=t@t")
        rm._git(str(self.base), "init", "-q", "--bare", "-b", "main",
                str(origin))
        rm._git(str(self.base), "clone", "-q", str(origin), str(dev))
        (dev / "a.txt").write_text("1", "utf-8")
        rm._git(str(dev), *ident, "add", "a.txt")
        rm._git(str(dev), *ident, "commit", "-q", "-m", "init")
        rm._git(str(dev), "push", "-q", "-u", "origin", "HEAD:main")
        rm._git(str(self.base), "clone", "-q", str(origin), str(prod))
        for repo in (dev, prod):
            rm._git(str(repo), "config", "user.name", "t")
            rm._git(str(repo), "config", "user.email", "t@t")
        rm.CONFIG_FILE = self.base / "config.json"
        rm.apply_config(dict(rm.CONFIG, dwh=[
            {"title": "dev", "server": "s", "database": "d",
             "code_path": str(dev)},
            {"title": "prod", "server": "s", "database": "d",
             "code_path": str(prod)}]))

        (dev / "a.txt").write_text("2", "utf-8")
        (dev / "new.txt").write_text("x", "utf-8")
        st = rm.act_code_status({})
        paths = {c["path"]: c["untracked"] for c in st["ref"]["changes"]}
        self.assertEqual(paths, {"a.txt": False, "new.txt": True})
        self.assertEqual(st["targets"][0]["compare"]["relation"], "same")

        with self.assertRaises(rm.AppError) as ctx:
            rm.act_code_commit_push({"files": ["a.txt"], "message": ""})
        self.assertEqual(ctx.exception.code, "code_no_message")
        res = rm.act_code_commit_push({"files": ["a.txt"],
                                       "message": "change a"})
        self.assertTrue(res["sha"])
        st = rm.act_code_status({})
        self.assertEqual([c["path"] for c in st["ref"]["changes"]],
                         ["new.txt"])  # untracked file not committed
        target = st["targets"][0]
        self.assertEqual(target["compare"]["relation"], "behind")
        self.assertTrue(target["ref_on_branch"])

        (prod / "a.txt").write_text("local edit", "utf-8")
        with self.assertRaises(rm.AppError) as ctx:
            rm.act_code_pull({"index": 1})
        self.assertEqual(ctx.exception.code, "code_target_dirty")
        rm._git(str(prod), "checkout", "--", "a.txt")
        res = rm.act_code_pull({"index": 1})
        self.assertEqual(res["new"], rm.git_info(str(dev))["sha"])
        self.assertEqual(rm.act_code_status({})["targets"][0]["compare"]
                         ["relation"], "same")

        rm._git(str(dev), "checkout", "-q", "-b", "feature")
        (dev / "a.txt").write_text("3", "utf-8")
        rm.act_code_commit_push({"files": ["a.txt"], "message": "feat"})
        target = rm.act_code_status({})["targets"][0]
        self.assertFalse(target["ref_on_branch"])  # not merged into main

    def test_unconfigured_env_is_skipped(self) -> None:
        rm.apply_config({"envs": [{"code": "DEV", "title": "Dev",
                                   "root": ""}]})
        state = rm.build_state()
        self.assertFalse(state["envs"][0]["configured"])
        self.assertEqual(state["reports"][0]["instances"], {})

    def _two_copies(self) -> None:
        """Sales in DEV and TEST, with a leftover file next to TEST."""
        rm.act_fix_version({"report": "sales", "env": "DEV",
                            "version": "1.0"})
        rm.act_copy({"report": "sales", "from": "DEV",
                     "targets": ["TEST"]})
        (self.roots["test"] / "Sales" / "notes.txt").write_text("x", "utf-8")

    def test_archive_and_restore(self) -> None:
        rm.REPORTS_ARCHIVE_ROOT = self.base / "reports_archive"
        self._two_copies()
        before = dict(rm.load_registry()["reports"][0]["instances"])
        res = rm.act_archive_report({"report": "sales", "comment": "old"})
        self.assertEqual(res["moved"], 2)
        state = rm.build_state()
        self.assertEqual(state["reports"], [])
        self.assertEqual(state["unassigned"], [])
        self.assertEqual(len(state["archived"]), 1)
        self.assertFalse((self.roots["dev"] / "Sales").exists())
        self.assertTrue((self.roots["test"] / "Sales" / "notes.txt").exists())
        self.assertTrue(all(i["exists"] for i in state["archived"][0]
                            ["items"]))

        rm.act_restore_report({"report": "sales"})
        reg = rm.load_registry()
        self.assertEqual(reg["reports"][0]["instances"], before)
        self.assertNotIn("archived", reg["reports"][0])
        self.assertEqual(self.instances()["DEV"]["status"], "ok")
        self.assertEqual(list((self.base / "reports_archive").iterdir()), [])

    def test_remove_needs_word_and_deletes_everywhere(self) -> None:
        self._two_copies()
        with self.assertRaises(rm.AppError) as ctx:
            rm.act_remove_report({"report": "sales", "confirm": "да"})
        self.assertEqual(ctx.exception.code, "confirm_word")
        self.assertTrue((self.roots["dev"] / "Sales").exists())

        res = rm.act_remove_report({"report": "sales",
                                    "confirm": "удалить"})
        self.assertEqual(len(res["removed"]), 2)
        self.assertFalse((self.roots["dev"] / "Sales").exists())
        # Folder with other files is kept, only the project is gone.
        self.assertEqual([p.name for p in
                          (self.roots["test"] / "Sales").iterdir()],
                         ["notes.txt"])
        reg = rm.load_registry()
        self.assertEqual(reg["reports"], [])
        self.assertNotIn("sales", reg["versions"])

    def test_remove_from_archive(self) -> None:
        rm.REPORTS_ARCHIVE_ROOT = self.base / "reports_archive"
        self._two_copies()
        rm.act_archive_report({"report": "sales"})
        rm.act_remove_report({"report": "sales", "confirm": "Удалить"})
        self.assertEqual(list((self.base / "reports_archive").iterdir()), [])
        self.assertEqual(rm.build_state()["archived"], [])


class RemoteOpenAndNightlyTest(unittest.TestCase):
    """Desktop open on the env server; nightly run arguments."""

    def setUp(self) -> None:
        rm.apply_config({"envs": [
            {"code": "DEV", "title": "Dev", "kind": "network",
             "host": "YK-10", "share": "E$\\Up\\1_Dev",
             "server_path": "E:\\Up\\1_Dev"}]})
        rm._REMOTE_OPEN.clear()

    def tearDown(self) -> None:
        rm._REMOTE_OPEN.clear()
        rm._NIGHTLY.clear()

    def test_remote_open_maps_unc_to_server_path(self) -> None:
        folder = Path("\\\\YK-10\\E$\\Up\\1_Dev\\Sales\\pbip")
        self.assertFalse(rm._remote_open(folder))
        rm._REMOTE_OPEN["yk-10"] = [
            '"c:\\pbi\\pbidesktop.exe" "e:\\up\\1_dev\\sales\\pbip\\s.pbip"']
        self.assertTrue(rm._remote_open(folder))
        self.assertEqual(rm.open_status(folder, "s.pbip"), "yes")
        other = Path("\\\\YK-10\\E$\\Up\\1_Dev\\Sales\\pbip old")
        self.assertFalse(rm._remote_open(other))

    def test_nightly_run_validates_steps(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="rm_nightly_"))
        try:
            script = base / "rerun.py"
            script.write_text("", encoding="utf-8")
            rm.CONFIG["nightly"] = {"script": str(script)}
            with self.assertRaises(rm.AppError) as err:
                rm.act_nightly_run({"mode": "only", "steps": ["x; rm"]})
            self.assertEqual(err.exception.code, "nightly_no_steps")
            with self.assertRaises(rm.AppError):
                rm.act_nightly_run({"mode": "bogus"})
        finally:
            shutil.rmtree(base, ignore_errors=True)


class OldItemsTest(unittest.TestCase):
    """The «old» rule of the connections window (tab «Старые»)."""

    @staticmethod
    def ago(days: int) -> str:
        from datetime import datetime, timedelta, timezone
        return (datetime.now(timezone.utc) - timedelta(days=days)) \
            .strftime("%Y-%m-%dT%H:%M:%SZ")

    def item(self, mid, kind="model", ok=None, first=None, n=1,
             status="Failed", read_by=(), refreshable=True):
        last = {"status": status, "start": first or ok, "end": first or ok}
        m = {"id": mid, "kind": kind, "refreshable": refreshable,
             "history": {"last": last, "last_ok": ok, "first": first,
                         "n": n}}
        if kind == "dataflow":
            m["read_by"] = None if read_by is None else list(read_by)
        return m

    def test_rule(self):
        data = {"models": [
            self.item("fresh", ok=self.ago(3), status="Completed"),
            self.item("stale", ok=self.ago(90), status="Completed"),
            dict(self.item("never", first=None), created=self.ago(90)),
            # never refreshed, published recently
            dict(self.item("new_model", first=None), created=self.ago(3)),
            # never refreshed, date of creation not known
            self.item("never_unknown", first=None),
            # history not read in this scan (API error)
            {"id": "no_history", "kind": "model", "refreshable": True,
             "history": None, "errors": [{"code": "pbi_http"}]},
            self.item("live_query", first=None, refreshable=False),
            self.item("running", first=self.ago(200), status="Unknown"),
            # old dataflow, but a live model reads it
            self.item("df_read", "dataflow", ok=self.ago(100),
                      read_by=["fresh"]),
            # failing in all 10 tries for 20 days, nobody alive reads it
            self.item("df_dead", "dataflow", first=self.ago(20), n=10,
                      read_by=["stale"]),
            # 10 failed tries, but only 2 days of them - too early
            self.item("df_fresh_fail", "dataflow", first=self.ago(2),
                      n=10, read_by=[]),
            # readers not known (API error): never old
            self.item("df_unknown", "dataflow", ok=self.ago(100),
                      read_by=None),
            # another dataflow reads it
            self.item("df_linked", "dataflow", ok=self.ago(100),
                      read_by=["df_new"]),
            # failing recently, a live model reads it
            self.item("df_fail_read", "dataflow", first=self.ago(9), n=10,
                      read_by=["fresh"]),
            # failing, few tries known - too early to say
            self.item("df_new", "dataflow", first=self.ago(2), n=3),
        ]}
        self.assertEqual(rm.old_ids(data),
                         {"stale", "never", "df_dead"})

    def test_history_kept_when_not_read(self):
        prev = {"models": [{"id": "a", "first_seen": "2026-01-01T00:00:00Z",
                            "history": {"last_ok": "2026-11-30T00:00:00Z",
                                        "first": "2026-11-01T00:00:00Z",
                                        "n": 5}}]}
        out = {"date": "2026-12-03T00:00:00Z", "models": [
            {"id": "a", "history": None, "errors": [{"code": "pbi_http"}]},
            {"id": "b", "history": None, "errors": []}]}
        base = Path(tempfile.mkdtemp())
        saved = rm.INVENTORY_FILE
        try:
            rm.INVENTORY_FILE = base / "inv.json"
            rm.write_json(rm.INVENTORY_FILE, prev)
            rm._keep_known_history(out)
        finally:
            rm.INVENTORY_FILE = saved
            shutil.rmtree(base, ignore_errors=True)
        a, b = out["models"]
        self.assertEqual(a["history"]["last_ok"], "2026-11-30T00:00:00Z")
        self.assertEqual(a["first_seen"], "2026-01-01T00:00:00Z")
        self.assertEqual(b["first_seen"], "2026-12-03T00:00:00Z")


class QueueClaimTest(unittest.TestCase):
    """A queued refresh is started once: by the queue or by «▶ сейчас»."""

    def setUp(self):
        rm.REFRESH_QUEUE[:] = ["a"]
        rm._RUNNING.clear()

    def tearDown(self):
        rm.REFRESH_QUEUE.clear()
        rm._RUNNING.clear()

    def test_claim_once(self):
        with rm._QUEUE_LOCK:
            self.assertTrue(rm._claim("a"))
            self.assertFalse(rm._claim("a"))
        self.assertEqual(rm.REFRESH_QUEUE, [])
        self.assertIn("a", rm._RUNNING)

    def test_failed_start_lets_go(self):
        with rm._QUEUE_LOCK:
            rm._claim("a")

        class Boom:
            def refresh_item(self, *a):
                raise rm.pbi.PbiError("pbi_http", status=400)
        saved = rm.FAB
        rm.FAB = Boom()
        try:
            with self.assertRaises(rm.pbi.PbiError):
                rm._start_refresh({"id": "a", "name": "a", "kind": "model",
                                   "workspace_id": "w"})
        finally:
            rm.FAB = saved
        self.assertNotIn("a", rm._RUNNING)


class DeleteItemsTest(unittest.TestCase):
    """Delete buttons take only items of «Старые» / «Тест и без
    расписания»."""

    def test_rule(self):
        ago = OldItemsTest.ago
        ok = {"last": {"status": "Completed"}, "last_ok": ago(1), "n": 3}
        data = {"models": [
            {"id": "live", "kind": "dataflow", "refreshable": True,
             "workspace": "Technical", "read_by": [], "history": ok},
            {"id": "prod", "kind": "model", "refreshable": True,
             "workspace": "Yuki BI", "history": ok,
             "schedule": {"enabled": True}},
            {"id": "test", "kind": "model", "refreshable": True,
             "workspace": "Test", "history": ok},
            {"id": "ondemand", "kind": "model", "refreshable": True,
             "workspace": "Yuki E-com", "history": ok,
             "schedule": {"enabled": False}}]}
        by_id = {m["id"]: m for m in data["models"]}
        for mid in ("live", "prod", "nope"):
            with self.assertRaises(rm.AppError) as cm:
                rm._deletable(data, by_id, [mid])
            self.assertEqual(cm.exception.code, "del_not_aside")
        got = rm._deletable(data, by_id, ["test", "ondemand"])
        self.assertEqual([m["id"] for m in got], ["test", "ondemand"])


class WatchRefreshTest(unittest.TestCase):
    """The watcher waits for OUR refresh, not the previous one."""

    def setUp(self):
        rm._RUNNING.clear()
        rm._WATCH_GEN.clear()

    def run_watch(self, histories, since):
        from unittest import mock
        calls = iter(histories)

        class Fab:
            def item_history(self, *a):
                return next(calls)
        saved, saved_upd = rm.FAB, rm._update_inventory_model
        got = []
        rm.FAB = Fab()
        rm._update_inventory_model = lambda k, **f: got.append(f["history"])
        try:
            with mock.patch.object(rm.time, "sleep"),                     mock.patch.object(rm, "_notify_safe"):
                rm._watch_refresh({"id": "a", "name": "a", "kind": "model",
                                   "workspace_id": "w"}, since)
        finally:
            rm.FAB, rm._update_inventory_model = saved, saved_upd
        return got

    def test_skips_previous_refresh(self):
        old = {"last": {"status": "Failed", "start": "2026-12-03T10:00:00Z"}}
        run = {"last": {"status": "Unknown", "start": "2026-12-03T12:00:05Z"}}
        new = {"last": {"status": "Completed",
                        "start": "2026-12-03T12:00:05Z"}}
        got = self.run_watch([old, run, new], "2026-12-03T12:00:00+00:00")
        self.assertEqual(got, [new])
        self.assertNotIn("a", rm._RUNNING)

    def test_retired_watcher_leaves_running_alone(self):
        from unittest import mock

        def hist(*a):
            # A newer start of the same item while this one polls.
            rm._WATCH_GEN["a"] = 99
            rm._RUNNING.add("a")
            return {"last": {"status": "Completed",
                             "start": "2026-12-03T12:00:05Z"}}

        class Fab:
            item_history = staticmethod(hist)
        saved = rm.FAB
        rm.FAB = Fab()
        try:
            with mock.patch.object(rm.time, "sleep"):
                rm._watch_refresh({"id": "a", "name": "a", "kind": "model",
                                   "workspace_id": "w"})
        finally:
            rm.FAB = saved
        self.assertIn("a", rm._RUNNING)


class QueueFileTest(unittest.TestCase):
    """The queue survives a restart."""

    def test_round_trip(self):
        base = Path(tempfile.mkdtemp())
        saved = rm.QUEUE_FILE
        try:
            rm.QUEUE_FILE = base / "q.json"
            with rm._QUEUE_LOCK:
                rm.REFRESH_QUEUE[:] = ["x", "y"]
                rm.QUEUE_PAUSED["on"] = True
                rm._save_queue()
                rm.REFRESH_QUEUE.clear()
                rm.QUEUE_PAUSED["on"] = False
            rm._load_queue()
            self.assertEqual(rm.REFRESH_QUEUE, ["x", "y"])
            self.assertTrue(rm.QUEUE_PAUSED["on"])
        finally:
            rm.QUEUE_FILE = saved
            rm.REFRESH_QUEUE.clear()
            rm.QUEUE_PAUSED["on"] = False
            shutil.rmtree(base, ignore_errors=True)


class CredRejectedTest(unittest.TestCase):
    def test_codes(self):
        self.assertTrue(rm.cred_rejected({"error_code": rm.CRED_ERROR}))
        self.assertTrue(rm.cred_rejected(
            {"error_code": "DM_GWPipeline_Gateway_DataSourceAccessError",
             "message": "Login failed for user 'x'"}))
        self.assertFalse(rm.cred_rejected(
            {"error_code": "DM_GWPipeline_Client_GatewayUnreachable",
             "message": "The gateway is unreachable"}))


class StateSpeedTest(unittest.TestCase):
    """Page requests share one state build; a cleared hash is not put back
    by a refresh that started before the clear."""

    def test_shared_state_single_flight(self):
        import threading
        import time
        calls = []
        orig = rm.build_state

        def slow():
            calls.append(1)
            time.sleep(1.0)
            return {"n": len(calls)}
        rm.build_state = slow
        rm._STATE_LAST.update(started=0.0, state=None)
        try:
            out = []
            ts = [threading.Thread(target=lambda: out.append(rm.shared_state()))
                  for _ in range(6)]
            for t in ts:
                t.start()
                time.sleep(0.02)
            for t in ts:
                t.join()
        finally:
            rm.build_state = orig
            rm._STATE_LAST.update(started=0.0, state=None)
        self.assertEqual(len(out), 6)
        self.assertLessEqual(len(calls), 2)

    def test_refresh_after_clear_is_dropped(self):
        root = Path(tempfile.mkdtemp())
        orig = rm.project_hash

        def hashing(path, algo=rm.HASH_ALGO):
            rm.clear_hash_cache()   # an action ran meanwhile
            return "x" * 64, 0.0
        rm.project_hash = hashing
        try:
            rm._read_project_info(root)
        finally:
            rm.project_hash = orig
            shutil.rmtree(root, ignore_errors=True)
        self.assertNotIn(str(root).lower(), rm._HASH_CACHE)


if __name__ == "__main__":
    unittest.main()


class ProdRefreshCheckTest(unittest.TestCase):
    """Checks before a refresh of a production model."""

    def run_checks(self, status_exc=None, hist=None, window=None,
                   sources=None):
        from unittest import mock
        import pbi_service as pbi

        class Fab:
            def item_history(self, *a):
                return hist or {"last": {"status": "Completed",
                                         "end": "2026-12-11T06:00:00Z"},
                                "n24": 2}

            def item_sources(self, *a):
                return sources if sources is not None else [
                    {"type": "Sql", "path": "yk-11;user",
                     "datasource_id": "d1", "gateway_id": "g1"}]

            def datasource_status(self, gid, dsid):
                if status_exc:
                    raise pbi.PbiError("pbi_http", **status_exc)

        class Auth:
            def token(self, *a):
                return "t"
        m = {"id": "m1", "name": "M", "kind": "model", "workspace": "W",
             "workspace_id": "w", "refreshable": True, "history": {}}
        saved = rm.FAB, rm.AUTH
        rm.FAB, rm.AUTH = Fab(), Auth()
        rm._RUNNING.clear()
        try:
            with mock.patch.object(rm, "inventory_data",
                                   return_value={"gateways": {"g1": "BI"},
                                                 "connections": [],
                                                 "models": []}), \
                    mock.patch.object(rm, "_restore_window_end",
                                      return_value=window):
                return rm._prod_checks(m)
        finally:
            rm.FAB, rm.AUTH = saved

    def levels(self, checks):
        return [c["level"] for c in checks]

    def test_all_fine(self):
        checks = self.run_checks()
        self.assertEqual(rm._blocking(checks), ([], False))

    def test_wrong_password_blocks(self):
        checks = self.run_checks(status_exc={
            "status": 400,
            "error_code": "DM_GWPipeline_Gateway_InvalidConnectionCredentials"})
        errs, queue_ok = rm._blocking(checks)
        self.assertEqual(len(errs), 1)
        self.assertIn("логин", errs[0]["text"])
        self.assertFalse(queue_ok)

    def test_running_blocks(self):
        checks = self.run_checks(hist={"last": {"status": "Unknown",
                                                "start": "2026-12-11T06:00Z"}})
        self.assertIn("уже обновляется",
                      " ".join(c["text"] for c in rm._blocking(checks)[0]))

    def test_restore_window_allows_queue(self):
        errs, queue_ok = rm._blocking(self.run_checks(window="13:30"))
        self.assertEqual(len(errs), 1)
        self.assertTrue(queue_ok)

    def test_daily_limit(self):
        checks = self.run_checks(hist={"last": {"status": "Completed"},
                                       "n24": 8})
        self.assertTrue(rm._blocking(checks)[0])

    def test_unbound_sql_source(self):
        checks = self.run_checks(sources=[{"type": "Sql", "path": "x;y",
                                           "datasource_id": "",
                                           "gateway_id": ""}])
        self.assertIn("шлюзу", rm._blocking(checks)[0][0]["text"])

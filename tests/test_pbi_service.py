"""Publishing to Power BI Service against a fake Fabric API (no network)."""

import json
import shutil
import sys
import tempfile
import time
import unittest
from datetime import timedelta
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pbi_service as pbi  # noqa: E402
import report_manager as rm  # noqa: E402
from test_report_manager import make_project  # noqa: E402


class FakeFabric:
    """Workspace in memory; stores definitions like the service would.

    Files come back re-formatted (indent, CRLF, .platform added) to prove
    that the comparison is by content, not by bytes.
    """

    def __init__(self) -> None:
        self.items_by_id: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.refreshed: list[str] = []

    SPACES = {"ws-1": "BI Test", "ws-2": "Sales", "ws-3": "Yuki"}

    def workspaces(self) -> list[dict]:
        return [{"id": k, "displayName": v} for k, v in self.SPACES.items()]

    def resolve_workspace(self, name: str) -> tuple[str, str]:
        for k, v in self.SPACES.items():
            if name in (k, v):
                return k, v
        raise pbi.PbiError("pbi_workspace_not_found", workspace=name)

    def items(self, ws: str, kind: str) -> list[dict]:
        return [{"id": i, "displayName": it["name"]}
                for i, it in self.items_by_id.items()
                if it["kind"] == kind and it["ws"] == ws]

    def _store(self, parts: dict) -> dict:
        out = {}
        for path, data in parts.items():
            if path.endswith(".json"):
                data = json.dumps(json.loads(data.decode("utf-8-sig")),
                                  indent=4).encode()
            elif path.endswith(".tmdl"):
                data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            out[path] = data
        out[".platform"] = b"{}"
        return out

    def create(self, ws: str, kind: str, name: str, parts: dict) -> str:
        item = str(uuid.uuid4())
        self.items_by_id[item] = {"kind": kind, "name": name, "ws": ws,
                                  "parts": self._store(parts)}
        self.calls.append(("create", kind))
        return item

    def update_definition(self, ws: str, kind: str, item: str,
                          parts: dict, allow_purge: bool = False) -> None:
        self.items_by_id[item]["parts"] = self._store(parts)
        self.calls.append(("update", kind, allow_purge))

    def get_definition(self, ws: str, kind: str, item: str) -> dict:
        return dict(self.items_by_id[item]["parts"])

    def refresh(self, ws: str, model: str) -> None:
        self.refreshed.append(model)

    def last_refresh(self, ws: str, model: str) -> dict:
        return {"status": "Completed", "end": "2026-11-29T10:00:00Z"}


class FakeAuth:
    def token(self, audience: str = "fabric") -> str:
        return "t"

    def status(self) -> dict:
        return {"configured": True, "signed_in": True, "user": "u@x",
                "pending": None, "error": None}


class PbiServiceTest(unittest.TestCase):
    """Link, publish, verify and compare versions."""

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="rm_pbi_"))
        self.roots = {c: self.base / c for c in ("dev", "prod")}
        for path in self.roots.values():
            path.mkdir()
        rm.REGISTRY_FILE = self.base / "registry.json"
        rm.apply_config({
            "server_param": "Server",
            "archive_root": str(self.base / "archive"),
            "envs": [
                {"code": "DEV", "title": "Dev",
                 "root": str(self.roots["dev"]), "server": "dev",
                 "pbi_workspace": "BI Test"},
                {"code": "PROD", "title": "Prod",
                 "root": str(self.roots["prod"]), "server": "prodsrv",
                 "prod": True, "pbi_workspace": "BI"},
            ],
        })
        make_project(self.roots["dev"] / "Sales" / "pbip", "Sales")
        rm.write_json(rm.REGISTRY_FILE, {"reports": [
            {"id": "sales", "name": "Sales",
             "instances": {"DEV": "Sales\\pbip"}}]})
        rm.act_fix_version({"report": "sales", "env": "DEV",
                            "version": "1.0"})
        self.fab = FakeFabric()
        self._orig = (rm.FAB, rm.AUTH)
        rm.FAB, rm.AUTH = self.fab, FakeAuth()
        rm.JOBS.clear()

    def tearDown(self) -> None:
        rm.FAB, rm.AUTH = self._orig
        shutil.rmtree(self.base, ignore_errors=True)

    def wait(self, res: dict) -> dict:
        for _ in range(200):
            job = rm.act_pbi_job({"job": res["job"]})
            if job["status"] != "running":
                return job
            time.sleep(0.02)
        self.fail("job did not finish")

    def svc(self, env: str = "DEV") -> dict:
        return rm.build_state()["reports"][0]["service"][env]

    def publish(self, env: str = "DEV", **extra: object) -> dict:
        body = {"tasks": [{"report": "sales", "env": env}], **extra}
        return self.wait(rm.act_pbi_publish(body))

    def test_new_report_created_and_verified(self) -> None:
        rm.act_pbi_link({"report": "sales", "env": "DEV", "name": "Sales"})
        job = self.publish(refresh=True)
        self.assertEqual(job["status"], "done", job)
        item = job["items"][0]
        self.assertEqual(item["version"], "1.0")
        self.assertTrue(item["verify"]["same"])
        self.assertEqual(self.fab.calls[0], ("create", "SemanticModel"))
        # Refresh goes through the queue (one at a time, restore windows).
        self.assertEqual(item.get("refresh"), "queued")
        self.assertEqual(len(rm.REFRESH_QUEUE), 1)
        rm.REFRESH_QUEUE.clear()
        rm._QUEUE_EXTRA.clear()
        svc = self.svc()
        self.assertTrue(svc["linked"])
        self.assertTrue(svc["local_same"])
        self.assertEqual(svc["check"]["version"], "1.0")
        self.assertEqual(svc["check"]["server"], "dev")
        # The report is bound to the model by id, not by folder path.
        rep = self.fab.items_by_id[svc["report_id"]]["parts"]
        self.assertIn(b"semanticmodelid=", rep["definition.pbir"])
        self.assertNotIn(".pbi/cache.abf",
                         json.dumps(list(rep)))

    def test_update_keeps_ids_and_detects_old_version(self) -> None:
        rm.act_pbi_link({"report": "sales", "env": "DEV", "name": "Sales"})
        self.publish()
        ids = (self.svc()["report_id"], self.svc()["check"]["hash"])
        src = self.roots["dev"] / "Sales" / "pbip Sales v1.0"
        (src / "Sales.Report" / "definition" / "report.json").write_text(
            '{"x": 1}', "utf-8")
        rm.act_fix_version({"report": "sales", "env": "DEV",
                            "version": "1.1"})
        self.wait(rm.act_pbi_check({"env": "DEV"}))
        svc = self.svc()
        self.assertFalse(svc["local_same"])
        # The 1.0 folder is gone; the own publication record names it.
        self.assertEqual(svc["check"]["version"], "1.0")
        self.assertEqual(svc["check"]["diff"]["differ"],
                         ["report/definition/report.json"])
        job = self.publish()
        self.assertEqual(job["status"], "done", job)
        svc = self.svc()
        self.assertEqual(svc["report_id"], ids[0])
        self.assertNotEqual(svc["check"]["hash"], ids[1])
        self.assertTrue(svc["local_same"])
        self.assertIn(("update", "Report", False), self.fab.calls)

    def test_link_to_existing_items(self) -> None:
        model = self.fab.create("ws-1", "SemanticModel", "Sales", {})
        report = self.fab.create("ws-1", "Report", "Sales", {})
        found = rm.act_pbi_items({"report": "sales", "env": "DEV"})
        self.assertEqual(found["guess"], {"report_id": report,
                                          "model_id": model})
        rm.act_pbi_link({"report": "sales", "env": "DEV",
                         "report_id": report, "model_id": model})
        self.publish()
        self.assertEqual(self.fab.calls[-2:],
                         [("update", "SemanticModel", False),
                          ("update", "Report", False)])

    def test_workspace_per_report(self) -> None:
        # No default workspace: each report has its own, named like it.
        rm.ENVS["DEV"]["pbi_workspace"] = ""
        with self.assertRaises(rm.AppError) as ctx:
            rm.act_pbi_link({"report": "sales", "env": "DEV"})
        self.assertEqual(ctx.exception.code, "pbi_pick_workspace")
        found = rm.act_pbi_items({"report": "sales", "env": "DEV"})
        self.assertEqual(found["workspace"]["name"], "Sales")
        self.assertEqual(len(found["workspaces"]), 3)
        rm.act_pbi_link({"report": "sales", "env": "DEV",
                         "workspace_id": "ws-2", "name": "Sales"})
        job = self.publish()
        self.assertEqual(job["status"], "done", job)
        svc = self.svc()
        self.assertEqual((svc["workspace_id"], svc["workspace"]),
                         ("ws-2", "Sales"))
        # A workspace picked by hand wins over the guess.
        other = rm.act_pbi_items({"report": "sales", "env": "DEV",
                                  "workspace_id": "ws-3"})
        self.assertEqual(other["workspace"]["name"], "Yuki")
        self.assertEqual(other["reports"], [])

    def test_test_and_prod_share_one_report(self) -> None:
        rm.act_copy({"report": "sales", "from": "DEV",
                     "targets": ["PROD"]})
        rm.act_pbi_link({"report": "sales", "env": "DEV",
                         "workspace_id": "ws-2", "name": "Sales"})
        self.publish()
        dev = self.svc("DEV")
        found = rm.act_pbi_items({"report": "sales", "env": "PROD"})
        self.assertEqual(found["workspace"]["id"], "ws-2")
        self.assertEqual(found["sibling"]["report_id"], dev["report_id"])
        rm.act_pbi_link({"report": "sales", "env": "PROD",
                         "workspace_id": "ws-2",
                         "report_id": dev["report_id"],
                         "model_id": found["sibling"]["model_id"]})
        # The report is shared with prod: publishing from DEV needs the
        # production confirmation too.
        with self.assertRaises(rm.AppError) as ctx:
            rm.act_pbi_publish({"tasks": [{"report": "sales",
                                           "env": "DEV"}]})
        self.assertEqual(ctx.exception.code, "pbi_prod_confirm")
        job = self.publish("PROD", confirm_prod=True)
        self.assertEqual(job["status"], "done", job)
        state = rm.build_state()["reports"][0]["service"]
        self.assertEqual(state["PROD"]["source"], "PROD")
        self.assertTrue(state["PROD"]["local_same"])
        self.assertEqual(state["DEV"]["source"], "PROD")
        # Same content, other server: not "same" for the dev copy.
        self.assertFalse(state["DEV"]["local_same"])
        self.assertEqual(state["DEV"]["check"]["server"], "prodsrv")
        self.publish("DEV", confirm_prod=True)
        state = rm.build_state()["reports"][0]["service"]
        self.assertEqual(state["PROD"]["source"], "DEV")
        self.assertFalse(state["PROD"]["local_same"])
        self.assertTrue(state["DEV"]["local_same"])
        self.assertEqual(len([i for i in self.fab.items_by_id.values()
                              if i["kind"] == "Report"]), 1)

    def test_refusals(self) -> None:
        with self.assertRaises(rm.AppError) as ctx:
            rm.act_pbi_publish({"tasks": [{"report": "sales",
                                           "env": "PROD"}]})
        self.assertEqual(ctx.exception.code, "pbi_prod_confirm")
        with self.assertRaises(rm.AppError) as ctx:
            rm.act_pbi_link({"report": "sales", "env": "DEV",
                             "report_id": str(uuid.uuid4())})
        self.assertEqual(ctx.exception.code, "pbi_link_pair")
        # Unversioned edits are not published.
        src = self.roots["dev"] / "Sales" / "pbip Sales v1.0"
        (src / "Sales.Report" / "definition" / "report.json").write_text(
            '{"y": 2}', "utf-8")
        rm.act_pbi_link({"report": "sales", "env": "DEV", "name": "Sales"})
        job = self.publish()
        self.assertEqual(job["items"][0]["error"]["code"],
                         "source_not_versioned")

    def test_own_workspace_publishes_unlinked_as_new(self) -> None:
        # DEV has its own workspace ("BI Test"): no link is needed.
        svc = self.svc()
        self.assertFalse(svc["linked"])
        self.assertEqual(svc["name"], "Sales")
        job = self.publish()
        self.assertEqual(job["status"], "done", job)
        svc = self.svc()
        self.assertTrue(svc["linked"])
        self.assertEqual((svc["workspace_id"], svc["workspace"]),
                         ("ws-1", "BI Test"))
        self.assertTrue(svc["local_same"])
        # Prod has no own workspace: still needs a link.
        rm.act_copy({"report": "sales", "from": "DEV",
                     "targets": ["PROD"]})
        self.assertIsNone(self.svc("PROD")["name"])

    def test_empty_diff_clears_other_content(self) -> None:
        self.publish()
        with rm.LOCK:
            reg = rm.load_registry()
            chk = reg["service"]["sales"]["DEV"]["check"]
            chk.update(hash="0" * 64, version=None,
                       diff={"differ": ["x"], "only_local": [],
                             "only_service": [], "counts": [0, 0, 1]})
            rm.save_registry(reg)
        self.assertFalse(self.svc()["local_same"])
        res = rm.act_pbi_diff({"report": "sales", "env": "DEV"})
        self.assertEqual(res["units"], [])
        svc = self.svc()
        self.assertTrue(svc["local_same"])
        self.assertEqual(svc["check"]["version"], "1.0")

    def test_old_hash_version_shows_not_checked(self) -> None:
        self.publish()
        with rm.LOCK:
            reg = rm.load_registry()
            reg["service"]["sales"]["DEV"]["check"]["hv"] = 1
            rm.save_registry(reg)
        svc = self.svc()
        self.assertNotIn("hash", svc["check"])
        self.assertIsNone(svc["local_same"])
        self.assertEqual(svc["check"]["server"], "dev")

    def test_validate_config_powerbi(self) -> None:
        cfg = rm.validate_config({
            "envs": [{"code": "DEV", "title": "Dev", "root": "C:\\x",
                      "pbi_workspace": " BI ",
                      "pbi_app_url": "https://app.powerbi.com/x"}],
            "powerbi": {"client_id": "00000000-0000-0000-0000-00000000000a"},
        })
        self.assertEqual(cfg["envs"][0]["pbi_workspace"], "BI")
        with self.assertRaises(rm.AppError):
            rm.validate_config({"envs": [{"code": "D", "title": "D"}],
                                "powerbi": {"client_id": "abc"}})


class NormalizeTest(unittest.TestCase):
    def test_table_item_order_ignored(self) -> None:
        srv = rm.SERVER_RE
        a = (b"table t\n\tlineageTag: 1\n\n\tmeasure m = 1\n\n"
             b"\tcolumn a\n\t\tdataType: string\n\n"
             b"\tcolumn b\n\t\tdataType: int64\n")
        b = (b"table t\r\n\tlineageTag: 1\r\n\r\n\tcolumn b\r\n"
             b"\t\tdataType: int64\r\n\r\n\tcolumn a\r\n"
             b"\t\tdataType: string\r\n\r\n\r\n\tmeasure m = 1\r\n")
        path = "definition/tables/t.tmdl"
        self.assertEqual(pbi.normalize(path, a, srv),
                         pbi.normalize(path, b, srv))
        c = a.replace(b"int64", b"double")
        self.assertNotEqual(pbi.normalize(path, a, srv),
                            pbi.normalize(path, c, srv))
        # Outside tables the order still counts.
        self.assertNotEqual(pbi.normalize("definition/model.tmdl", a, srv),
                            pbi.normalize("definition/model.tmdl", b, srv))

    def test_json_and_text_noise(self) -> None:
        srv = rm.SERVER_RE
        a = pbi.normalize("pages.json",
                          b'{"b":1,"activePageName":"p1","a":[1]}', srv)
        b = pbi.normalize("pages.json",
                          b'{\r\n  "a": [1],\r\n  "b": 1,\r\n'
                          b'  "activePageName": "p2"\r\n}', srv)
        self.assertEqual(a, b)
        t1 = pbi.normalize("t.tmdl", b"table x\r\n  col  \r\n\r\n", srv)
        t2 = pbi.normalize("t.tmdl", b"\xef\xbb\xbftable x\n  col\n", srv)
        self.assertEqual(t1, t2)

    def test_service_dropped_files_not_compared(self) -> None:
        # The service keeps neither the model diagram layout nor images
        # the report does not register: a folder with them still matches.
        rep_json = json.dumps({"resourcePackages": [{
            "name": "RegisteredResources",
            "items": [{"name": "logo.png", "path": "logo.png"}]}]}).encode()
        service_model = {"definition.pbism": b"{}"}
        service_report = {
            "definition/report.json": rep_json,
            "StaticResources/RegisteredResources/logo.png": b"img"}
        local_model = dict(service_model, **{"diagramLayout.json": b"{}"})
        local_report = dict(service_report, **{
            "StaticResources/RegisteredResources/old_123.jpg": b"x"})
        srv = rm.SERVER_RE
        self.assertEqual(
            pbi.content_map(local_model, local_report, srv),
            pbi.content_map(service_model, service_report, srv))
        # A registered image that is missing is still a difference.
        no_logo = {"definition/report.json": rep_json}
        self.assertNotEqual(
            pbi.content_map(service_model, no_logo, srv),
            pbi.content_map(service_model, service_report, srv))

    def test_service_side_noise_not_compared(self) -> None:
        # DAX query tabs, the schema version the service upgrades and the
        # PBI_ProTooling annotation are not differences.
        srv = rm.SERVER_RE
        local_model = {
            "definition/model.tmdl":
                b'model M\n\nannotation PBI_ProTooling = ["DevMode"]\n',
            "DAXQueries/q1.dax": b"EVALUATE {1}"}
        local_report = {"definition/pages/p/page.json":
                        b'{"$schema": "x/2.0.0/schema.json", "name": "p"}'}
        service_model = {"definition/model.tmdl":
                         b'model M\n\nannotation PBI_ProTooling = '
                         b'["DevMode","WebModelingEdit"]\n'}
        service_report = {"definition/pages/p/page.json":
                          b'{"$schema": "x/2.1.0/schema.json", "name": "p"}'}
        self.assertEqual(
            pbi.content_map(local_model, local_report, srv),
            pbi.content_map(service_model, service_report, srv))
        self.assertEqual(pbi.file_diffs((local_model, local_report),
                                        (service_model, service_report),
                                        srv), [])

    def test_file_diffs_and_apply_definition(self) -> None:
        srv = rm.SERVER_RE
        local = ({"definition/tables/t.tmdl": b"table t\n\tmeasure m = 1\n",
                  "DAXQueries/q.dax": b"EVALUATE {1}"},
                 {"definition/pages/pages.json": b'{"pageOrder": ["a"]}',
                  "definition/pages/a/page.json": b'{"name": "a"}',
                  "definition/pages/old/page.json": b'{"name": "old"}',
                  "definition.pbir": b'{"byPath": "../M.SemanticModel"}'})
        remote = ({"definition/tables/t.tmdl": b"table t\n\tmeasure m = 2\n"},
                  {"definition/pages/pages.json": b'{"pageOrder": ["a", "b"]}',
                   "definition/pages/a/page.json": b'{"name": "a"}',
                   "definition/pages/b/page.json": b'{"name": "b"}',
                   "definition.pbir": b'{"byConnection": {}}'})
        diffs = {d["key"]: d for d in pbi.file_diffs(local, remote, srv)}
        self.assertEqual(diffs["model/definition/tables/t.tmdl"]["kind"],
                         "differ")
        self.assertIn("+\tmeasure m = 2",
                      diffs["model/definition/tables/t.tmdl"]["diff"])
        self.assertEqual(diffs["report/definition/pages/b/page.json"]["kind"],
                         "only_service")
        self.assertEqual(
            diffs["report/definition/pages/old/page.json"]["kind"],
            "only_local")
        with tempfile.TemporaryDirectory() as tmp:
            model_dir, report_dir = Path(tmp, "M"), Path(tmp, "R")
            for folder, files in ((model_dir, local[0]),
                                  (report_dir, local[1])):
                for rel, data in files.items():
                    (folder / rel).parent.mkdir(parents=True, exist_ok=True)
                    (folder / rel).write_bytes(data)
            pbi.apply_definition(model_dir, report_dir, remote)
            got = (pbi.item_files(model_dir), pbi.item_files(report_dir))
            self.assertEqual(pbi.content_map(*got, srv),
                             pbi.content_map(*remote, srv))
            # Local-only files stay: the binding and the DAX query tabs.
            self.assertEqual(got[1]["definition.pbir"],
                             local[1]["definition.pbir"])
            self.assertIn("DAXQueries/q.dax", got[0])
            self.assertFalse((report_dir / "definition/pages/old").exists())

    def test_apply_units_one_measure_and_one_page(self) -> None:
        srv = rm.SERVER_RE
        table_l = ("table T\n\tlineageTag: t\n\n"
                   "\t/// doc a\n\tmeasure a = 1\n\t\tlineageTag: a\n\n"
                   "\tmeasure b = 1\n\t\tlineageTag: b\n\n"
                   "\tmeasure gone = 0\n\n"
                   "\tpartition T = m\n\t\tsource = x\n")
        table_r = ("table T\n\tlineageTag: t\n\n"
                   "\t/// doc a2\n\tmeasure a = 2\n\t\tlineageTag: a\n\n"
                   "\tmeasure b = 2\n\t\tlineageTag: b\n\n"
                   "\tmeasure new = 5\n\n"
                   "\tpartition T = m\n\t\tsource = x\n")
        local = ({"definition/tables/T.tmdl": table_l.encode()},
                 {"definition/pages/pages.json": b'{"pageOrder": ["a"]}',
                  "definition/pages/a/page.json": b'{"name": "a"}'})
        remote = ({"definition/tables/T.tmdl": table_r.encode()},
                  {"definition/pages/pages.json":
                   b'{"pageOrder": ["a", "b"]}',
                   "definition/pages/a/page.json": b'{"name": "a"}',
                   "definition/pages/b/page.json": b'{"name": "b"}',
                   "definition/pages/b/visuals/v/visual.json": b'{"x": 1}'})
        ids = {u["id"] for u in pbi.diff_units(local, remote, srv)}
        t = "model/definition/tables/t.tmdl#"
        self.assertEqual(ids, {
            t + "measure a", t + "measure b", t + "measure gone",
            t + "measure new", "report/definition/pages/pages.json",
            "report/definition/pages/b/page.json",
            "report/definition/pages/b/visuals/v/visual.json"})
        with tempfile.TemporaryDirectory() as tmp:
            model_dir, report_dir = Path(tmp, "M"), Path(tmp, "R")
            for folder, files in ((model_dir, local[0]),
                                  (report_dir, local[1])):
                for rel, data in files.items():
                    (folder / rel).parent.mkdir(parents=True, exist_ok=True)
                    (folder / rel).write_bytes(data)
            applied = pbi.apply_units(
                model_dir, report_dir, remote,
                [t + "measure a", t + "measure new",
                 "report/definition/pages/b/visuals/v/visual.json"], srv)
            # The new page brings its page file and the page order.
            self.assertIn("report/definition/pages/b/page.json", applied)
            self.assertIn("report/definition/pages/pages.json", applied)
            text = (model_dir / "definition/tables/T.tmdl").read_text("utf-8")
            self.assertIn("/// doc a2\n\tmeasure a = 2", text)
            self.assertIn("measure b = 1", text)       # not chosen
            self.assertIn("measure gone = 0", text)    # not chosen
            self.assertLess(text.index("measure b"), text.index("measure new"))
            self.assertLess(text.index("measure new"), text.index("partition"))
            got = (pbi.item_files(model_dir), pbi.item_files(report_dir))
            left = {u["id"] for u in pbi.diff_units(got, remote, srv)}
            self.assertEqual(left, {t + "measure b", t + "measure gone"})


class AppTargetsTest(unittest.TestCase):
    """App is stale when published into after its last update."""

    def _app(self, last_update: str, reports: tuple = ("r1",),
             ws: str = "") -> object:
        entries = {
            "TEST": {"report_id": "R1",
                        "published": {"date": "2026-11-29T16:00:00"}},
            "PROD": {"report_id": "R1",
                     "published": {"date": "2026-11-29T15:00:00"}},
        }
        reg = {"service_apps": {"apps": [{
            "id": "A", "name": "Yuki BI", "workspace_id": ws,
            "last_update": last_update, "reports": list(reports)}]}}
        out = {e: {"report_id": "R1", "workspace_id": "W"}
               for e in entries}
        rm._app_targets(reg, entries, out)
        return out["PROD"].get("app")

    def test_stale_by_latest_publication_of_shared_report(self) -> None:
        # Naive publication stamps are local time, the app's are UTC.
        pub = rm._utc("2026-11-29T16:00:00")
        before = (pub - timedelta(minutes=30)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        after = (pub + timedelta(minutes=30)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        self.assertTrue(self._app(before)["stale"])
        self.assertFalse(self._app(after)["stale"])

    def test_found_by_workspace_or_absent(self) -> None:
        app = self._app("2026-11-29T00:00:00Z", (), "w")
        self.assertIs(app["in_app"], False)
        self.assertIsNone(self._app("2026-11-29T00:00:00Z", (), "x"))


class HistoryDurationTest(unittest.TestCase):
    def test_ok_secs(self):
        rows = [{"status": "Unknown", "startTime": "2026-12-03T21:00:00Z"},
                {"status": "Completed", "startTime": "2026-12-03T20:21:02.457Z",
                 "endTime": "2026-12-03T20:58:37.17Z"},
                {"status": "Failed", "startTime": "x", "endTime": "y"},
                {"status": "Completed", "startTime": "2026-12-02T03:00:00Z",
                 "endTime": "2026-12-02T03:20:00Z"}]
        h = pbi._history(rows, "")
        self.assertEqual(h["ok_secs"], [2254, 1200])
        self.assertEqual(h["last_ok"], "2026-12-03T20:58:37.17Z")


if __name__ == "__main__":
    unittest.main()

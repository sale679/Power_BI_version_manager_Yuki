"""What the on-premises data gateway actually did: its report logs.

The gateway writes CSV "report" logs (Report folder of the gateway
service profile), a new file every ~100 MB:

- QueryStartReport_*: one row per query - DataSource (kind + path, the
  same as a connection's path in the service), RequestId (one refresh),
  EvaluationContext with DatasetId / WorkspaceId, the query text;
- QueryExecutionReport_*: the end of each query - RequestId, end time,
  Success, ErrorMessage.

From them: when each data source was last used and by which models, and
for each model its refreshes through the gateway (also for models in
workspaces the signed-in user cannot see). Read only. Files that are no
longer written are summarised once and cached in a JSON file.
"""

import base64
import csv
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("report_manager.gwlogs")

DEFAULT_DIR = (r"\\YK-10\C$\Windows\ServiceProfiles\PBIEgwService"
               r"\AppData\Local\Microsoft\On-premises data gateway\Report")
DEFAULT_DAYS = 180
CACHE_VERSION = 1

csv.field_size_limit(2 ** 31 - 1)

_CTX_DS = re.compile(r'"DatasetId","value":"([0-9A-Fa-f-]{36})"')
_CTX_WS = re.compile(r'"WorkspaceId","value":"([0-9A-Fa-f-]{36})"')
_CTX_SVC = re.compile(r'"serviceName":"([^"]+)"')
_QUERY = re.compile(r'__AS_Query__ = (#"(?:[^"]|"")+"|[\w.]+)')


def path_key(path: str) -> str:
    """Comparable form of a data source path (case, trailing slash)."""
    return str(path or "").strip().rstrip("/\\").lower()


def _sources(raw: str) -> list[tuple[str, str]]:
    """[(kind, path)] of the DataSource column (a JSON list of JSON)."""
    out = []
    try:
        for item in json.loads(raw or "[]"):
            src = json.loads(item) if isinstance(item, str) else item
            out.append((str(src.get("kind", "")), str(src.get("path", ""))))
    except (ValueError, AttributeError):
        if raw:
            out.append(("", raw))
    return out


def _table(b64: str) -> str:
    """Name of the model table a refresh query loads (from the text)."""
    head = (b64 or "")[:800]
    head = head[:len(head) // 4 * 4]
    try:
        text = base64.b64decode(head).decode("utf-8", "ignore")
    except ValueError:
        return ""
    m = _QUERY.search(text)
    if not m:
        return ""
    name = m.group(1)
    if name.startswith('#"'):
        name = name[2:-1].replace('""', '"')
    return name


def _start_file(path: Path) -> dict:
    """Summary of one QueryStartReport file."""
    sources: dict[str, dict] = {}
    datasets: dict[str, dict] = {}
    requests: dict[str, str] = {}
    with open(path, encoding="utf-8-sig", errors="replace",
              newline="") as fh:
        for row in csv.DictReader(fh):
            when = row.get("QueryExecutionStartTimeUTC") or ""
            ctx = row.get("EvaluationContext") or ""
            m = _CTX_DS.search(ctx)
            did = m.group(1).lower() if m else ""
            rid = (row.get("RequestId") or "").lower()
            if did and rid:
                requests[rid] = did
            for kind, spath in _sources(row.get("DataSource") or ""):
                key = path_key(spath)
                src = sources.setdefault(key, {
                    "kind": kind, "path": spath, "n": 0, "first": when,
                    "last": when, "datasets": {}, "variants": []})
                src["n"] += 1
                src["first"] = min(src["first"], when)
                src["last"] = max(src["last"], when)
                if spath not in src["variants"] and len(src["variants"]) < 5:
                    src["variants"].append(spath)
                if did:
                    src["datasets"][did] = max(src["datasets"].get(did, ""),
                                               when)
            if not did:
                continue
            ds = datasets.get(did)
            if ds is None:
                w = _CTX_WS.search(ctx)
                s = _CTX_SVC.search(ctx)
                ds = datasets[did] = {
                    "workspace_id": w.group(1).lower() if w else "",
                    "service": s.group(1) if s else "",
                    "first": when, "last": when, "sources": [],
                    "tables": [], "requests": 0}
            ds["first"] = min(ds["first"], when)
            ds["last"] = max(ds["last"], when)
            for _, spath in _sources(row.get("DataSource") or ""):
                if spath not in ds["sources"] and len(ds["sources"]) < 20:
                    ds["sources"].append(spath)
            if len(ds["tables"]) < 40:
                table = _table(row.get("QueryText") or "")
                if table and table not in ds["tables"]:
                    ds["tables"].append(table)
    counts: dict[str, int] = {}
    for did in requests.values():
        counts[did] = counts.get(did, 0) + 1
    for did, n in counts.items():
        if did in datasets:
            datasets[did]["requests"] = n
    return {"sources": sources, "datasets": datasets, "requests": requests}


def _exec_file(path: Path) -> dict:
    """Summary of one QueryExecutionReport file: result per request."""
    reqs: dict[str, dict] = {}
    with open(path, encoding="utf-8-sig", errors="replace",
              newline="") as fh:
        for row in csv.DictReader(fh):
            rid = (row.get("RequestId") or "").lower()
            if not rid:
                continue
            end = row.get("QueryExecutionEndTimeUTC") or ""
            ok = (row.get("Success") or "").strip().upper() == "Y"
            r = reqs.setdefault(rid, {"end": end, "fail": False,
                                      "error": ""})
            r["end"] = max(r["end"], end)
            if not ok:
                r["fail"] = True
                if not r["error"]:
                    r["error"] = (row.get("ErrorMessage") or "")[:400]
    return {"requests": reqs}


def _files(folder: Path, prefix: str, days: int) -> list[Path]:
    cutoff = time.time() - days * 86400
    out = []
    for entry in os.scandir(folder):
        if entry.name.startswith(prefix) and entry.name.endswith(".log"):
            if entry.stat().st_mtime >= cutoff:
                out.append(Path(entry.path))
    return sorted(out, key=lambda p: p.stat().st_mtime)


def _load_cache(cache_file: Path) -> dict:
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        if data.get("version") == CACHE_VERSION:
            return data
    except (OSError, ValueError):
        pass
    return {"version": CACHE_VERSION, "files": {}}


def _summaries(folder: Path, prefix: str, days: int, cache: dict,
               parse: Any, progress: Any) -> list[dict]:
    """Summaries of the files; finished files come from the cache."""
    files = _files(folder, prefix, days)
    out = []
    for i, path in enumerate(files):
        st = path.stat()
        sig = f"{st.st_size}:{int(st.st_mtime)}"
        cached = cache["files"].get(path.name)
        if cached and cached.get("sig") == sig:
            out.append(cached["data"])
            continue
        progress(f"журнал шлюза {path.name}")
        data = parse(path)
        out.append(data)
        # The newest file is still being written: not worth caching.
        if i < len(files) - 1:
            cache["files"][path.name] = {"sig": sig, "data": data}
    return out


def summary(folder: Path, days: int, cache_file: Path,
            progress: Any = lambda _s: None) -> dict:
    """Use of data sources and refreshes of models seen by the gateway.

    {"folder", "since", "until", "sources": {path_key: {...}},
     "datasets": {dataset_id: {..., "refresh": {last, last_ok,
     last_fail, error, count}}}}
    """
    folder = Path(folder)
    if not folder.is_dir():
        raise FileNotFoundError(str(folder))
    cache = _load_cache(cache_file)
    starts = _summaries(folder, "QueryStartReport_", days, cache,
                        _start_file, progress)
    execs = _summaries(folder, "QueryExecutionReport_", days, cache,
                       _exec_file, progress)
    names = set(p.name for p in _files(folder, "Query", days))
    cache["files"] = {k: v for k, v in cache["files"].items() if k in names}
    try:
        tmp = cache_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(cache_file)
    except OSError as exc:
        log.warning("gateway log cache not saved: %s", exc)

    sources: dict[str, dict] = {}
    datasets: dict[str, dict] = {}
    requests: dict[str, str] = {}
    for part in starts:
        requests.update(part["requests"])
        for key, s in part["sources"].items():
            cur = sources.get(key)
            if cur is None:
                sources[key] = json.loads(json.dumps(s))
                continue
            cur["n"] += s["n"]
            cur["first"] = min(cur["first"], s["first"])
            cur["last"] = max(cur["last"], s["last"])
            for v in s["variants"]:
                if v not in cur["variants"] and len(cur["variants"]) < 5:
                    cur["variants"].append(v)
            for did, when in s["datasets"].items():
                cur["datasets"][did] = max(cur["datasets"].get(did, ""),
                                           when)
        for did, d in part["datasets"].items():
            cur = datasets.get(did)
            if cur is None:
                datasets[did] = json.loads(json.dumps(d))
                continue
            cur["first"] = min(cur["first"], d["first"])
            cur["last"] = max(cur["last"], d["last"])
            cur["requests"] += d["requests"]
            cur["workspace_id"] = cur["workspace_id"] or d["workspace_id"]
            for key in ("sources", "tables"):
                for v in d[key]:
                    if v not in cur[key] and len(cur[key]) < 40:
                        cur[key].append(v)
    results: dict[str, dict] = {}
    for part in execs:
        for rid, r in part["requests"].items():
            cur = results.get(rid)
            if cur is None:
                results[rid] = dict(r)
            else:
                cur["end"] = max(cur["end"], r["end"])
                if r["fail"]:
                    cur["fail"] = True
                    cur["error"] = cur["error"] or r["error"]
    for rid, did in requests.items():
        res = results.get(rid)
        ds = datasets.get(did)
        if res is None or ds is None:
            continue
        ref = ds.setdefault("refresh", {"last": "", "last_ok": "",
                                        "last_fail": "", "error": "",
                                        "last_failed": False})
        if res["end"] > ref["last"]:
            ref["last"] = res["end"]
            ref["last_failed"] = res["fail"]
        if res["fail"]:
            if res["end"] > ref["last_fail"]:
                ref["last_fail"] = res["end"]
                ref["error"] = res["error"]
        elif res["end"] > ref["last_ok"]:
            ref["last_ok"] = res["end"]
    for s in sources.values():
        s["datasets"] = sorted(s["datasets"], key=s["datasets"].get,
                               reverse=True)
    firsts = [s["first"] for s in sources.values() if s["first"]]
    lasts = [s["last"] for s in sources.values() if s["last"]]
    return {"folder": str(folder), "days": days,
            "since": min(firsts) if firsts else "",
            "until": max(lasts) if lasts else "",
            "sources": sources, "datasets": datasets}

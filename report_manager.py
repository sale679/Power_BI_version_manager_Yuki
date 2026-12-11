"""Report Manager: versions and environments of Power BI PBIP reports.

Local web app (Python stdlib only). Scans environment folders, tracks
report versions by content hash in registry.json, renames project
folders to "pbip <name> v<version>", copies a fixed version to other
environments (archiving the previous copy) and switches the server
parameter inside the semantic model.

Settings live in config.json (created from config.example.json on the
first start, editable in the app). User-facing texts are in
static/index.html; the backend returns codes.
"""

import getpass
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

import gateway_crypto
import gateway_logs as gwlogs
import pbi_service as pbi

__version__ = "2.3.0"

APP_DIR = Path(__file__).resolve().parent
CONFIG_FILE = APP_DIR / "config.json"
CONFIG_EXAMPLE = APP_DIR / "config.example.json"
REGISTRY_FILE = APP_DIR / "registry.json"
STATIC_DIR = APP_DIR / "static"
LOG_FILE = APP_DIR / "report_manager.log"
TOKEN_FILE = APP_DIR / "pbi_token.bin"

TMP_PREFIX = ".rm_tmp_"
FOLDER_PREFIX = "pbip"
VERSION_RE = re.compile(r"^\d+(\.\d+){0,2}$")
FOLDER_VERSION_RE = re.compile(r"\sv(\d+(?:\.\d+){0,2})\s*$", re.I)
# YK-10 convention: "backup_2026-11-29_<folder>" or "... (2)".
BACKUP_RE = re.compile(
    r"^backup_(?P<date>\d{4}-\d{2}-\d{2})_(?P<base>.+?)(?: \((?P<n>\d+)\))?$",
    re.I)
# Older app versions: "<folder> backup 2026-11-29" or "... (2)".
LEGACY_BACKUP_RE = re.compile(
    r"^(?P<base>.+?) backup (?P<date>\d{4}-\d{2}-\d{2})(?: \((?P<n>\d+)\))?$",
    re.I)


def backup_match(name: str) -> Optional[re.Match]:
    """Backup folder name in either convention, else None."""
    return BACKUP_RE.match(name) or LEGACY_BACKUP_RE.match(name)


BAD_CHARS_RE = re.compile(r'[<>:"/\\|?*]')
ENV_CODE_RE = re.compile(r"^[A-Z0-9_]{1,12}$")
ENV_KINDS = ("local", "network", "manual")
PROJECT_SUFFIXES = (".pbip", ".semanticmodel", ".report")
PROJECT_EXTRA = (".gitignore", ".pbi")
JOURNAL_KEEP = 500
OPEN_CHECK_SECONDS = 8

log = logging.getLogger("report_manager")


class AppError(Exception):
    """Error shown to the user; the text is chosen by code in the UI."""

    def __init__(self, error_code: str, /, **params: Any) -> None:
        super().__init__(error_code)
        self.code = error_code
        self.params = params


# --------------------------------------------------------------- config

def load_json(path: Path) -> dict:
    """Read a JSON file (UTF-8, optional BOM)."""
    with open(path, encoding="utf-8-sig") as fh:
        return json.load(fh)


def write_json(path: Path, data: Any) -> None:
    """Write JSON atomically."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


CONFIG: dict = {}
ENVS: dict = {}
ENV_ORDER: list = []
SERVER_RE = re.compile("$^")
ARCHIVE_ROOT = APP_DIR / "archive"
ARCHIVE_DIR_NAME = "_archive"
REPORTS_ARCHIVE_ROOT = APP_DIR / "archived_reports"
REPORTS_ARCHIVE_DIR_NAME = "_archived_reports"
DELETE_WORD = "Удалить"
DEL_PREFIX = ".rm_del_"
LOCK = threading.RLock()
AUTH = pbi.Auth(TOKEN_FILE)
FAB = pbi.Fabric(AUTH)


def network_root(env: dict) -> str:
    """UNC path of a network environment: \\\\host\\share[\\subfolder]."""
    host = str(env.get("host", "")).strip().strip("\\")
    share = str(env.get("share", "")).strip().strip("\\")
    if not host or not share:
        return ""
    return "\\\\" + host + "\\" + share


def normalize_env(env: dict) -> dict:
    """Fill defaults of an environment and compute its root."""
    out = {
        "code": str(env.get("code", "")).strip().upper(),
        "title": str(env.get("title", "")).strip(),
        "kind": env.get("kind") or (
            "manual" if env.get("manual_transfer") else "local"),
        "root": str(env.get("root", "")).strip(),
        "server": str(env.get("server", "")).strip(),
        "prod": bool(env.get("prod", False)),
    }
    # Back up the current copy next to it before replacing (default: prod).
    out["backup"] = bool(env.get("backup", out["prod"]))
    # Published to Power BI; the workspace is chosen per report when
    # linking, pbi_workspace is the default - and for a non-prod
    # environment the only workspace allowed (see _locked_ws).
    out["pbi_publish"] = bool(env.get("pbi_publish",
                                      bool(env.get("pbi_workspace"))))
    for key in ("host", "share", "server_path", "account",
                "pbi_workspace", "pbi_app_url"):
        out[key] = str(env.get(key, "")).strip()
    if out["kind"] == "network":
        out["root"] = network_root(out)
    return out


def apply_config(cfg: dict) -> None:
    """Make a config dictionary active."""
    global SERVER_RE, ARCHIVE_ROOT, ARCHIVE_DIR_NAME
    global REPORTS_ARCHIVE_ROOT, REPORTS_ARCHIVE_DIR_NAME
    envs = [normalize_env(e) for e in cfg.get("envs", [])]
    CONFIG.clear()
    CONFIG.update(cfg)
    CONFIG["envs"] = envs
    ENVS.clear()
    ENVS.update({e["code"]: e for e in envs})
    ENV_ORDER[:] = [e["code"] for e in envs]
    param = str(cfg.get("server_param") or "Server")
    SERVER_RE = re.compile(
        r'(expression\s+' + re.escape(param) + r'\s*=\s*")([^"]*)(")')
    CONFIG["dwh"] = [normalize_dwh(s) for s in cfg.get("dwh", [])]
    archive = str(cfg.get("archive_root") or "").strip()
    ARCHIVE_ROOT = Path(archive) if archive else APP_DIR / "archive"
    ARCHIVE_DIR_NAME = str(cfg.get("archive_dir_name") or "_archive")
    rep_archive = str(cfg.get("reports_archive_root") or "").strip()
    REPORTS_ARCHIVE_ROOT = (Path(rep_archive) if rep_archive
                            else APP_DIR / "archived_reports")
    REPORTS_ARCHIVE_DIR_NAME = str(cfg.get("reports_archive_dir_name")
                                   or "_archived_reports")
    power = cfg.get("powerbi") or {}
    AUTH.configure(str(power.get("tenant_id", "")),
                   str(power.get("client_id", "")))


def load_config() -> None:
    """Read config.json; create it from the example on the first start."""
    if not CONFIG_FILE.exists():
        base = (load_json(CONFIG_EXAMPLE) if CONFIG_EXAMPLE.exists()
                else {"envs": []})
        write_json(CONFIG_FILE, base)
    apply_config(load_json(CONFIG_FILE))


def validate_config(cfg: dict) -> dict:
    """Check a config sent by the settings screen."""
    envs = [normalize_env(e) for e in cfg.get("envs", [])]
    if not envs:
        raise AppError("cfg_no_envs")
    seen = set()
    for env in envs:
        if not ENV_CODE_RE.match(env["code"]):
            raise AppError("cfg_bad_code", code=env["code"])
        if env["code"] in seen:
            raise AppError("cfg_dup_code", code=env["code"])
        seen.add(env["code"])
        if not env["title"]:
            raise AppError("cfg_no_title", code=env["code"])
        if env["kind"] not in ENV_KINDS:
            raise AppError("cfg_bad_kind", code=env["code"])
        if env["kind"] == "network" and not env["root"]:
            raise AppError("cfg_no_host", code=env["code"])
        if '"' in env["server"]:
            raise AppError("bad_server", value=env["server"])
        env["pbi_app_url"] = _safe_url(env["pbi_app_url"])
    power = cfg.get("powerbi") or {}
    tenant = str(power.get("tenant_id", "")).strip()
    client = str(power.get("client_id", "")).strip()
    for value in (tenant, client):
        if value and not pbi.GUID_RE.match(value):
            raise AppError("cfg_bad_guid", value=value)
    try:
        keep = max(1, int(cfg.get("archive_keep", 10)))
    except (TypeError, ValueError) as exc:
        raise AppError("cfg_bad_keep") from exc
    try:
        backup_keep = max(1, int(cfg.get("backup_keep", 5)))
    except (TypeError, ValueError) as exc:
        raise AppError("cfg_bad_keep") from exc
    return {
        "port": int(cfg.get("port") or CONFIG.get("port") or 8765),
        "server_param": str(cfg.get("server_param") or "").strip()
        or "Server",
        "archive_root": str(cfg.get("archive_root") or "").strip(),
        "archive_dir_name": str(cfg.get("archive_dir_name") or "").strip()
        or "_archive",
        "archive_keep": keep,
        "backup_keep": backup_keep,
        "reports_archive_root": str(cfg.get("reports_archive_root")
                                    or "").strip(),
        "reports_archive_dir_name": str(
            cfg.get("reports_archive_dir_name") or "").strip()
        or "_archived_reports",
        "repo_url": _safe_url(cfg.get("repo_url")),
        "powerbi": {"tenant_id": tenant, "client_id": client},
        "envs": envs,
        "dwh": [normalize_dwh(s) for s in cfg.get("dwh", [])
                if str(s.get("server", "")).strip()],
        "schema_compare": {
            "schemas": ",".join(
                s.strip() for s in str((cfg.get("schema_compare") or {})
                                       .get("schemas", "core,mart"))
                .split(",") if SCHEMA_NAME_RE.match(s.strip())),
            "ignore": str((cfg.get("schema_compare") or {})
                          .get("ignore", "")).strip(),
        },
        # Edited in config.json only; the settings screen keeps it as is.
        "nightly": cfg.get("nightly", CONFIG.get("nightly") or {}),
        "gateway_logs": cfg.get("gateway_logs",
                                CONFIG.get("gateway_logs") or {}),
        "inventory_minutes": cfg.get("inventory_minutes",
                                     CONFIG.get("inventory_minutes", 30)),
        "telegram": cfg.get("telegram", CONFIG.get("telegram") or {}),
        "refresh_parallel": cfg.get("refresh_parallel",
                                    CONFIG.get("refresh_parallel", 1)),
        "autolink_by": cfg.get("autolink_by", CONFIG.get("autolink_by"))
        or "pbip",
    }


def _safe_url(value: Any) -> str:
    """Repository link: only http(s) URLs are kept."""
    url = str(value or "").strip()
    if url and not re.match(r"^https?://", url, re.I):
        raise AppError("cfg_bad_url", url=url)
    return url


def now_iso() -> str:
    """Local time as ISO string (seconds)."""
    return datetime.now().isoformat(timespec="seconds")


def stamp() -> str:
    """Timestamp for folder names."""
    return datetime.now().strftime("%Y-%m-%d_%H%M%S")


def load_registry() -> dict:
    """Read the registry and fill missing sections."""
    reg = load_json(REGISTRY_FILE) if REGISTRY_FILE.exists() else {}
    for key, empty in (("reports", []), ("versions", {}),
                       ("prod_transfers", {}), ("ignored", {}),
                       ("service", {}), ("service_apps", {}),
                       ("journal", [])):
        reg.setdefault(key, empty)
    return reg


def save_registry(reg: dict) -> None:
    """Write the registry atomically."""
    reg["journal"] = reg["journal"][-JOURNAL_KEEP:]
    write_json(REGISTRY_FILE, reg)


def journal(reg: dict, action: str, report: str = "", env: str = "",
            **data: Any) -> None:
    """Append an entry to the action journal."""
    reg["journal"].append({"time": now_iso(), "action": action,
                           "report": report, "env": env, "data": data})
    log.info("%s %s %s %s", action, report, env, data)


def find_report(reg: dict, report_id: str) -> dict:
    """Report by id or AppError."""
    for rep in reg["reports"]:
        if rep["id"] == report_id:
            return rep
    raise AppError("report_not_found", report=report_id)


def env_root(env: str) -> Path:
    """Root folder of a configured environment or AppError."""
    if env not in ENVS:
        raise AppError("env_not_found", env=env)
    root = ENVS[env]["root"]
    if not root:
        raise AppError("env_not_configured", env=env)
    return Path(root)


def version_key(ver: str) -> tuple:
    """Sort key for "1.2.3"."""
    return tuple(int(p) for p in ver.split("."))


def safe_name(name: str) -> str:
    """Name usable as a Windows folder name."""
    return BAD_CHARS_RE.sub("_", name).strip().rstrip(".")


def folder_name(rep: dict, ver: str) -> str:
    """Project folder name for a version."""
    return f"{FOLDER_PREFIX} {safe_name(rep['name'])} v{ver}"


def new_report_id(reg: dict, name: str) -> str:
    """Unique id for a new report."""
    base = re.sub(r"\W+", "_", name.lower()).strip("_") or "report"
    ids = {r["id"] for r in reg["reports"]}
    rid, n = base, 2
    while rid in ids:
        rid, n = f"{base}_{n}", n + 1
    return rid


# ------------------------------------------------------------ hashing

_DIGEST_CACHE: dict = {}
# The page open in Desktop when the report was saved: not a change.
ACTIVE_PAGE_RE = re.compile(r'("activePageName"\s*:\s*")[^"]*(")')
HASH_ALGO = 2   # 2: activePageName in pages.json is masked too


def _file_digest(path: Path, kind: str,
                 st: Optional[os.stat_result] = None) -> bytes:
    """SHA-256 of a file with volatile values masked.

    kind: "expressions" - server parameter value; "pages" - the active
    page; "" - the file as is.
    """
    st = st or path.stat()
    key = (str(path), st.st_size, st.st_mtime_ns, kind,
           SERVER_RE.pattern)
    cached = _DIGEST_CACHE.get(key)
    if cached is not None:
        return cached
    data = path.read_bytes()
    if kind:
        text = data.decode("utf-8", errors="surrogateescape")
        if kind == "expressions":
            text = SERVER_RE.sub(r'\1<server>\3', text)
        else:
            text = ACTIVE_PAGE_RE.sub(r'\1<page>\2', text)
        data = text.encode("utf-8", errors="surrogateescape")
    digest = hashlib.sha256(data).digest()
    _DIGEST_CACHE[key] = digest
    return digest


def project_hash(root: Path, algo: int = HASH_ALGO) -> tuple[str, float]:
    """Content hash of a PBIP folder and latest file mtime.

    Local Desktop files (.pbi folders: cache, local settings) are
    ignored, the server parameter value and the page that was open on
    save are masked, so copies of one version in different environments
    get the same hash. algo=1 - the old hash (active page included), for
    the one-time migration of stored hashes.
    """
    sha = hashlib.sha256()
    latest = 0.0

    # os.scandir: on Windows size and time come with the directory
    # listing, so a network share costs one request per folder, not one
    # per file. Order (files, then subfolders, sorted) matches os.walk.
    def walk(folder: Path, rel_dir: str, top: bool) -> None:
        nonlocal latest
        with os.scandir(folder) as it:
            entries = sorted(it, key=lambda e: e.name)
        files = [e for e in entries if e.is_file()]
        dirs = [e for e in entries
                if e.is_dir() and e.name.lower() != ".pbi"]
        if top:
            # Only the project itself: a report folder may also hold PBIX
            # files, exports, notes - they are not part of the version.
            files = [e for e in files if _is_project_name(e.name)]
            dirs = [e for e in dirs if _is_project_name(e.name)]
        for entry in files:
            st = entry.stat()
            rel = (rel_dir + entry.name).lower()
            low = entry.name.lower()
            kind = ("expressions" if low == "expressions.tmdl"
                    else "pages" if low == "pages.json" and algo >= 2
                    else "")
            sha.update(rel.encode("utf-8") + b"\0")
            sha.update(_file_digest(Path(entry.path), kind, st))
            latest = max(latest, st.st_mtime)
        for entry in dirs:
            walk(Path(entry.path), rel_dir + entry.name + "/", False)

    walk(root, "", True)
    return sha.hexdigest(), latest


def migrate_hashes(reg: dict) -> bool:
    """Recompute stored version hashes after a change of the hash.

    Each existing copy (environment folders and version archives) is
    hashed the old and the new way; a version whose stored hash equals
    the old one gets the new one. Done once: when every folder was
    readable, reg["hash_algo"] is set. Safe to repeat. Returns True if
    the registry changed.
    """
    if reg.get("hash_algo", 1) >= HASH_ALGO:
        return False
    folders, unreachable = [], False
    for rep in reg["reports"]:
        for env, rel in rep.get("instances", {}).items():
            if env in ENVS and ENVS[env]["root"] and rel:
                folders.append((rep["id"], env_root(env) / rel))
        for env in ENV_ORDER:
            if not ENVS[env]["root"]:
                continue
            base = archive_base(env) / rep["id"] / env
            try:
                folders += [(rep["id"], p) for p in base.iterdir()
                            if p.is_dir()]
            except FileNotFoundError:
                pass
            except OSError:
                unreachable = True
    changed = 0
    for rep_id, folder in folders:
        try:
            if not folder.is_dir():
                continue
            old, _ = project_hash(folder, algo=1)
            new, _ = project_hash(folder)
        except OSError:
            unreachable = True
            continue
        if old == new:
            continue
        for ver in reg["versions"].get(rep_id, []):
            if ver.get("hash") == old:
                ver["hash"] = new
                changed += 1
    if not unreachable:
        reg["hash_algo"] = HASH_ALGO
    log.info("hash migration: %d version(s) updated%s", changed,
             "" if not unreachable else ", some folders unreachable")
    return bool(changed) or not unreachable


NETWORK_HASH_TTL = 60
_HASH_CACHE: dict = {}
# Bumped by every clear: a refresh that started before it must not put
# back what it read.
_HASH_GEN = [0]


def clear_hash_cache() -> None:
    """Forget folder hashes (an action may have changed the folders)."""
    _HASH_GEN[0] += 1
    _HASH_CACHE.clear()


def _read_project_info(root: Path) -> None:
    """Hash a network folder into the cache (unless cleared meanwhile)."""
    gen = _HASH_GEN[0]
    result = (*project_hash(root), read_server(root))
    if gen == _HASH_GEN[0]:
        _HASH_CACHE[str(root).lower()] = (time.time(), result)


def cached_project_info(root: Path) -> tuple[str, float, Optional[str]]:
    """Hash, latest mtime and server value for the screen.

    Network folders are re-read at most once a minute; any action and
    the refresh button clear the cache.
    """
    if not str(root).startswith("\\\\"):
        return (*project_hash(root), read_server(root))
    hit = _HASH_CACHE.get(str(root).lower())
    # With the background refresher running a somewhat older hash is
    # served as is - it is being re-read; actions clear the cache anyway.
    ttl = NETWORK_HASH_TTL * (10 if _REFRESHER_ON[0] else 1)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    result = (*project_hash(root), read_server(root))
    _HASH_CACHE[str(root).lower()] = (time.time(), result)
    return result


_REFRESHER_ON = [False]


def _hash_refresher() -> None:
    """Keep the hashes of the report copies fresh in the background, so
    the page never waits for the network walk (~5000 folders on YK-10)."""
    _REFRESHER_ON[0] = True
    while True:
        time.sleep(NETWORK_HASH_TTL / 2)
        try:
            with LOCK:
                reg = load_registry()
            for rep in reg["reports"]:
                if rep.get("archived"):
                    continue
                for env, rel in rep["instances"].items():
                    if env not in ENVS or not ENVS[env]["root"] or not rel:
                        continue
                    root = env_root(env) / rel
                    hit = _HASH_CACHE.get(str(root).lower())
                    if (str(root).startswith("\\\\") and root.is_dir()
                            and (not hit or time.time() - hit[0]
                                 > NETWORK_HASH_TTL / 2)):
                        _read_project_info(root)
        except Exception:  # noqa: BLE001 - next round retries
            log.exception("hash refresh failed")


def _expression_files(root: Path) -> list[Path]:
    """expressions.tmdl files of all semantic models in a project."""
    return sorted(root.glob("*.SemanticModel/definition/expressions.tmdl"))


def read_server(root: Path) -> Optional[str]:
    """Server parameter value or None."""
    for path in _expression_files(root):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        match = SERVER_RE.search(text)
        if match:
            return match.group(2)
    return None


def write_server(root: Path, value: str) -> int:
    """Set the server parameter; keeps BOM and line endings."""
    changed = 0
    for path in _expression_files(root):
        raw = path.read_bytes()
        bom = raw.startswith(b"\xef\xbb\xbf")
        text = raw[3:].decode("utf-8") if bom else raw.decode("utf-8")
        new_text, count = SERVER_RE.subn(
            lambda m: m.group(1) + value + m.group(3), text)
        if count:
            changed += count
            if new_text != text:
                data = new_text.encode("utf-8")
                path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + data)
    return changed


# ------------------------------------------------- Power BI Desktop

_OPEN_STATE = {"cmd": [], "titles": [], "checked": 0.0}
_PS_OPEN = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "$r=@(Get-CimInstance Win32_Process -Filter \"Name='PBIDesktop.exe'\""
    " | ForEach-Object {"
    "$p=Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue;"
    "@{cmd=[string]$_.CommandLine;title=[string]$p.MainWindowTitle}});"
    "ConvertTo-Json -InputObject $r -Compress"
)


def _refresh_open_state() -> None:
    """Ask Windows which reports Power BI Desktop has open.

    A window started by double-click carries the file path in its
    command line. For a window without a path (report opened via
    File > Open) only its title is known: that gives "maybe".
    """
    if os.name != "nt":
        return
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", _PS_OPEN],
            capture_output=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        procs = json.loads(res.stdout.decode("utf-8-sig") or "[]")
        cmds, titles = [], []
        for proc in procs or []:
            cmd = (proc.get("cmd") or "").lower()
            if ".pbip" in cmd or ".pbix" in cmd:
                cmds.append(cmd)
            elif proc.get("title"):
                titles.append(proc["title"].lower())
        _OPEN_STATE["cmd"] = cmds
        _OPEN_STATE["titles"] = titles
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("open check failed: %s", exc)
    _OPEN_STATE["checked"] = time.time()


HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")
REMOTE_OPEN_SECONDS = 30
_REMOTE_OPEN: dict = {}
_PS_REMOTE_OPEN = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "$r=@(Get-CimInstance Win32_Process -ComputerName '{host}'"
    " -Filter \"Name='PBIDesktop.exe'\" -OperationTimeoutSec 15"
    " -ErrorAction Stop | ForEach-Object {{[string]$_.CommandLine}});"
    "ConvertTo-Json -InputObject $r -Compress"
)


def _refresh_remote_open() -> None:
    """Command lines of Power BI Desktop on the servers of network envs.

    Reports of a network environment are edited on that server, so the
    local check alone would never see them open. Needs WMI/CIM access to
    the server; on a failure the previous result is kept and logged.
    """
    if os.name != "nt":
        return
    hosts = {e["host"].lower() for e in ENVS.values()
             if e["kind"] == "network" and e["server_path"]
             and HOST_RE.match(e["host"])}
    for host in hosts:
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 _PS_REMOTE_OPEN.format(host=host)],
                capture_output=True, timeout=40, creationflags=_NO_WINDOW)
            if res.returncode:
                raise OSError(res.stderr.decode("utf-8", "replace")[-300:])
            cmds = json.loads(res.stdout.decode("utf-8-sig") or "[]") or []
            _REMOTE_OPEN[host] = [str(c).lower() for c in cmds if c]
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log.warning("remote open check %s failed: %s", host, exc)


def _open_watcher() -> None:
    """Background loop for the Desktop check."""
    last_remote = 0.0
    while True:
        _refresh_open_state()
        if time.time() - last_remote >= REMOTE_OPEN_SECONDS:
            last_remote = time.time()
            _refresh_remote_open()
        time.sleep(OPEN_CHECK_SECONDS)


def _remote_open(root: Path) -> bool:
    """Is the folder open in Desktop on the server it lives on."""
    path = str(root).lower().rstrip("\\")
    for env in ENVS.values():
        if env["kind"] != "network" or not env["server_path"]:
            continue
        base = env["root"].lower().rstrip("\\")
        if path != base and not path.startswith(base + "\\"):
            continue
        local = env["server_path"].lower().rstrip("\\") + path[len(base):]
        cmds = _REMOTE_OPEN.get(env["host"].lower(), [])
        if any(local + "\\" in cmd for cmd in cmds):
            return True
    return False


def open_status(root: Path, pbip: str) -> str:
    """"yes" (opened from this folder), "maybe" (same name) or "no"."""
    folder = str(root).lower().rstrip("\\") + "\\"
    if any(folder in cmd for cmd in _OPEN_STATE["cmd"]):
        return "yes"
    if _remote_open(root):
        return "yes"
    stem = Path(pbip).stem.lower()
    if stem and any(stem in title for title in _OPEN_STATE["titles"]):
        return "maybe"
    return "no"


# ---------------------------------------------------------- DWH status

DWH_DEFAULT_QUERY = (
    "WITH lr AS (SELECT MAX(started_at) AS s FROM raw.etl_log)\n"
    "SELECT\n"
    "  (SELECT MAX(finished_at) FROM raw.etl_log\n"
    "   WHERE status = 'success') AS last_update,\n"
    "  (SELECT COUNT(*) FROM raw.etl_log l, lr\n"
    "   WHERE l.started_at >= DATEADD(minute, -30, lr.s)\n"
    "     AND l.status = 'error') AS errors,\n"
    "  (SELECT COUNT(*) FROM raw.etl_log l, lr\n"
    "   WHERE l.started_at >= DATEADD(minute, -30, lr.s)\n"
    "     AND l.status = 'running') AS running"
)
DWH_CHECK_SECONDS = 60
_DWH_STATE: dict = {}
_DWH_WAKE = threading.Event()

# Reads one row with the built-in .NET SqlClient: no Python packages.
# Parameters come as JSON on stdin, so nothing is quoted in the command.
_PS_SQL = (
    "$ErrorActionPreference='Stop';"
    "[Console]::InputEncoding=[Text.Encoding]::UTF8;"
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "$p=[Console]::In.ReadToEnd()|ConvertFrom-Json;"
    "try{"
    "$b=New-Object System.Data.SqlClient.SqlConnectionStringBuilder;"
    "$b['Data Source']=$p.server;$b['Initial Catalog']=$p.database;"
    "$b['Connect Timeout']=8;$b['Application Name']='ReportManager';"
    "if($p.user){$b['User ID']=$p.user;$b['Password']=$p.password}"
    "else{$b['Integrated Security']=$true};"
    "$cn=New-Object System.Data.SqlClient.SqlConnection $b.ConnectionString;"
    "$cn.Open();$c=$cn.CreateCommand();$c.CommandText=$p.query;"
    "$c.CommandTimeout=60;$r=$c.ExecuteReader();"
    "$rows=New-Object System.Collections.ArrayList;"
    "while($r.Read()){$row=@{};"
    "for($i=0;$i -lt $r.FieldCount;$i++){"
    "$v=$r.GetValue($i);"
    "if($v -is [DateTime]){$v=$v.ToString('s')}"
    "elseif($v -is [DBNull]){$v=$null};"
    "$row[$r.GetName($i)]=$v};"
    "[void]$rows.Add($row);if(-not $p.all){break}};"
    "$cn.Close();$first=$null;if($rows.Count){$first=$rows[0]};"
    "ConvertTo-Json -InputObject @{ok=$true;row=$first;rows=$rows}"
    " -Compress -Depth 5"
    "}catch{"
    "ConvertTo-Json -InputObject @{ok=$false;error=$_.Exception.Message}"
    " -Compress}"
)


def normalize_dwh(src: dict) -> dict:
    """Fill defaults of a DWH status source."""
    try:
        stale = max(1.0, float(src.get("stale_hours") or 24))
    except (TypeError, ValueError) as exc:
        raise AppError("cfg_bad_stale") from exc
    return {
        "title": str(src.get("title", "")).strip() or "DWH",
        "server": str(src.get("server", "")).strip(),
        "database": str(src.get("database", "")).strip(),
        "user": str(src.get("user", "")).strip(),
        "password": str(src.get("password", "")),
        "query": str(src.get("query", "")).strip(),
        "stale_hours": stale,
        "code_path": str(src.get("code_path", "")).strip(),
    }


def query_dwh(src: dict, query: str = "", all_rows: bool = False) -> dict:
    """Run a query on one DWH: {"ok", "row", "rows"} or {"ok", "error"}.

    Without an explicit query the status query of the source is used.
    """
    if os.name != "nt":
        return {"ok": False, "error": "Windows only"}
    if not src["server"] or not src["database"]:
        return {"ok": False, "error": "server/database not set"}
    payload = dict(src, query=query or src["query"] or DWH_DEFAULT_QUERY,
                   all=all_rows)
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             _PS_SQL],
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True, timeout=45,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = res.stdout.decode("utf-8-sig", errors="replace").strip()
        return json.loads(out) if out else {
            "ok": False,
            "error": res.stderr.decode("utf-8", "replace")[-300:]}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}


def _refresh_dwh() -> None:
    """Query every configured DWH and keep the results."""
    for idx, src in enumerate(list(CONFIG.get("dwh", []))):
        res = query_dwh(src)
        res["checked"] = now_iso()
        _DWH_STATE[(idx, src["server"], src["database"])] = res


def _dwh_watcher() -> None:
    """Background loop for the DWH status and the DWH comparison."""
    last_compare = 0.0
    while True:
        try:
            _refresh_dwh()
            if time.time() - last_compare >= COMPARE_SECONDS:
                last_compare = time.time()
                run_compare()
        except Exception:  # noqa: BLE001 - keep the loop alive
            log.exception("dwh check failed")
        _DWH_WAKE.wait(DWH_CHECK_SECONDS)
        _DWH_WAKE.clear()


def dwh_state() -> list[dict]:
    """DWH status for the UI (passwords are not sent)."""
    out = []
    for idx, src in enumerate(CONFIG.get("dwh", [])):
        res = _DWH_STATE.get((idx, src["server"], src["database"]), {})
        row = res.get("row") or {}
        out.append({
            "title": src["title"],
            "server": src["server"],
            "database": src["database"],
            "stale_hours": src["stale_hours"],
            "pending": not res,
            "ok": bool(res.get("ok")),
            "error": res.get("error"),
            "last_update": row.get("last_update"),
            "errors": row.get("errors"),
            "running": row.get("running"),
            "checked": res.get("checked"),
        })
    return out


# ------------------------------------------------------ DWH comparison

COMPARE_SECONDS = 600
SCHEMA_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_COMPARE_STATE: dict = {}

_SCHEMA_QUERY = """
SELECT s.name AS sch, o.name AS obj,
       CASE o.type WHEN 'V' THEN 'view' ELSE 'table' END AS typ,
       (SELECT STRING_AGG(CAST(c.name + ' ' + TYPE_NAME(c.user_type_id)
          + CASE
              WHEN TYPE_NAME(c.user_type_id) IN
                   ('varchar', 'char', 'varbinary', 'binary')
                THEN '(' + IIF(c.max_length = -1, 'max',
                               CAST(c.max_length AS varchar(10))) + ')'
              WHEN TYPE_NAME(c.user_type_id) IN ('nvarchar', 'nchar')
                THEN '(' + IIF(c.max_length = -1, 'max',
                               CAST(c.max_length / 2 AS varchar(10))) + ')'
              WHEN TYPE_NAME(c.user_type_id) IN ('decimal', 'numeric')
                THEN '(' + CAST(c.precision AS varchar(5)) + ','
                     + CAST(c.scale AS varchar(5)) + ')'
              ELSE '' END AS nvarchar(max)), '|')
          WITHIN GROUP (ORDER BY c.column_id)
        FROM sys.columns c WHERE c.object_id = o.object_id) AS cols,
       CONVERT(varchar(64),
               HASHBYTES('SHA2_256', OBJECT_DEFINITION(o.object_id)),
               2) AS def_hash
FROM sys.objects o
JOIN sys.schemas s ON s.schema_id = o.schema_id
WHERE o.type IN ('U', 'V') AND s.name IN ({schemas}){ignore}
"""


def compare_settings() -> tuple[list[str], list[str]]:
    """Schemas to compare and LIKE patterns of objects to skip."""
    cmp_cfg = CONFIG.get("schema_compare") or {}
    schemas = [s.strip() for s in
               str(cmp_cfg.get("schemas", "core,mart")).split(",")
               if SCHEMA_NAME_RE.match(s.strip())]
    ignore = [p.strip() for p in str(cmp_cfg.get("ignore", "")).split(",")
              if p.strip()]
    return schemas, ignore


def schema_snapshot(src: dict) -> dict:
    """Objects of the compared schemas: "schema.name" -> description."""
    schemas, ignore = compare_settings()
    if not schemas:
        return {"ok": False, "error": "no schemas"}
    not_like = "".join(
        " AND o.name NOT LIKE N'" + p.replace("'", "''") + "'"
        for p in ignore)
    query = _SCHEMA_QUERY.format(
        schemas=", ".join(f"N'{s}'" for s in schemas), ignore=not_like)
    res = query_dwh(src, query, all_rows=True)
    if not res.get("ok"):
        return res
    objects = {}
    for row in res.get("rows") or []:
        cols = [c for c in (row.get("cols") or "").split("|") if c]
        objects[f"{row['sch']}.{row['obj']}"] = {
            "type": row["typ"], "cols": cols, "def": row.get("def_hash")}
    return {"ok": True, "objects": objects}


def _col_map(cols: list[str]) -> dict[str, str]:
    """"name type" items -> {name: type}."""
    out = {}
    for item in cols:
        name, _, typ = item.partition(" ")
        out[name] = typ
    return out


def diff_schemas(ref: dict, other: dict) -> dict:
    """Differences of two schema snapshots (ref = reference DWH)."""
    only_ref = sorted(k for k in ref if k not in other)
    only_other = sorted(k for k in other if k not in ref)
    columns, definitions = [], []
    for key in sorted(k for k in ref if k in other):
        a, b = _col_map(ref[key]["cols"]), _col_map(other[key]["cols"])
        added = [f"{n} {a[n]}" for n in a if n not in b]
        removed = [f"{n} {b[n]}" for n in b if n not in a]
        changed = [f"{n}: {b[n]} → {a[n]}" for n in a
                   if n in b and a[n] != b[n]]
        if added or removed or changed:
            columns.append({"name": key, "type": ref[key]["type"],
                            "added": added, "removed": removed,
                            "changed": changed})
        elif (ref[key]["type"] == "view"
              and ref[key]["def"] != other[key]["def"]):
            definitions.append(key)

    def describe(keys: list[str], snap: dict) -> list[dict]:
        return [{"name": k, "type": snap[k]["type"]} for k in keys]

    total = (len(only_ref) + len(only_other) + len(columns)
             + len(definitions))
    return {"only_ref": describe(only_ref, ref),
            "only_other": describe(only_other, other),
            "columns": columns, "definitions": definitions,
            "total": total}


def _git(path: str, *args: str, strip: bool = True) -> str:
    """Run git in a repository (also on a network share).

    strip=False keeps the output intact: in "git status --porcelain"
    the leading space is part of the status code.
    """
    res = subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", path, *args],
        capture_output=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if res.returncode:
        raise OSError(res.stderr.decode("utf-8", "replace").strip()
                      or f"git {' '.join(args)} failed")
    out = res.stdout.decode("utf-8", "replace")
    return out.strip() if strip else out


def git_info(path: str) -> dict:
    """Current commit of a working copy."""
    if not path:
        return {"ok": False, "error": "no path"}
    try:
        line = _git(path, "log", "-1", "--format=%H%x1f%cI%x1f%s%x1f%an")
        sha, date, subject, author = line.split("\x1f")
        branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
        dirty = [x for x in _git(path, "status", "--porcelain",
                                 "--untracked-files=no",
                                 strip=False).splitlines() if x]
        return {"ok": True, "sha": sha, "date": date, "subject": subject,
                "author": author, "branch": branch, "dirty": len(dirty)}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}


def compare_commits(ref_path: str, ref_sha: str, sha: str) -> dict:
    """How a commit relates to the reference one (counted in ref repo)."""
    if sha == ref_sha:
        return {"relation": "same"}
    try:
        _git(ref_path, "cat-file", "-e", sha + "^{commit}")
    except (OSError, subprocess.SubprocessError):
        return {"relation": "unknown"}
    try:
        behind = int(_git(ref_path, "rev-list", "--count",
                          f"{sha}..{ref_sha}"))
        ahead = int(_git(ref_path, "rev-list", "--count",
                         f"{ref_sha}..{sha}"))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"relation": "unknown", "error": str(exc)}
    return {"relation": "diverged" if behind and ahead else
            "behind" if behind else "ahead",
            "behind": behind, "ahead": ahead}


def run_compare() -> dict:
    """Compare every DWH with the first one: structure and code."""
    sources = list(CONFIG.get("dwh", []))
    schemas, ignore = compare_settings()
    result: dict = {"checked": now_iso(), "schemas": schemas,
                    "ignore": ignore, "pairs": [], "code": []}
    if len(sources) >= 2:
        snaps = [schema_snapshot(s) for s in sources]
        ref = snaps[0]
        for src, snap in zip(sources[1:], snaps[1:]):
            pair = {"ref": sources[0]["title"], "other": src["title"]}
            if not ref.get("ok"):
                pair["error"] = f"{sources[0]['title']}: {ref.get('error')}"
            elif not snap.get("ok"):
                pair["error"] = f"{src['title']}: {snap.get('error')}"
            else:
                pair.update(diff_schemas(ref["objects"], snap["objects"]))
                pair["count_ref"] = len(ref["objects"])
                pair["count_other"] = len(snap["objects"])
            result["pairs"].append(pair)

    infos = [dict(git_info(s["code_path"]), title=s["title"],
                  path=s["code_path"]) if s["code_path"]
             else {"ok": False, "title": s["title"], "path": "",
                   "error": "no path"}
             for s in sources]
    ref_info = infos[0] if infos else None
    for info in infos[1:]:
        if ref_info and ref_info.get("ok") and info.get("ok"):
            info["compare"] = compare_commits(
                ref_info["path"], ref_info["sha"], info["sha"])
    result["code"] = infos
    _COMPARE_STATE.clear()
    _COMPARE_STATE.update(result)
    return result


def compare_summary() -> dict:
    """Short result of the last comparison for the header."""
    if not _COMPARE_STATE:
        return {"checked": None}
    pairs = _COMPARE_STATE.get("pairs", [])
    code = _COMPARE_STATE.get("code", [])
    rel = [c.get("compare", {}).get("relation") for c in code[1:]
           if c.get("compare")]
    return {
        "checked": _COMPARE_STATE.get("checked"),
        "schema_diffs": sum(p.get("total", 0) for p in pairs),
        "schema_errors": sum(1 for p in pairs if p.get("error")),
        "code_mismatch": sum(1 for r in rel if r != "same"),
        "code_known": len(rel),
        "dirty": sum(c.get("dirty", 0) for c in code if c.get("ok")),
    }


# ----------------------------------------------------------- code sync

def _code_source(index: int) -> dict:
    """DWH source by index (in the full list) with a code folder."""
    sources = CONFIG.get("dwh", [])
    if not 0 <= index < len(sources) or not sources[index]["code_path"]:
        raise AppError("code_no_path")
    return sources[index]


def git_changes(path: str) -> list[dict]:
    """Uncommitted files: [{"path", "code", "untracked"}]."""
    out = _git(path, "-c", "core.quotepath=false", "status",
               "--porcelain=v1", "-z", strip=False)
    items = out.split("\0")
    files, i = [], 0
    while i < len(items):
        entry = items[i]
        i += 1
        if len(entry) < 4:
            continue
        code, name = entry[:2], entry[3:]
        if code[0] in "RC":
            i += 1  # the next item is the old name of a rename
        files.append({"path": name, "code": code.strip() or code,
                      "untracked": code == "??"})
    return files


def _upstream_counts(path: str) -> dict:
    """Commits not pushed / not pulled against the upstream branch."""
    try:
        upstream = _git(path, "rev-parse", "--abbrev-ref",
                        "--symbolic-full-name", "@{u}")
    except (OSError, subprocess.SubprocessError):
        return {"upstream": None, "ahead": None, "behind": None}
    counts = _git(path, "rev-list", "--left-right", "--count",
                  "@{u}...HEAD").split()
    return {"upstream": upstream, "behind": int(counts[0]),
            "ahead": int(counts[1])}


def _remote_web_url(path: str, remote: str = "origin") -> str:
    """Web page of the remote repository (for links), if http(s)."""
    try:
        url = _git(path, "remote", "get-url", remote)
    except (OSError, subprocess.SubprocessError):
        return ""
    url = re.sub(r"//[^/@]+@", "//", url)  # drop credentials, if any
    if not re.match(r"^https?://", url):
        return ""
    return url[:-4] if url.endswith(".git") else url


def act_code_status(body: dict) -> dict:
    """State of the reference working copy and of every target."""
    sources = CONFIG.get("dwh", [])
    if not sources or not sources[0]["code_path"]:
        raise AppError("code_no_path")
    ref = sources[0]
    path = ref["code_path"]
    try:
        _git(path, "fetch", "--quiet", "origin")
        fetched = True
    except (OSError, subprocess.SubprocessError):
        fetched = False
    info = git_info(path)
    if not info.get("ok"):
        raise AppError("code_git_failed", detail=info.get("error"))
    ref_out = dict(info, title=ref["title"], index=0, fetched=fetched,
                   changes=git_changes(path), web=_remote_web_url(path),
                   **_upstream_counts(path))
    targets = []
    for idx, src in enumerate(sources[1:], start=1):
        if not src["code_path"]:
            continue
        t = git_info(src["code_path"])
        item = dict(t, title=src["title"], index=idx)
        if t.get("ok"):
            item["changes"] = [c for c in git_changes(src["code_path"])
                               if not c["untracked"]]
            item["compare"] = compare_commits(path, info["sha"], t["sha"])
            # Is the reference commit already on the branch the target
            # follows? Only then a fast-forward pull brings it there.
            try:
                _git(path, "merge-base", "--is-ancestor", info["sha"],
                     f"origin/{t['branch']}")
                item["ref_on_branch"] = True
            except (OSError, subprocess.SubprocessError):
                item["ref_on_branch"] = False
        targets.append(item)
    return {"ref": ref_out, "targets": targets}


def act_code_commit_push(body: dict) -> dict:
    """Commit chosen files in the reference copy and push the branch."""
    with LOCK:
        src = _code_source(0)
        path = src["code_path"]
        files = [str(f) for f in body.get("files") or []]
        message = str(body.get("message", "")).strip()
        known = {c["path"] for c in git_changes(path)}
        unknown = [f for f in files if f not in known]
        if unknown:
            raise AppError("code_unknown_files", files=unknown)
        committed = None
        try:
            if files:
                if not message:
                    raise AppError("code_no_message")
                _git(path, "add", "--", *files)
                _git(path, "commit", "-m", message, "--", *files)
                committed = _git(path, "rev-parse", "HEAD")
            branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
            if branch == "HEAD":
                raise AppError("code_detached")
            _git(path, "push", "-u", "origin", branch)
        except OSError as exc:
            raise AppError("code_git_failed", detail=str(exc)) from exc
        reg = load_registry()
        journal(reg, "code_pushed", env=src["title"], branch=branch,
                sha=committed or "", files=len(files), message=message)
        save_registry(reg)
        return {"sha": committed, "branch": branch}


def act_code_pull(body: dict) -> dict:
    """Fast-forward a target working copy (git pull --ff-only)."""
    with LOCK:
        idx = int(body.get("index", -1))
        if idx <= 0:
            raise AppError("code_no_path")
        src = _code_source(idx)
        path = src["code_path"]
        dirty = [c for c in git_changes(path) if not c["untracked"]]
        if dirty:
            raise AppError("code_target_dirty", count=len(dirty),
                           files=[c["path"] for c in dirty[:10]])
        before = git_info(path)
        try:
            branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
            if branch == "HEAD":
                raise AppError("code_detached")
            _git(path, "pull", "--ff-only", "origin", branch)
        except OSError as exc:
            raise AppError("code_git_failed", detail=str(exc)) from exc
        after = git_info(path)
        reg = load_registry()
        journal(reg, "code_pulled", env=src["title"], branch=branch,
                old=before.get("sha", ""), new=after.get("sha", ""))
        save_registry(reg)
        return {"old": before.get("sha"), "new": after.get("sha"),
                "branch": branch}


def act_compare_dwh(body: dict) -> dict:
    """Run the comparison now (or return the last one)."""
    if body.get("cached") and _COMPARE_STATE:
        return dict(_COMPARE_STATE)
    with LOCK:
        return run_compare()


# ------------------------------------------------------- nightly tables
#
# Freshness of the source databases and the manual rerun of the nightly
# tables. The logic stays in the external rerun script (its --check --json
# gives the analysis, run_status.json the progress of a run) and in the
# restore watchdog (alert_state.json: active problems); the app only shows
# them and starts the script.

NIGHTLY_CHECK_SECONDS = 300
NIGHTLY_STEP_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_NIGHTLY: dict = {}
_NIGHTLY_WAKE = threading.Event()
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def nightly_cfg() -> dict:
    """Paths of the rerun script, its Python and the watchdog state."""
    cfg = CONFIG.get("nightly") or {}
    hours = cfg.get("restore_hours") or [1, 7, 13, 19]
    return {
        "script": str(cfg.get("script") or "").strip(),
        "python": str(cfg.get("python") or "").strip() or sys.executable,
        "alert_state": str(cfg.get("alert_state") or "").strip(),
        "restore_hours": [int(h) for h in hours],
        "window_minutes": int(cfg.get("window_minutes") or 30),
    }


def pid_alive(pid: Any) -> bool:
    """Is a process with this id still running (Windows)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    code = ctypes.c_ulong()
    kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
    kernel32.CloseHandle(handle)
    return code.value == 259  # STILL_ACTIVE


def _nightly_env() -> dict:
    return dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")


def nightly_check() -> dict:
    """Run the analysis of the rerun script (read only)."""
    cfg = nightly_cfg()
    if not cfg["script"]:
        return {}
    script = Path(cfg["script"])
    try:
        res = subprocess.run(
            [cfg["python"], str(script), "--check", "--json"],
            capture_output=True, timeout=180, cwd=script.parent,
            env=_nightly_env(), creationflags=_NO_WINDOW)
        out = res.stdout.decode("utf-8", "replace").strip()
        if res.returncode or not out:
            err = res.stderr.decode("utf-8", "replace").strip().splitlines()
            data = {"ok": False,
                    "error": (err[-1] if err else f"код {res.returncode}")[:400]}
        else:
            data = dict(json.loads(out.splitlines()[-1]), ok=True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        data = {"ok": False, "error": str(exc)}
    data["checked"] = now_iso()
    _NIGHTLY["check"] = data
    return data


def nightly_alerts(cfg: dict) -> dict:
    """Active problems of the restore watchdog."""
    path = cfg["alert_state"]
    if not path:
        return {"enabled": False}
    try:
        st = Path(path).stat()
        data = load_json(Path(path))
    except (OSError, ValueError) as exc:
        return {"enabled": True, "ok": False, "error": str(exc)}
    active = [{"key": k, "title": v.get("title", k), "first": v.get("first")}
              for k, v in (data.get("active") or {}).items()]
    return {"enabled": True, "ok": True, "active": active,
            "written": datetime.fromtimestamp(st.st_mtime).isoformat(
                timespec="seconds"),
            "restores": data.get("logged_restores") or {}}


def _tail(path: Path, lines: int) -> list[str]:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 64000))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]


def nightly_run_status(cfg: dict, tail: int = 0) -> Optional[dict]:
    """Progress of the last run (run_status.json of the script)."""
    if not cfg["script"]:
        return None
    folder = Path(cfg["script"]).parent
    run = None
    try:
        run = load_json(folder / "run_status.json")
    except (OSError, ValueError):
        pass
    launched = _NIGHTLY.get("launched")
    # The venv python.exe is a launcher: the script runs in a child process
    # with another pid, so a run is matched by its start time instead.
    if launched and (run is None
                     or str(run.get("started") or "") < launched["time"]):
        # Started by the app, but the script has not written its status:
        # either it is still starting or it exited at once (busy, error).
        proc = launched["proc"]
        if proc.poll() is None:
            return {"starting": True, "alive": True, "pid": launched["pid"],
                    "started": launched["time"], "steps": [],
                    "log_tail": []}
        return {"alive": False, "pid": launched["pid"],
                "started": launched["time"], "finished": now_iso(),
                "result": "not_started", "steps": [],
                "log_tail": _tail(folder / "logs" / "app_launch.log", 30)}
    if run is None:
        return None
    run["alive"] = not run.get("finished") and pid_alive(run.get("pid"))
    if not run.get("finished") and not run["alive"]:
        run["result"] = "died"
    if tail and run.get("log"):
        run["log_tail"] = _tail(Path(run["log"]), tail)
    return run


def nightly_state() -> dict:
    """Everything the header lamps and the nightly window need."""
    cfg = nightly_cfg()
    if not cfg["script"] and not cfg["alert_state"]:
        return {"enabled": False}
    run = nightly_run_status(cfg)
    if run:
        run.pop("log_tail", None)
    return {
        "enabled": True,
        "check": _NIGHTLY.get("check"),
        "alerts": nightly_alerts(cfg),
        "run": run,
        "restore_hours": cfg["restore_hours"],
        "window_minutes": cfg["window_minutes"],
    }


def _nightly_watcher() -> None:
    """Background analysis: every 5 minutes and right after a run."""
    last, was_running = 0.0, False
    while True:
        try:
            cfg = nightly_cfg()
            if cfg["script"]:
                run = nightly_run_status(cfg)
                running = bool(run and run.get("alive"))
                if (_NIGHTLY_WAKE.is_set()
                        or time.time() - last >= NIGHTLY_CHECK_SECONDS
                        or (was_running and not running)):
                    _NIGHTLY_WAKE.clear()
                    last = time.time()
                    nightly_check()
                was_running = running
        except Exception:  # noqa: BLE001 - keep the loop alive
            log.exception("nightly check failed")
        _NIGHTLY_WAKE.wait(15)


def act_nightly_check(body: dict) -> dict:
    """Run the analysis now."""
    nightly_check()
    return nightly_state()


def act_nightly_status(body: dict) -> dict:
    """Progress of the current or last run with the end of its log."""
    state = nightly_state()
    if state.get("enabled"):
        full = nightly_run_status(nightly_cfg(), tail=int(body.get("tail")
                                                          or 60))
        state["run"] = full
    return state


def act_nightly_run(body: dict) -> dict:
    """Start the rerun script as an independent process.

    It keeps running when the browser or the app is closed; progress is
    read back from its run_status.json.
    """
    with LOCK:
        cfg = nightly_cfg()
        if not cfg["script"]:
            raise AppError("nightly_not_configured")
        run = nightly_run_status(cfg)
        if run and run.get("alive"):
            raise AppError("nightly_running")
        mode = str(body.get("mode") or "")
        args = ["--yes", "--notify"]
        if mode == "all":
            args.append("--all")
        elif mode == "only":
            steps = [str(s) for s in body.get("steps") or []]
            if not steps or not all(NIGHTLY_STEP_RE.match(s) for s in steps):
                raise AppError("nightly_no_steps")
            args += ["--only", *steps]
        elif mode != "needed":
            raise AppError("nightly_no_steps")
        if body.get("logistics_full"):
            args.append("--logistics-full")
        script = Path(cfg["script"])
        logs = script.parent / "logs"
        logs.mkdir(exist_ok=True)
        out = open(logs / "app_launch.log", "wb")
        try:
            proc = subprocess.Popen(
                [cfg["python"], str(script), *args], cwd=script.parent,
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                env=_nightly_env(),
                creationflags=_NO_WINDOW | getattr(
                    subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        except OSError as exc:
            raise AppError("nightly_start_failed", detail=str(exc)) from exc
        finally:
            out.close()
        _NIGHTLY["launched"] = {"pid": proc.pid, "proc": proc,
                                "time": now_iso()}
        reg = load_registry()
        journal(reg, "nightly_started", mode=mode,
                steps=body.get("steps") or [],
                logistics_full=bool(body.get("logistics_full")))
        save_registry(reg)
        return {"pid": proc.pid}


# ------------------------------------------------------------ scanning

def scan_env(env: str) -> dict[str, str]:
    """PBIP projects of an environment: relative folder -> .pbip name."""
    found: dict[str, str] = {}
    if not ENVS.get(env, {}).get("root"):
        return found
    root = env_root(env)
    if not root.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(root):
        pbips = sorted(f for f in filenames if f.lower().endswith(".pbip"))
        if pbips:
            rel = str(Path(dirpath).relative_to(root))
            if rel != ".":
                found[rel] = pbips[0]
            dirnames[:] = []
            continue
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".")
            and not backup_match(d)
            and d not in (ARCHIVE_DIR_NAME, REPORTS_ARCHIVE_DIR_NAME)
            and Path(dirpath, d) not in (ARCHIVE_ROOT, REPORTS_ARCHIVE_ROOT)
            and not d.lower().endswith((".semanticmodel", ".report"))
        ]
    return found


def _latest(versions: list[dict]) -> Optional[dict]:
    """Highest version entry."""
    if not versions:
        return None
    return max(versions, key=lambda v: version_key(v["version"]))


def _instance_info(env: str, rel: str, pbip: str,
                   versions: list[dict]) -> dict:
    """Status of one report copy in one environment."""
    root = env_root(env) / rel
    digest, mtime, server = cached_project_info(root)
    match = next((v for v in versions if v["hash"] == digest), None)
    latest = _latest(versions)
    label_match = FOLDER_VERSION_RE.search(root.name)
    label = label_match.group(1) if label_match else None
    want = ENVS[env]["server"]
    if match is None:
        status = "changed" if versions else "new"
    elif latest and match["version"] == latest["version"]:
        status = "ok"
    else:
        status = "old"
    return {
        "exists": True,
        "rel": rel,
        "path": str(root),
        "pbip": pbip,
        "hash": digest[:12],
        "mtime": datetime.fromtimestamp(mtime).isoformat(
            timespec="seconds") if mtime else None,
        "version": match["version"] if match else None,
        "status": status,
        "label": label,
        "label_ok": match is None or label == match["version"],
        "server": server,
        "server_ok": server is None or not want or server == want,
        "open": open_status(root, pbip),
    }


def _relink_guess(rel: str, found: dict, reg: dict,
                  env: str) -> Optional[str]:
    """New folder of a copy renamed outside the app, if unambiguous."""
    taken = {r["instances"].get(env) for r in reg["reports"]}
    parent = str(Path(rel).parent).lower()
    old_label = FOLDER_VERSION_RE.sub("", Path(rel).name).lower()
    cands = [
        r for r in found
        if r not in taken and str(Path(r).parent).lower() == parent
        and Path(r).name.lower().startswith(FOLDER_PREFIX)
        and (old_label.startswith(FOLDER_PREFIX)
             or Path(r).name.lower() == old_label)
    ]
    return cands[0] if len(cands) == 1 else None


def _scan_all() -> dict[str, dict[str, str]]:
    """Projects of all environments; an unreachable one gives {}."""
    out = {}
    for env in ENV_ORDER:
        try:
            out[env] = scan_env(env)
        except OSError as exc:
            log.warning("scan %s failed: %s", env, exc)
            out[env] = {}
    return out


def build_state() -> dict:
    """Everything the UI shows on one screen."""
    with LOCK:
        reg = load_registry()
        projects = _scan_all()
        assigned: set = set()
        dirty = False
        for rep in reg["reports"]:
            for env, rel in list(rep["instances"].items()):
                if env not in projects or rel in projects[env]:
                    assigned.add((env, rel))
                    continue
                guess = _relink_guess(rel, projects[env], reg, env)
                if guess:
                    rep["instances"][env] = guess
                    assigned.add((env, guess))
                    journal(reg, "relinked", rep["id"], env,
                            old=rel, new=guess)
                    dirty = True
        if dirty:
            save_registry(reg)

    # Folder hashes are read over the network: outside LOCK, so
    # actions do not wait for them (reg is this call's own copy).
    reports, archived = [], []
    for rep in reg["reports"]:
        versions = reg["versions"].get(rep["id"], [])
        if rep.get("archived"):
            archived.append(_archived_info(rep, versions))
            continue
        instances = {}
        for env, rel in rep["instances"].items():
            if env not in ENVS or not ENVS[env]["root"]:
                continue
            if rel in projects[env]:
                instances[env] = _instance_info(
                    env, rel, projects[env][rel], versions)
            else:
                instances[env] = {"exists": False, "rel": rel,
                                  "path": str(env_root(env) / rel)}
        reports.append({
            "id": rep["id"],
            "name": rep["name"],
            "latest": _latest(versions),
            "versions": sorted(versions,
                               key=lambda v: version_key(v["version"]),
                               reverse=True),
            "instances": instances,
            "service": _service_info(reg, rep, instances),
            "pbi_refresh": report_refresh(reg, rep),
            "prod": reg["prod_transfers"].get(rep["id"], []),
        })

    unassigned = []
    for env in ENV_ORDER:
        ignored = set(reg["ignored"].get(env, []))
        for rel, pbip in projects[env].items():
            if (env, rel) in assigned or rel in ignored:
                continue
            unassigned.append({"env": env, "rel": rel, "pbip": pbip})

    envs = []
    for env in CONFIG["envs"]:
        root = env["root"]
        envs.append(dict(env, configured=bool(root),
                         reachable=bool(root) and Path(root).is_dir(),
                         manual=env["kind"] == "manual"))
    return {
        "envs": envs,
        "reports": reports,
        "archived": archived,
        "unassigned": unassigned,
        "journal": list(reversed(reg["journal"][-80:])),
        "now": now_iso(),
        "version": __version__,
        "repo_url": CONFIG.get("repo_url", ""),
        "dwh": dwh_state(),
        "compare": compare_summary(),
        "nightly": nightly_state(),
        "pbi": pbi_state(),
        "inventory": inventory_brief(),
    }


# ----------------------------------------------------------- actions

def _instance_path(rep: dict, env: str) -> Path:
    """Existing folder of a report copy or AppError."""
    rel = rep["instances"].get(env)
    if not rel:
        raise AppError("no_instance", report=rep["name"], env=env)
    path = env_root(env) / rel
    if not path.is_dir():
        raise AppError("folder_missing", path=str(path))
    return path


def _ensure_closed(path: Path, force: bool) -> None:
    """Refuse to touch a report open in Desktop."""
    pbips = list(path.glob("*.pbip"))
    state = open_status(path, pbips[0].name if pbips else "")
    if state == "yes" or (state == "maybe" and not force):
        raise AppError("report_open" if state == "yes" else "maybe_open",
                       path=str(path))


def _is_project_name(name: str) -> bool:
    """File or folder that belongs to a PBIP project (top level)."""
    name = name.lower()
    return name.endswith(PROJECT_SUFFIXES) or name in PROJECT_EXTRA


def _is_project_item(child: Path) -> bool:
    return _is_project_name(child.name)


def _ignore_foreign(root: Path) -> Any:
    """copytree filter: at the project top level copy only project items."""
    def ignore(src: str, names: list[str]) -> set:
        if Path(src) != root:
            return set()
        return {n for n in names if not _is_project_name(n)}
    return ignore


def _rename_to_version(rep: dict, env: str, ver: str) -> str:
    """Rename the project folder to "pbip <name> v<ver>"; new rel."""
    path = _instance_path(rep, env)
    target = folder_name(rep, ver)
    root = env_root(env)
    if path.name.lower().startswith(FOLDER_PREFIX):
        new = path.with_name(target)
        if new == path:
            return rep["instances"][env]
        if new.exists():
            raise AppError("target_exists", path=str(new))
        try:
            path.rename(new)
        except OSError as exc:
            raise AppError("rename_failed", path=str(path),
                           detail=str(exc)) from exc
    else:
        # Project files lie directly in the report folder: move them
        # into a versioned subfolder, as in the other environments.
        children = list(path.iterdir())
        if not all(_is_project_item(c) for c in children):
            raise AppError("nonstandard_folder", path=str(path))
        new = path / target
        new.mkdir()
        moved = []
        try:
            for child in children:
                child.rename(new / child.name)
                moved.append(child)
        except OSError as exc:
            for child in moved:
                (new / child.name).rename(child)
            new.rmdir()
            raise AppError("rename_failed", path=str(path),
                           detail=str(exc)) from exc
    rel = str(new.relative_to(root))
    rep["instances"][env] = rel
    return rel


def act_fix_version(body: dict) -> dict:
    """Register the current content of a copy as a version."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        env = body["env"]
        path = _instance_path(rep, env)
        _ensure_closed(path, bool(body.get("force")))
        digest, _ = project_hash(path)
        versions = reg["versions"].setdefault(rep["id"], [])
        known = next((v for v in versions if v["hash"] == digest), None)
        if known:
            ver = known["version"]
        else:
            ver = str(body.get("version", "")).strip().lstrip("vV")
            if not VERSION_RE.match(ver):
                raise AppError("bad_version", version=ver)
            if any(v["version"] == ver for v in versions):
                raise AppError("version_exists", version=ver)
            versions.append({"version": ver, "hash": digest,
                             "date": now_iso(), "env": env,
                             "comment": str(body.get("comment", ""))})
        rel = _rename_to_version(rep, env, ver)
        journal(reg, "version_reused" if known else "version_fixed",
                rep["id"], env, version=ver, rel=rel,
                comment=str(body.get("comment", "")))
        save_registry(reg)
        return {"version": ver, "reused": bool(known)}


def act_rename(body: dict) -> dict:
    """Bring the folder name in line with the detected version."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        env = body["env"]
        path = _instance_path(rep, env)
        _ensure_closed(path, bool(body.get("force")))
        digest, _ = project_hash(path)
        versions = reg["versions"].get(rep["id"], [])
        known = next((v for v in versions if v["hash"] == digest), None)
        if not known:
            raise AppError("source_not_versioned")
        rel = _rename_to_version(rep, env, known["version"])
        journal(reg, "renamed", rep["id"], env,
                version=known["version"], rel=rel)
        save_registry(reg)
        return {"rel": rel}


def archive_base(env: str) -> Path:
    """Archive root for an environment.

    An environment on another volume (e.g. a network share of the
    production server) keeps its archive on that volume: moving the old
    copy is then a rename, not a copy over the network plus delete.
    """
    root = env_root(env)
    if root.drive.lower() != ARCHIVE_ROOT.drive.lower():
        return root / ARCHIVE_DIR_NAME
    return ARCHIVE_ROOT


def _prune_archive(report_id: str, env: str) -> None:
    """Keep only the newest archive copies."""
    folder = archive_base(env) / report_id / env
    if not folder.is_dir():
        return
    copies = sorted((p for p in folder.iterdir() if p.is_dir()),
                    key=lambda p: p.name, reverse=True)
    for old in copies[int(CONFIG.get("archive_keep", 10)):]:
        shutil.rmtree(old, ignore_errors=True)


def _backup_label(name: str) -> str:
    """Folder name without version, to match backups of one report."""
    return FOLDER_VERSION_RE.sub("", name).strip().lower()


def _backup_path(old: Path) -> Path:
    """Free sibling name "backup_YYYY-MM-DD_<folder>[ (n)]"."""
    base = f"backup_{datetime.now():%Y-%m-%d}_{old.name}"
    path, n = old.with_name(base), 2
    while path.exists():
        path, n = old.with_name(f"{base} ({n})"), n + 1
    return path


def _prune_backups(folder: Path, name: str) -> list[str]:
    """Keep the newest backups of one report in a folder (FIFO)."""
    label = _backup_label(name)
    found = []
    for child in folder.iterdir():
        match = backup_match(child.name)
        if (match and child.is_dir()
                and _backup_label(match.group("base")) == label):
            found.append(((match.group("date"), child.stat().st_mtime,
                           int(match.group("n") or 1)), child))
    found.sort(key=lambda item: item[0], reverse=True)
    removed = []
    for _, old in found[int(CONFIG.get("backup_keep", 5)):]:
        shutil.rmtree(old, onerror=_force_remove)
        removed.append(str(old))
    return removed


def _copy_one(reg: dict, rep: dict, ver: dict, src: Path,
              env: str, force: bool) -> dict:
    """Copy a version into one environment, archiving the old copy."""
    root = env_root(env)
    root.mkdir(parents=True, exist_ok=True)
    old_rel = rep["instances"].get(env)
    old = root / old_rel if old_rel else None
    if old is not None and not old.is_dir():
        old = None
    if old is not None:
        _ensure_closed(old, force)
    nonstandard = (old is not None
                   and not old.name.lower().startswith(FOLDER_PREFIX))
    if old is None:
        parent = root / safe_name(rep["name"])
    elif nonstandard:
        parent = old
    else:
        parent = old.parent
    final = parent / folder_name(rep, ver["version"])
    if final.exists() and final != old:
        raise AppError("target_exists", path=str(final))

    tmp = root / f"{TMP_PREFIX}{stamp()}"
    try:
        shutil.copytree(src, tmp, ignore=_ignore_foreign(Path(src)))
        if ENVS[env]["server"]:
            write_server(tmp, ENVS[env]["server"])
        digest, _ = project_hash(tmp)
        if digest != ver["hash"]:
            raise AppError("verify_failed", env=env)
    except AppError:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    except OSError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise AppError("copy_failed", env=env, detail=str(exc)) from exc

    archived = None
    backup = bool(ENVS[env].get("backup"))
    if old is not None:
        if backup:
            # Backup in the same folder, next to the current copy.
            archived = _backup_path(old)
        else:
            archived = (archive_base(env) / rep["id"] / env
                        / f"{stamp()} {old.name}")
        archived.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(old), str(archived))
            if backup:
                # Backup time drives the FIFO order within one day.
                os.utime(archived)
        except OSError as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            raise AppError("archive_failed", path=str(old),
                           detail=str(exc)) from exc
    try:
        parent.mkdir(parents=True, exist_ok=True)
        os.rename(tmp, final)
    except OSError as exc:
        if archived is not None and not old.exists():
            shutil.move(str(archived), str(old))
        shutil.rmtree(tmp, ignore_errors=True)
        raise AppError("replace_failed", path=str(final),
                       detail=str(exc)) from exc

    rep["instances"][env] = str(final.relative_to(root))
    pruned = []
    if archived is not None and backup:
        try:
            pruned = _prune_backups(archived.parent, old.name)
        except OSError as exc:
            log.warning("backup prune %s failed: %s", archived.parent, exc)
    else:
        _prune_archive(rep["id"], env)
    if ENVS[env]["kind"] == "manual":
        reg["prod_transfers"].setdefault(rep["id"], []).append(
            {"version": ver["version"], "prepared": now_iso(),
             "confirmed": None})
    journal(reg, "copied", rep["id"], env, version=ver["version"],
            path=str(final),
            archived=str(archived) if archived and not backup else None,
            backup=str(archived) if archived and backup else None,
            pruned=pruned)
    return {"env": env, "ok": True, "path": str(final),
            "archived": str(archived) if archived and not backup else None,
            "backup": str(archived) if archived and backup else None}


def act_copy(body: dict) -> dict:
    """Copy the version of a source copy to the chosen environments."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        src_env = body["from"]
        src = _instance_path(rep, src_env)
        digest, _ = project_hash(src)
        versions = reg["versions"].get(rep["id"], [])
        ver = next((v for v in versions if v["hash"] == digest), None)
        if ver is None:
            raise AppError("source_not_versioned")
        results = []
        for env in body.get("targets", []):
            if env == src_env or env not in ENVS:
                continue
            try:
                results.append(_copy_one(reg, rep, ver, src, env,
                                         bool(body.get("force"))))
            except AppError as exc:
                results.append({"env": env, "ok": False,
                                "code": exc.code, "params": exc.params})
            save_registry(reg)
        return {"version": ver["version"], "results": results}


def act_server(body: dict) -> dict:
    """Switch the server parameter of a copy."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        env = body["env"]
        value = str(body["value"]).strip()
        if not value or '"' in value:
            raise AppError("bad_server", value=value)
        path = _instance_path(rep, env)
        before = read_server(path)
        if not write_server(path, value):
            raise AppError("no_server_param", path=str(path))
        journal(reg, "server", rep["id"], env, old=before, new=value)
        save_registry(reg)
        return {"server": value}


def act_link(body: dict) -> dict:
    """Attach a found project folder to a report (or a new one)."""
    with LOCK:
        reg = load_registry()
        env, rel = body["env"], body["rel"]
        if body.get("new_name"):
            name = str(body["new_name"]).strip()
            rep = {"id": new_report_id(reg, name), "name": name,
                   "instances": {}}
            reg["reports"].append(rep)
        else:
            rep = find_report(reg, body["report"])
        for other in reg["reports"]:
            if other["instances"].get(env) == rel:
                del other["instances"][env]
        rep["instances"][env] = rel
        ign = reg["ignored"].get(env, [])
        if rel in ign:
            ign.remove(rel)
        journal(reg, "linked", rep["id"], env, rel=rel)
        save_registry(reg)
        return {"report": rep["id"]}


def _link_key(rel: str, pbip: str) -> tuple[str, str]:
    """Grouping key and report title of a found folder.

    "autolink_by": "folder" groups by the top folder under the
    environment root (Yuki BI\\pbip -> "Yuki BI"); otherwise by the .pbip
    file name.
    """
    if CONFIG.get("autolink_by") == "folder":
        top = Path(rel).parts[0]
        return top.lower(), top
    return Path(pbip).stem.lower(), Path(pbip).stem


def _pick_candidate(items: list[tuple[str, str]]) -> Optional[tuple]:
    """One folder out of several of one report in one environment.

    Backup copies are skipped; of the rest a folder named exactly "pbip"
    wins. Still ambiguous -> None (left for manual linking).
    """
    if len(items) == 1:
        return items[0]
    rest = [i for i in items if "backup" not in Path(i[0]).name.lower()]
    if len(rest) == 1:
        return rest[0]
    exact = [i for i in rest if Path(i[0]).name.lower() == FOLDER_PREFIX]
    return exact[0] if len(exact) == 1 else None


def act_autolink(body: dict) -> dict:
    """Group found folders into reports (by top folder or .pbip name).

    A folder joins the report that already has a copy with the same key,
    otherwise a new report is created. Ambiguous folders (several of one
    report in one environment) stay unassigned.
    """
    with LOCK:
        reg = load_registry()
        projects = _scan_all()
        by_stem: dict[str, dict] = {}
        for rep in reg["reports"]:
            for env, rel in rep["instances"].items():
                pbip = projects.get(env, {}).get(rel)
                if pbip:
                    by_stem.setdefault(_link_key(rel, pbip)[0], rep)
        taken = {(e, r) for rep in reg["reports"]
                 for e, r in rep["instances"].items()}
        free: dict[tuple, list] = {}
        for env in ENV_ORDER:
            ignored = set(reg["ignored"].get(env, []))
            for rel, pbip in projects[env].items():
                if (env, rel) in taken or rel in ignored:
                    continue
                key, title = _link_key(rel, pbip)
                free.setdefault((key, env), []).append((rel, title))
        linked = 0
        for (stem, env), items in sorted(free.items()):
            picked = _pick_candidate(items)
            if picked is None:
                continue
            rel, title = picked
            rep = by_stem.get(stem)
            if rep is None:
                rep = {"id": new_report_id(reg, title), "name": title,
                       "instances": {}}
                reg["reports"].append(rep)
                by_stem[stem] = rep
            if env in rep["instances"]:
                continue
            rep["instances"][env] = rel
            journal(reg, "linked", rep["id"], env, rel=rel)
            linked += 1
        save_registry(reg)
        return {"linked": linked}


def act_unlink(body: dict) -> dict:
    """Detach a copy from a report (files are not touched)."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        rel = rep["instances"].pop(body["env"], None)
        journal(reg, "unlinked", rep["id"], body["env"], rel=rel)
        save_registry(reg)
        return {}


def act_rename_report(body: dict) -> dict:
    """Change the display name of a report (folders are not touched)."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        name = str(body.get("name", "")).strip()
        if not name:
            raise AppError("bad_name")
        old, rep["name"] = rep["name"], name
        journal(reg, "report_renamed", rep["id"], old=old, new=name)
        save_registry(reg)
        return {}


def act_delete_report(body: dict) -> dict:
    """Remove a report without copies from the list."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        if rep["instances"]:
            raise AppError("report_has_copies")
        reg["reports"].remove(rep)
        journal(reg, "report_deleted", rep["id"], name=rep["name"])
        save_registry(reg)
        return {}


# ------------------------------------------- report archive and removal

def reports_archive_base(env: str) -> Path:
    """Where archived reports of an environment are kept.

    Same rule as for version archives: an environment on another volume
    (network share) keeps them on that volume, so archiving is a rename.
    """
    root = env_root(env)
    if root.drive.lower() != REPORTS_ARCHIVE_ROOT.drive.lower():
        return root / REPORTS_ARCHIVE_DIR_NAME
    return REPORTS_ARCHIVE_ROOT


def _archived_info(rep: dict, versions: list[dict]) -> dict:
    """Archived report for the UI."""
    arch = rep["archived"]
    items = []
    for env, item in arch.get("items", {}).items():
        items.append({"env": env, "rel": item["rel"],
                      "stored": item["stored"],
                      "exists": Path(item["stored"]).is_dir()})
    return {"id": rep["id"], "name": rep["name"], "date": arch.get("date"),
            "comment": arch.get("comment", ""), "latest": _latest(versions),
            "items": items}


def _prune_empty_parents(path: Path, stop: Path) -> list[str]:
    """Remove empty folders above path up to stop (exclusive).

    Returns the first parent that was kept because it is not empty.
    """
    kept = []
    stop_s = str(stop).lower().rstrip("\\")
    parent = path.parent
    while (str(parent).lower().startswith(stop_s + "\\")
           and str(parent).lower().rstrip("\\") != stop_s):
        try:
            parent.rmdir()
        except OSError:
            if parent.is_dir():
                kept.append(str(parent))
            break
        parent = parent.parent
    return kept


def _force_remove(func: Any, path: str, _exc: Any) -> None:
    """rmtree helper: clear the read-only flag and retry."""
    os.chmod(path, 0o666)
    func(path)


def _check_confirm(body: dict) -> None:
    """The user must type the confirmation word."""
    if str(body.get("confirm", "")).strip().lower() != DELETE_WORD.lower():
        raise AppError("confirm_word", word=DELETE_WORD)


def _move_all(moves: list[tuple[Path, Path]]) -> None:
    """Move folders one by one; on a failure put the moved ones back."""
    done = []
    try:
        for src, dst in moves:
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
            done.append((src, dst))
    except OSError as exc:
        for src, dst in reversed(done):
            try:
                os.rename(dst, src)
            except OSError:
                log.exception("rollback of %s failed", dst)
        raise AppError("move_failed", path=str(src),
                       detail=str(exc)) from exc


def _remove_folders(folders: list[tuple[Path, Path]]) -> tuple[list, list]:
    """Delete folders (path, stop for empty-parent cleanup).

    Every folder is first renamed next to itself: a folder open in
    Desktop or Explorer fails here, before anything is deleted.
    """
    tag = stamp()
    pairs = [(path, path.with_name(f"{DEL_PREFIX}{tag}_{i}"))
             for i, (path, _stop) in enumerate(folders)]
    _move_all(pairs)
    removed, kept = [], []
    for (path, stop), (_src, tmp) in zip(folders, pairs):
        shutil.rmtree(tmp, onerror=_force_remove)
        removed.append(str(path))
        kept += _prune_empty_parents(path, stop)
    return removed, kept


def _archive_stop(stored: Path, rel: str) -> Path:
    """Archive base of a stored copy: <base>/<stamp name>/<env>/<rel>."""
    return stored.parents[len(Path(rel).parts) + 1]


def act_archive_report(body: dict) -> dict:
    """Move every copy of a report into the reports archive."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        if rep.get("archived"):
            raise AppError("already_archived")
        tag = f"{stamp()} {safe_name(rep['name'])}"
        moves, items = [], {}
        for env, rel in rep["instances"].items():
            if env not in ENVS or not ENVS[env]["root"]:
                continue
            path = env_root(env) / rel
            if not path.is_dir():
                continue
            _ensure_closed(path, bool(body.get("force")))
            dst = reports_archive_base(env) / tag / env / rel
            if dst.exists():
                raise AppError("target_exists", path=str(dst))
            moves.append((path, dst, env))
            items[env] = {"rel": rel, "stored": str(dst)}
        _move_all([(src, dst) for src, dst, _env in moves])
        kept = []
        for src, _dst, env in moves:
            kept += _prune_empty_parents(src, env_root(env))
        rep["archived"] = {"date": now_iso(), "items": items,
                           "comment": str(body.get("comment", "")).strip()}
        rep["instances"] = {}
        journal(reg, "report_archived", rep["id"], name=rep["name"],
                envs=sorted(items), kept=kept)
        save_registry(reg)
        return {"moved": len(moves), "kept": kept}


def act_restore_report(body: dict) -> dict:
    """Bring an archived report back to its environment folders."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        arch = rep.get("archived")
        if not arch:
            raise AppError("not_archived")
        moves, instances, skipped = [], {}, []
        for env, item in arch.get("items", {}).items():
            stored = Path(item["stored"])
            if env not in ENVS or not ENVS[env]["root"]:
                skipped.append(env)
                continue
            if not stored.is_dir():
                raise AppError("folder_missing", path=str(stored))
            dst = env_root(env) / item["rel"]
            if dst.exists():
                raise AppError("target_exists", path=str(dst))
            moves.append((stored, dst))
            instances[env] = item["rel"]
        _move_all(moves)
        for env, rel in instances.items():
            stored = Path(arch["items"][env]["stored"])
            _prune_empty_parents(stored, _archive_stop(stored, rel))
        rep["instances"] = instances
        if skipped:
            arch["items"] = {e: arch["items"][e] for e in skipped}
        else:
            del rep["archived"]
        journal(reg, "report_restored", rep["id"], name=rep["name"],
                envs=sorted(instances))
        save_registry(reg)
        return {"restored": len(moves), "skipped": skipped}


def act_remove_report(body: dict) -> dict:
    """Delete a report from disk in every environment (or its archive).

    Removes the project folders of all copies (or the archived copies),
    the version archives of the report and the report itself from the
    registry. Requires the confirmation word.
    """
    with LOCK:
        _check_confirm(body)
        reg = load_registry()
        rep = find_report(reg, body["report"])
        folders: list[tuple[Path, Path]] = []
        arch = rep.get("archived")
        if arch:
            for env, item in arch.get("items", {}).items():
                stored = Path(item["stored"])
                if stored.is_dir():
                    folders.append((stored,
                                    _archive_stop(stored, item["rel"])))
        else:
            for env, rel in rep["instances"].items():
                if env not in ENVS or not ENVS[env]["root"]:
                    continue
                path = env_root(env) / rel
                if path.is_dir():
                    _ensure_closed(path, bool(body.get("force")))
                    folders.append((path, env_root(env)))
        removed, kept = _remove_folders(folders)
        for env in ENV_ORDER:
            if not ENVS[env]["root"]:
                continue
            try:
                old = archive_base(env) / rep["id"]
                if old.is_dir():
                    shutil.rmtree(old, onerror=_force_remove)
            except OSError as exc:
                log.warning("version archive of %s/%s: %s",
                            rep["id"], env, exc)
        reg["reports"].remove(rep)
        reg["versions"].pop(rep["id"], None)
        reg["prod_transfers"].pop(rep["id"], None)
        journal(reg, "report_removed", rep["id"], name=rep["name"],
                removed=removed, kept=kept, from_archive=bool(arch))
        save_registry(reg)
        return {"removed": removed, "kept": kept}


def act_ignore(body: dict) -> dict:
    """Hide a found project folder from the list."""
    with LOCK:
        reg = load_registry()
        ign = reg["ignored"].setdefault(body["env"], [])
        if body["rel"] not in ign:
            ign.append(body["rel"])
        journal(reg, "ignored", "", body["env"], rel=body["rel"])
        save_registry(reg)
        return {}


def act_prod_confirm(body: dict) -> dict:
    """Mark that a prepared package was moved to its server by hand."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        items = reg["prod_transfers"].setdefault(rep["id"], [])
        ver = str(body["version"])
        entry = next((t for t in reversed(items)
                      if t["version"] == ver and not t["confirmed"]), None)
        if entry is None:
            entry = {"version": ver, "prepared": None, "confirmed": None}
            items.append(entry)
        entry["confirmed"] = now_iso()
        journal(reg, "prod_confirmed", rep["id"], body.get("env", ""),
                version=ver)
        save_registry(reg)
        return {}


def act_open(body: dict) -> dict:
    """Open the folder in Explorer or the report in Desktop."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        path = _instance_path(rep, body["env"])
    if body.get("what") == "report":
        if ENVS[body["env"]]["prod"]:
            raise AppError("prod_no_desktop", env=body["env"])
        pbips = list(path.glob("*.pbip"))
        if not pbips:
            raise AppError("folder_missing", path=str(path))
        os.startfile(pbips[0])
    else:
        os.startfile(path)
    return {}


def act_open_path(body: dict) -> dict:
    """Open an environment root or an archive in Explorer."""
    key = str(body.get("key"))
    if key == "archive":
        path = ARCHIVE_ROOT
    elif key.startswith("archive:"):
        path = archive_base(key.split(":", 1)[1])
    elif key == "reports_archive":
        path = REPORTS_ARCHIVE_ROOT
    elif key.startswith("stored:"):
        path = Path(key.split(":", 1)[1])
        stored = {it["stored"] for r in load_registry()["reports"]
                  for it in (r.get("archived") or {}).get("items",
                                                          {}).values()}
        if str(path) not in stored or not path.is_dir():
            raise AppError("folder_missing", path=str(path))
    else:
        path = env_root(key)
    try:
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)
    except OSError as exc:
        raise AppError("path_unreachable", path=str(path),
                       detail=str(exc)) from exc
    return {}


def act_get_config(body: dict) -> dict:
    """Current settings plus facts about this computer."""
    try:
        ips = sorted({
            a for a in socket.gethostbyname_ex(socket.gethostname())[2]
            if not a.startswith("127.")})
    except OSError:
        ips = []
    domain = os.environ.get("USERDOMAIN", "")
    user = getpass.getuser()
    public = dict(CONFIG)
    public["dwh"] = [dict(s, password="", has_password=bool(s["password"]))
                     for s in CONFIG.get("dwh", [])]
    return {
        "config": public,
        "info": {
            "computer": socket.gethostname(),
            "user": f"{domain}\\{user}" if domain else user,
            "ips": ips,
            "app_dir": str(APP_DIR),
            "archive_default": str(APP_DIR / "archive"),
            "reports_archive_default": str(APP_DIR / "archived_reports"),
            "version": __version__,
            "pbi": AUTH.status(),
        },
    }


def act_save_config(body: dict) -> dict:
    """Validate, save and apply settings from the settings screen."""
    with LOCK:
        raw_cfg = body.get("config") or {}
        saved = CONFIG.get("dwh", [])
        for idx, src in enumerate(raw_cfg.get("dwh", [])):
            # Empty password field = keep the stored one for that login.
            if (not src.get("password") and idx < len(saved)
                    and saved[idx]["user"] == str(src.get("user", ""))
                    .strip()):
                src["password"] = saved[idx]["password"]
        cfg = validate_config(raw_cfg)
        old_port = CONFIG.get("port")
        write_json(CONFIG_FILE, cfg)
        apply_config(cfg)
        reg = load_registry()
        journal(reg, "config_saved", envs=[e["code"] for e in cfg["envs"]])
        save_registry(reg)
        _DWH_STATE.clear()
        _DWH_WAKE.set()
        return {"restart": cfg["port"] != old_port}


def act_test_dwh(body: dict) -> dict:
    """Run the status query of a DWH from the settings screen."""
    src = normalize_dwh(body.get("dwh") or {})
    if not src["password"] and body.get("index") is not None:
        # The page never gets saved passwords; reuse the stored one.
        saved = CONFIG.get("dwh", [])
        idx = int(body["index"])
        if 0 <= idx < len(saved) and saved[idx]["user"] == src["user"]:
            src["password"] = saved[idx]["password"]
    return query_dwh(src)


def act_refresh_dwh(body: dict) -> dict:
    """Query the DWH status now."""
    _refresh_dwh()
    return {"dwh": dwh_state()}


def act_test_path(body: dict) -> dict:
    """Check that a folder exists, is writable, and count reports in it."""
    env = normalize_env(body.get("env") or {})
    root = env["root"]
    if not root:
        return {"ok": False, "code": "path_empty"}
    path = Path(root)
    try:
        if not path.is_dir():
            return {"ok": False, "code": "path_not_found", "path": root}
        probe = path / f"{TMP_PREFIX}probe_{os.getpid()}.txt"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        count = 0
        for _dirpath, dirnames, filenames in os.walk(path):
            if any(f.lower().endswith(".pbip") for f in filenames):
                count += 1
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames
                               if not d.startswith(".")
                               and d not in (ARCHIVE_DIR_NAME,
                                             REPORTS_ARCHIVE_DIR_NAME)]
        return {"ok": True, "path": root, "reports": count}
    except PermissionError as exc:
        return {"ok": False, "code": "path_no_write", "path": root,
                "detail": str(exc)}
    except OSError as exc:
        return {"ok": False, "code": "path_unreachable", "path": root,
                "detail": str(exc)}


# ------------------------------------------------------ Power BI Service
#
# reg["service"][report_id][env] = {
#   "workspace_id", "workspace", "report_id", "model_id", "name",
#   "published": {"version", "hash", "date", "user", "refresh"},
#   "check": {"date", "hash", "version", "server", "diff", "refresh",
#             "error"}}
# "hash" is pbi.content_hash of the normalised definition files: the
# same function for the local folder and for what getDefinition returns.

JOBS: dict[str, dict] = {}
_JOB_LOCK = threading.Lock()
_SNAP_CACHE: dict[str, tuple[dict, str]] = {}


def pbi_envs() -> list[str]:
    """Environments published to Power BI Service."""
    return [c for c in ENV_ORDER if ENVS[c].get("pbi_publish")]


def _local_content(root: Path) -> tuple[dict, str]:
    """Content map and hash of a local project, cached by its hash."""
    digest, _, _ = cached_project_info(root)
    key = digest + "|" + SERVER_RE.pattern
    cached = _SNAP_CACHE.get(key)
    if cached is None:
        _, _, cmap = pbi.local_snapshot(root, SERVER_RE)
        cached = (cmap, pbi.content_hash(cmap))
        if len(_SNAP_CACHE) > 400:
            _SNAP_CACHE.clear()
        _SNAP_CACHE[key] = cached
    return cached


def _service_info(reg: dict, rep: dict, instances: dict) -> dict:
    """What the UI shows about the published copies of a report."""
    out = {}
    entries = reg["service"].get(rep["id"], {})
    for env in pbi_envs():
        entry = entries.get(env) or {}
        check = entry.get("check") or {}
        if check.get("hash") and check.get("hv") != pbi.HASH_VERSION:
            # Made by an older comparison: "not checked" until the
            # recheck at start-up (or "Сверить") replaces it.
            check = {k: v for k, v in check.items()
                     if k not in ("hash", "version", "diff")}
        inst = instances.get(env)
        name = entry.get("name")
        if (name is None and not entry.get("report_id")
                and _own_workspace(env) and inst and inst.get("exists")):
            pbip = str(inst.get("pbip") or "")
            name = pbip[:-len(".pbip")] if pbip.lower().endswith(
                ".pbip") else rep["name"]
        info = {
            "linked": bool(entry.get("report_id")),
            "workspace": entry.get("workspace")
            or ENVS[env]["pbi_workspace"],
            "workspace_id": entry.get("workspace_id"),
            "report_id": entry.get("report_id"),
            "name": name,
            "published": entry.get("published"),
            "check": check or None,
            "local_same": None,
        }
        want = ENVS[env]["server"]
        server_ok = (not want or check.get("server") is None
                     or check.get("server") == want)
        if inst and inst.get("exists") and check.get("hash"):
            try:
                _, local_hash = _local_content(env_root(env) / inst["rel"])
                # Same content but another server = another environment's
                # copy (test and prod differ only by the server).
                info["local_same"] = (local_hash == check["hash"]
                                      and server_ok)
            except (OSError, pbi.PbiError) as exc:
                log.warning("local content %s %s: %s", rep["id"], env, exc)
        out[env] = info
    _shared_targets(entries, out)
    _app_targets(reg, entries, out)
    return out


def _utc(stamp_: str) -> Optional[datetime]:
    """Aware UTC time of an ISO stamp; naive stamps are local time."""
    if not stamp_:
        return None
    try:
        dt = datetime.fromisoformat(str(stamp_).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc)


def _app_targets(reg: dict, entries: dict, out: dict) -> None:
    """The Power BI app holding each published report and whether the
    app was updated after the last publication into that report."""
    apps = (reg.get("service_apps") or {}).get("apps") or []
    for info in out.values():
        rid = (info["report_id"] or "").lower()
        ws = (info["workspace_id"] or "").lower()
        if not rid:
            continue
        app = (next((a for a in apps if rid in a.get("reports", [])), None)
               or next((a for a in apps if ws
                        and a.get("workspace_id") == ws), None))
        if not app:
            continue
        # Latest publication into this service report from any
        # environment (test and prod may share one report).
        pubs = [_utc((x.get("published") or {}).get("date", ""))
                for x in entries.values()
                if (x.get("report_id") or "").lower() == rid]
        pubs = [d for d in pubs if d]
        updated = _utc(app.get("last_update") or "")
        info["app"] = {
            "id": app.get("id"), "name": app.get("name"),
            "last_update": app.get("last_update"),
            # None - the app's reports are not known.
            "in_app": (rid in app["reports"]) if "reports" in app
            else None,
            "stale": bool(pubs and updated and max(pubs) > updated),
        }


_APPS_TTL = 30.0      # seconds between two reads of the apps list
_apps_read_at = 0.0


def _apps_after_consent() -> None:
    """Read the apps once the new consent has settled at Microsoft."""
    def run() -> None:
        for delay in (5, 15, 40):
            time.sleep(delay)
            if not refresh_apps(force=True).get("error"):
                return
    threading.Thread(target=run, daemon=True).start()


AUTH.on_consent = _apps_after_consent


def refresh_apps(force: bool = False) -> dict:
    """Read the apps list from the service into the registry."""
    global _apps_read_at
    if not force and time.time() - _apps_read_at < _APPS_TTL:
        with LOCK:
            return load_registry()["service_apps"]
    _apps_read_at = time.time()
    if not AUTH.status()["signed_in"]:
        return {}
    try:
        data = {"date": now_iso(), "apps": FAB.apps(), "error": None}
    except pbi.PbiError as exc:
        log.warning("apps: %s", exc)
        data = {"date": now_iso(), "apps": None,
                "error": {"code": exc.code, "params": exc.params}}
    with LOCK:
        reg = load_registry()
        if data["apps"] is None:      # keep the last good list
            data["apps"] = reg["service_apps"].get("apps") or []
        reg["service_apps"] = data
        save_registry(reg)
    return data


def _shared_targets(entries: dict, out: dict) -> None:
    """Environments published into the same service report.

    Several environments may update one report (one link for users):
    "source" is the environment whose publication is in the service now
    (the latest own publication whose content is still there),
    "shared_with" the other environments bound to the same report.
    """
    for env, info in out.items():
        rid = info["report_id"]
        if not rid:
            continue
        same = [e for e, x in entries.items()
                if x.get("report_id") == rid and e in ENVS]
        info["shared_with"] = [e for e in same if e != env]
        info["shared_prod"] = any(ENVS[e]["prod"] for e in same)
        check = info.get("check") or {}
        info["source"] = None
        cands = []
        for e in same:
            pub = entries[e].get("published") or {}
            want = ENVS[e]["server"]
            if (check.get("hash") and pub.get("hash") == check["hash"]
                    and (not want or check.get("server") in (None, want))):
                cands.append((pub.get("seq", 0.0), pub.get("date", ""), e))
        if cands:
            info["source"] = max(cands)[2]


def pbi_state() -> dict:
    """Sign-in state and running jobs for the top bar."""
    with _JOB_LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j["started"])[-5:]
        jobs = [dict(j, items=list(j["items"])) for j in jobs]
    return {"envs": pbi_envs(), "auth": AUTH.status(), "jobs": jobs}


def _job_start(kind: str, tasks: list[dict],
               worker: Any) -> dict:
    """Run tasks one by one in a background thread; one job at a time."""
    with _JOB_LOCK:
        if any(j["status"] == "running" for j in JOBS.values()):
            raise AppError("pbi_busy")
        job = {"id": f"{kind}-{stamp()}-{len(JOBS)}", "kind": kind,
               "status": "running", "started": now_iso(),
               "finished": None, "total": len(tasks), "items": []}
        JOBS[job["id"]] = job
        while len(JOBS) > 20:
            JOBS.pop(min(JOBS, key=lambda k: JOBS[k]["started"]))

    def run() -> None:
        for task in tasks:
            item = dict(task, ok=None, step="", error=None)
            with _JOB_LOCK:
                job["items"].append(item)
            try:
                item.update(worker(task, item))
                item["ok"] = True
            except (AppError, pbi.PbiError) as exc:
                item["ok"] = False
                item["error"] = {"code": exc.code, "params": exc.params}
            except Exception as exc:  # noqa: BLE001 - shown in the UI
                log.exception("%s %s failed", kind, task)
                item["ok"] = False
                item["error"] = {"code": "internal",
                                 "params": {"detail": str(exc)}}
            item["step"] = ""
        # A publication makes the app out of date: read the apps again.
        try:
            refresh_apps(force=True)
        except Exception:  # noqa: BLE001 - only a hint for the UI
            log.exception("apps after %s", kind)
        with _JOB_LOCK:
            job["status"] = ("done" if all(i["ok"] for i in job["items"])
                             else "partial" if any(i["ok"]
                                                   for i in job["items"])
                             else "error")
            job["finished"] = now_iso()

    threading.Thread(target=run, daemon=True).start()
    return {"job": job["id"]}


def _entry(reg: dict, rid: str, env: str) -> dict:
    return reg["service"].setdefault(rid, {}).setdefault(env, {})


def _workspace(env: str, entry: Optional[dict] = None,
               chosen: str = "") -> tuple[str, str]:
    """Workspace of a report copy: chosen > linked > environment default."""
    if env not in pbi_envs():
        raise AppError("pbi_no_workspace", env=env)
    if chosen:
        return FAB.resolve_workspace(chosen)
    if entry and entry.get("workspace_id"):
        return entry["workspace_id"], entry.get("workspace") or ""
    if not ENVS[env].get("pbi_workspace"):
        raise AppError("pbi_pick_workspace", env=env)
    return FAB.resolve_workspace(ENVS[env]["pbi_workspace"])


def _check_one(rid: str, env: str, item: Optional[dict] = None,
               defs: Optional[tuple[dict, dict]] = None,
               same: bool = False) -> dict:
    """Read the published definition and find which version it is.

    defs - (model, report) files already read from the service. same -
    the line diff found nothing between the service and the folder of
    env: that folder counts as the published content.
    """
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, rid)
        entry = dict(_entry(reg, rid, env))
        insts = dict(rep["instances"])
        versions = list(reg["versions"].get(rid, []))
    if not entry.get("report_id") or not entry.get("model_id"):
        raise AppError("pbi_not_linked", report=rep["name"], env=env)
    ws = entry["workspace_id"]
    if item is not None:
        item["step"] = "read"
    if defs is None:
        model = FAB.get_definition(ws, "SemanticModel", entry["model_id"])
        report = FAB.get_definition(ws, "Report", entry["report_id"])
    else:
        model, report = defs
    remote = pbi.content_map(model, report, SERVER_RE)
    remote_hash = pbi.content_hash(remote)
    if same and env in insts and ENVS.get(env, {}).get("root"):
        try:
            remote_hash = _local_content(env_root(env) / insts[env])[1]
        except (OSError, pbi.PbiError):
            pass

    # Which version is it: compare with every local copy of the report.
    # Each environment sharing the service report gets its own diff.
    found, diffs = None, {}
    for env2, rel in insts.items():
        if env2 not in ENVS or not ENVS[env2]["root"]:
            continue
        root = env_root(env2) / rel
        if not root.is_dir():
            continue
        try:
            cmap, chash = _local_content(root)
        except (OSError, pbi.PbiError):
            continue
        digest, _ = project_hash(root)
        ver = next((v["version"] for v in versions
                    if v["hash"] == digest), None)
        if chash == remote_hash and ver and found is None:
            found = ver
        if chash != remote_hash:
            diffs[env2] = pbi.diff_maps(cmap, remote)
    pub = entry.get("published") or {}
    if (found is None and pub.get("hash") == remote_hash
            and pub.get("hv") == pbi.HASH_VERSION):
        found = pub.get("version")
    refresh = None
    try:
        refresh = FAB.last_refresh(ws, entry["model_id"])
    except pbi.PbiError as exc:
        refresh = {"status": "unknown", "error": exc.code}
    check = {"date": now_iso(), "hash": remote_hash, "version": found,
             "hv": pbi.HASH_VERSION,
             "server": pbi.read_param(model, SERVER_RE),
             "refresh": refresh, "error": None}
    with LOCK:
        reg = load_registry()
        for env2, other in reg["service"].get(rid, {}).items():
            if other.get("report_id") == entry["report_id"]:
                other["check"] = dict(check, diff=diffs.get(env2))
        save_registry(reg)
    return {"version": found, "same": env not in diffs}


def _service_definition(rid: str, env: str) -> tuple[dict, dict, dict]:
    """(report, registry entry, (model files, report files)) from the
    service for the linked copy of an environment."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, rid)
        entry = dict(_entry(reg, rid, env))
    if not entry.get("report_id") or not entry.get("model_id"):
        raise AppError("pbi_not_linked", report=rep["name"], env=env)
    ws = entry["workspace_id"]
    model = FAB.get_definition(ws, "SemanticModel", entry["model_id"])
    report = FAB.get_definition(ws, "Report", entry["report_id"])
    return rep, entry, (model, report)


def act_pbi_diff(body: dict) -> dict:
    """Line by line: what the service copy has that the folder has not."""
    rid, env = str(body["report"]), str(body["env"])
    AUTH.token()
    rep, entry, remote = _service_definition(rid, env)
    path = _instance_path(rep, env)
    model, report, _ = pbi.local_snapshot(path, SERVER_RE)
    units = pbi.diff_units((model, report), remote, SERVER_RE)
    for unit in units:
        unit["label"] = pbi.unit_label(unit["item"])
    if not units:
        # Nothing to show: the stored "other content" is stale or noise.
        try:
            _check_one(rid, env, defs=remote, same=True)
        except (AppError, pbi.PbiError) as exc:
            log.warning("recheck after empty diff %s %s: %s", rid, env, exc)
    web = any(k.lower().endswith("model.tmdl")
              and b"WebModelingEdit" in v for k, v in remote[0].items())
    return {"units": units, "path": str(path),
            "workspace": entry.get("workspace"),
            "server": pbi.read_param(remote[0], SERVER_RE),
            "want_server": ENVS[env]["server"] or None,
            "web_edit": web}


def act_pbi_download(body: dict) -> dict:
    """Replace the folder of an environment with the service copy, or
    take only the chosen differences ("units": ids from pbi_diff).

    The old folder goes to the archive (or a backup next to it), as on a
    copy between environments; the new content is not a version yet.
    """
    rid, env = str(body["report"]), str(body["env"])
    units = [str(u) for u in body.get("units") or []]
    applied: list[str] = []
    if ENVS[env]["prod"] and not body.get("confirm_prod"):
        raise AppError("pbi_prod_confirm", env=env)
    AUTH.token()
    rep, entry, remote = _service_definition(rid, env)
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, rid)
        old = _instance_path(rep, env)
        _ensure_closed(old, bool(body.get("force")))
        root = env_root(env)
        tmp = root / f"{TMP_PREFIX}{stamp()}"
        try:
            shutil.copytree(old, tmp, ignore=_ignore_foreign(old))
            model_dir, report_dir = pbi.project_items(tmp)
            if units:
                applied = pbi.apply_units(model_dir, report_dir, remote,
                                          units, SERVER_RE)
            else:
                pbi.apply_definition(model_dir, report_dir, remote)
            if ENVS[env]["server"]:
                write_server(tmp, ENVS[env]["server"])
            model, report, cmap = pbi.local_snapshot(tmp, SERVER_RE)
            if units:
                left = {u["id"] for u in pbi.diff_units(
                    (model, report), remote, SERVER_RE)}
                ok = not left & set(applied)
            else:
                ok = pbi.content_hash(cmap) == pbi.content_hash(
                    pbi.content_map(*remote, SERVER_RE))
            if not ok:
                raise AppError("verify_failed", env=env)
        except (AppError, pbi.PbiError):
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        except OSError as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            raise AppError("copy_failed", env=env, detail=str(exc)) from exc
        backup = bool(ENVS[env].get("backup"))
        archived = (_backup_path(old) if backup else
                    archive_base(env) / rep["id"] / env
                    / f"{stamp()} {old.name}")
        archived.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(old), str(archived))
            if backup:
                os.utime(archived)
        except OSError as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            raise AppError("archive_failed", path=str(old),
                           detail=str(exc)) from exc
        try:
            os.rename(tmp, old)
        except OSError as exc:
            if not old.exists():
                shutil.move(str(archived), str(old))
            shutil.rmtree(tmp, ignore_errors=True)
            raise AppError("replace_failed", path=str(old),
                           detail=str(exc)) from exc
        if backup:
            try:
                _prune_backups(archived.parent, old.name)
            except OSError as exc:
                log.warning("backup prune %s failed: %s",
                            archived.parent, exc)
        else:
            _prune_archive(rep["id"], env)
        journal(reg, "pbi_downloaded", rid, env, path=str(old),
                workspace=entry.get("workspace"),
                units=len(applied) if units else None,
                archived=None if backup else str(archived),
                backup=str(archived) if backup else None)
        save_registry(reg)
    return {"path": str(old), "archived": str(archived), "backup": backup,
            "units": len(applied) if units else None}


def _publish_one(task: dict, item: dict) -> dict:
    """Publish the copy of one environment to its workspace."""
    rid, env = task["report"], task["env"]
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, rid)
        path = _instance_path(rep, env)
        digest, _ = project_hash(path)
        ver = next((v for v in reg["versions"].get(rid, [])
                    if v["hash"] == digest), None)
        if ver is None:
            raise AppError("source_not_versioned")
        entry = dict(_entry(reg, rid, env))
    item["step"] = "prepare"
    # An environment with its own workspace needs no link: an unlinked
    # report is created there anew.
    if not entry.get("workspace_id") and not _own_workspace(env):
        raise AppError("pbi_not_linked", report=rep["name"], env=env)
    _publish_guard(rid, env, entry)
    ws_id, ws_name = _workspace(env, entry)
    model_files, report_files, cmap = pbi.local_snapshot(path, SERVER_RE)
    pbips = sorted(path.glob("*.pbip"))
    name = entry.get("name") or (pbips[0].stem if pbips else rep["name"])
    model_id, report_id = entry.get("model_id"), entry.get("report_id")
    refresh = bool(task.get("refresh"))

    item["step"] = "model"
    if model_id:
        FAB.update_definition(ws_id, "SemanticModel", model_id,
                              model_files, allow_purge=refresh)
    else:
        model_id = FAB.create(ws_id, "SemanticModel", name, model_files)
    report_files = dict(report_files)
    report_files["definition.pbir"] = pbi.report_pbir(model_id)
    item["step"] = "report"
    if report_id:
        FAB.update_definition(ws_id, "Report", report_id, report_files)
    else:
        report_id = FAB.create(ws_id, "Report", name, report_files)

    refreshed = None
    if refresh:
        # Through the queue: one at a time, not inside a restore window.
        mid = str(model_id).lower()
        enqueue_refresh([mid], {mid: {
            "id": mid, "kind": "model", "name": name, "workspace": ws_name,
            "workspace_id": str(ws_id).lower(), "history": None}})
        refreshed = "queued"
    with LOCK:
        reg = load_registry()
        e = _entry(reg, rid, env)
        e.update({"workspace_id": ws_id, "workspace": ws_name,
                  "model_id": model_id, "report_id": report_id,
                  "name": name})
        e["published"] = {"version": ver["version"],
                          "hash": pbi.content_hash(cmap),
                          "hv": pbi.HASH_VERSION,
                          "date": now_iso(), "seq": time.time(),
                          "user": AUTH.status()["user"],
                          "refresh": refreshed}
        journal(reg, "pbi_published", rid, env, version=ver["version"],
                workspace=ws_name, refresh=refreshed,
                created=not entry.get("report_id"))
        save_registry(reg)
    # Read back what the service stored: proves the version by content.
    item["step"] = "verify"
    try:
        chk = _check_one(rid, env)
    except (AppError, pbi.PbiError) as exc:
        chk = {"error": {"code": exc.code, "params": exc.params}}
    return {"version": ver["version"], "refresh": refreshed,
            "verify": chk, "workspace_id": ws_id, "workspace": ws_name}


def _check_task(task: dict, item: dict) -> dict:
    return _check_one(task["report"], task["env"], item)


def act_pbi_login(body: dict) -> dict:
    """Start the device code sign-in (stage "pbi": API consent)."""
    stage = str(body.get("stage") or "fabric")
    if stage not in ("fabric", "pbi") + pbi.EXTRA_STAGES:
        stage = "fabric"
    if stage != "fabric" and not AUTH.status()["signed_in"]:
        raise pbi.PbiError("pbi_not_signed_in")
    return AUTH.start_login(stage)


def act_pbi_logout(body: dict) -> dict:
    """Forget the stored sign-in."""
    AUTH.logout()
    return {}


def act_pbi_status(body: dict) -> dict:
    AUTH.probe_pbi()
    # Extra permissions: is a token for them given (admin consent in
    # Entra is enough, then no extra sign-in is needed)?
    if AUTH.status()["signed_in"]:
        for stage in pbi.EXTRA_STAGES:
            try:
                AUTH.token(stage)
                AUTH.consent[stage] = True
            except pbi.PbiError as exc:
                AUTH.consent[stage] = False
                log.info("extra permission %s: %s", stage, exc.code)
    return pbi_state()


def act_pbi_apps(body: dict) -> dict:
    """Read the apps again (after an app was updated in the service)."""
    data = refresh_apps(force=bool(body.get("force")))
    return {"date": data.get("date"), "error": data.get("error")}


def act_pbi_items(body: dict) -> dict:
    """Reports and models of an environment's workspace, for linking."""
    env = body["env"]
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        entry = dict(_entry(reg, rep["id"], env))
        # Another environment already bound to a report: suggest the same
        # one (test and prod may update one report - one link).
        bound = reg["service"].get(rep["id"], {})
        sibling = next((x for e, x in bound.items()
                        if e != env and x.get("report_id") and e in ENVS
                        and ENVS[e]["prod"] == ENVS.get(env, {}).get("prod")),
                       {})
        try:
            path = _instance_path(rep, env)
            pbips = sorted(path.glob("*.pbip"))
            names = [p.stem for p in pbips]
            names += [p.name[:-len(".Report")] for p in path.iterdir()
                      if p.name.lower().endswith(".report")]
        except AppError:
            names = []
    names.append(rep["name"])
    low = [n.lower() for n in names]
    if env not in pbi_envs():
        raise AppError("pbi_no_workspace", env=env)
    spaces = [{"id": w["id"], "name": w.get("displayName", "")}
              for w in FAB.workspaces()]
    locked = _locked_ws(env)
    if locked:
        spaces = [w for w in spaces
                  if w["id"].lower() == str(locked[0]).lower()]
        body = dict(body, workspace_id=locked[0])
    chosen = str(body.get("workspace_id") or "")
    if not chosen and entry.get("workspace_id"):
        chosen = entry["workspace_id"]
    if not chosen and sibling.get("workspace_id"):
        chosen = sibling["workspace_id"]
    if not chosen and ENVS[env].get("pbi_workspace"):
        chosen = FAB.resolve_workspace(ENVS[env]["pbi_workspace"])[0]
    if not chosen:
        # One workspace per report: the one named like the report.
        hit = next((w for n in low for w in spaces
                    if w["name"].strip().lower() == n), None)
        chosen = hit["id"] if hit else ""
    ws = next((w for w in spaces if w["id"] == chosen), None)
    reports, models = [], []
    if ws:
        reports = [{"id": i["id"], "name": i.get("displayName", "")}
                   for i in FAB.items(ws["id"], "Report")]
        models = [{"id": i["id"], "name": i.get("displayName", "")}
                  for i in FAB.items(ws["id"], "SemanticModel")]

    def guess(items: list[dict]) -> Optional[str]:
        for n in low:
            hits = [i for i in items if i["name"].lower() == n]
            if len(hits) == 1:
                return hits[0]["id"]
        return None

    hint = {"report_id": None, "model_id": None, "env": None}
    if ws and sibling.get("workspace_id") == ws["id"]:
        hint = {"report_id": sibling.get("report_id"),
                "model_id": sibling.get("model_id"),
                "env": next(e for e, x in reg["service"][rep["id"]].items()
                            if x is sibling)}
    return {"workspace": ws,
            "locked": bool(locked),
            "sibling": hint,
            "workspaces": sorted(spaces, key=lambda w: w["name"].lower()),
            "reports": sorted(reports, key=lambda i: i["name"].lower()),
            "models": sorted(models, key=lambda i: i["name"].lower()),
            "guess": {"report_id": guess(reports),
                      "model_id": guess(models)},
            "linked": {"report_id": entry.get("report_id"),
                       "model_id": entry.get("model_id")},
            "new_name": names[0] if names else rep["name"]}


def act_pbi_link(body: dict) -> dict:
    """Bind a report copy to existing service items (or to "create")."""
    env = body["env"]
    ws_id, ws_name = _workspace(env, None,
                                str(body.get("workspace_id") or ""))
    report_id = str(body.get("report_id") or "")
    model_id = str(body.get("model_id") or "")
    if bool(report_id) != bool(model_id):
        raise AppError("pbi_link_pair")
    for value in (report_id, model_id):
        if value and not pbi.GUID_RE.match(value):
            raise AppError("cfg_bad_guid", value=value)
    locked = _locked_ws(env)
    if locked and str(ws_id).lower() != str(locked[0]).lower():
        raise AppError("pbi_ws_locked", env=env, workspace=locked[1],
                       linked=ws_name)
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        other = _prod_mix(reg["service"].get(rep["id"], {}), env,
                          report_id, model_id)
        if other:
            raise AppError("pbi_link_prod_mix", env=env, other=other)
        e = _entry(reg, rep["id"], env)
        e.update({"workspace_id": ws_id, "workspace": ws_name,
                  "report_id": report_id or None,
                  "model_id": model_id or None,
                  "name": str(body.get("name") or "").strip() or None})
        e.pop("check", None)
        journal(reg, "pbi_linked", rep["id"], env, workspace=ws_name,
                new=not report_id)
        save_registry(reg)
    return {}


def act_pbi_unlink(body: dict) -> dict:
    """Forget the service items of a report copy (nothing is deleted)."""
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, body["report"])
        reg["service"].get(rep["id"], {}).pop(body["env"], None)
        journal(reg, "pbi_unlinked", rep["id"], body["env"])
        save_registry(reg)
    return {}


def _own_workspace(env: str) -> bool:
    """A non-prod environment with a workspace in the settings: it
    publishes only there (see _locked_ws), unlinked reports as new."""
    e = ENVS.get(env) or {}
    return bool(not e.get("prod") and e.get("pbi_workspace"))


def _locked_ws(env: str) -> Optional[tuple[str, str]]:
    """A non-prod environment with a workspace in the settings publishes
    only into that workspace: (id, name), else None."""
    e = ENVS.get(env) or {}
    if e.get("prod") or not e.get("pbi_workspace"):
        return None
    return FAB.resolve_workspace(e["pbi_workspace"])


def _prod_mix(entries: dict, env: str, report_id: Optional[str],
              model_id: Optional[str]) -> Optional[str]:
    """Another environment bound to the same report or model whose
    prod flag differs: a test copy must never land in a prod report."""
    ids = {str(x).lower() for x in (report_id, model_id) if x}
    if not ids or env not in ENVS:
        return None
    for e, x in entries.items():
        if e == env or e not in ENVS or ENVS[e]["prod"] == ENVS[env]["prod"]:
            continue
        if ids & {str(v).lower() for v in (x.get("report_id"),
                                            x.get("model_id")) if v}:
            return e
    return None


def _publish_guard(rid: str, env: str, entry: dict) -> None:
    """Refuse a publication that would leave the environment's lane."""
    with LOCK:
        entries = dict(load_registry()["service"].get(rid, {}))
    other = _prod_mix(entries, env, entry.get("report_id"),
                      entry.get("model_id"))
    if other:
        raise AppError("pbi_shared_prod", env=env, other=other,
                       test=other if ENVS[env]["prod"] else env)
    locked = _locked_ws(env)
    if locked and entry.get("workspace_id") and \
            str(entry["workspace_id"]).lower() != str(locked[0]).lower():
        raise AppError("pbi_ws_locked", env=env, workspace=locked[1],
                       linked=entry.get("workspace") or "")


def _touches_prod(rid: str, env: str) -> bool:
    """Publishing replaces what a production environment publishes."""
    if ENVS[env]["prod"]:
        return True
    with LOCK:
        entries = load_registry()["service"].get(rid, {})
    target = (entries.get(env) or {}).get("report_id")
    return bool(target) and any(
        x.get("report_id") == target and ENVS.get(e, {}).get("prod")
        for e, x in entries.items())


def act_pbi_publish(body: dict) -> dict:
    """Publish report copies: [{report, env}] -> background job."""
    tasks = []
    for t in body.get("tasks", []):
        env = str(t.get("env", ""))
        if env not in pbi_envs():
            raise AppError("pbi_no_workspace", env=env)
        with LOCK:
            entry = dict(_entry(load_registry(), str(t["report"]), env))
        _publish_guard(str(t["report"]), env, entry)
        prod = _touches_prod(str(t["report"]), env)
        if prod and not body.get("confirm_prod"):
            raise AppError("pbi_prod_confirm", env=env)
        tasks.append({"report": str(t["report"]), "env": env,
                      "refresh": bool(body.get("refresh"))})
    if not tasks:
        raise AppError("pbi_nothing")
    AUTH.token()   # fail fast when not signed in
    return _job_start("publish", tasks, _publish_one)


def act_pbi_check(body: dict) -> dict:
    """Compare published copies with the local versions."""
    with LOCK:
        reg = load_registry()
        tasks = []
        for rid, envs in reg["service"].items():
            if body.get("report") and rid != body["report"]:
                continue
            for env, entry in envs.items():
                if (env in pbi_envs() and entry.get("report_id")
                        and (not body.get("env") or env == body["env"])):
                    tasks.append({"report": rid, "env": env})
    if not tasks:
        raise AppError("pbi_nothing_linked")
    AUTH.token()
    return _job_start("check", tasks, _check_task)


def _recheck_stale() -> None:
    """At start-up: check again the copies whose last check was made by
    an older comparison (pbi.HASH_VERSION), so cards do not stay "not
    checked". Only when signed in; failures are left to "Сверить"."""
    time.sleep(20)
    with LOCK:
        reg = load_registry()
        tasks = [{"report": rid, "env": env}
                 for rid, envs in reg["service"].items()
                 for env, x in envs.items()
                 if env in pbi_envs() and x.get("report_id")
                 and (x.get("check") or {}).get("hash")
                 and (x.get("check") or {}).get("hv") != pbi.HASH_VERSION]
    if not tasks:
        return
    try:
        AUTH.token()
        _job_start("check", tasks, _check_task)
        log.info("recheck of %d copies after a comparison change",
                 len(tasks))
    except (AppError, pbi.PbiError) as exc:
        log.warning("recheck at start-up skipped: %s", exc)


def act_pbi_job(body: dict) -> dict:
    with _JOB_LOCK:
        job = JOBS.get(str(body.get("job")))
        if job is None:
            raise AppError("pbi_job_not_found")
        return dict(job, items=[dict(i) for i in job["items"]])


# ------------------------------------------------- connections inventory
#
# What is connected where: every connection the user can see (Fabric
# connections API), every model and dataflow in the user's workspaces
# with its data sources, schedule and last refresh, and what the
# on-premises gateway on YK-10 really did (its report logs). Read only:
# nothing is changed or deleted in the service.

INVENTORY_FILE = APP_DIR / "pbi_inventory.json"
GWLOG_CACHE = APP_DIR / "gateway_logs_cache.json"
INV: dict = {"status": "idle", "step": "", "done": 0, "total": 0,
             "started": None, "finished": None, "error": None}
_INV_LOCK = threading.Lock()
# A connection the gateway used within this many days counts as in use.
LOG_RECENT_DAYS = 45


def _gw_cfg() -> tuple[str, int]:
    c = CONFIG.get("gateway_logs") or {}
    return (str(c.get("dir") or gwlogs.DEFAULT_DIR),
            int(c.get("days") or gwlogs.DEFAULT_DAYS))


def _inv_step(text: str, done: Optional[int] = None,
              total: Optional[int] = None) -> None:
    with _INV_LOCK:
        INV["step"] = text
        if done is not None:
            INV["done"] = done
        if total is not None:
            INV["total"] = total


def _perr(exc: Exception) -> dict:
    if isinstance(exc, (AppError, pbi.PbiError)):
        return {"code": exc.code, "params": exc.params}
    return {"code": "internal", "params": {"detail": str(exc)}}


def _inv_item(kind: str, ws: dict, it: dict) -> dict:
    """One model or dataflow: data sources, schedule, last refresh."""
    m = {"kind": kind, "id": str(it.get("id") or it.get("objectId")
                                 or "").lower(),
         "name": it.get("name") or "",
         "workspace": ws.get("displayName") or "",
         "workspace_id": str(ws.get("id", "")).lower(),
         "personal": str(ws.get("type", "")).lower() == "personal",
         "owner": it.get("configuredBy") or "",
         "refreshable": bool(it.get("isRefreshable", True)),
         "created": it.get("createdDate") or "",
         "sources": [], "history": None, "schedule": None, "errors": []}
    try:
        m["sources"] = FAB.item_sources(ws, kind, m["id"])
    except pbi.PbiError as exc:
        m["errors"].append(_perr(exc))
    if kind == "dataflow":
        # None: not known which dataflows it reads.
        m["upstream"] = None
        try:
            m["upstream"] = FAB.dataflow_upstream(ws, m["id"])
        except pbi.PbiError as exc:
            log.info("upstream dataflows of %s: %s", m["name"], exc)
    try:
        if kind == "dataflow":
            m["history"] = FAB.dataflow_history(ws, m["id"])
            if m["history"] and not m["history"].get("last_ok"):
                # No success in the short history: when the data was
                # last written is the last success.
                try:
                    written = FAB.dataflow_data_time(ws, m["id"])
                except pbi.PbiError as exc:
                    log.info("data time of %s: %s", m["name"], exc)
                    written = None
                if written:
                    m["history"]["last_ok"] = written
                    m["history"]["last_ok_from"] = "data"
        elif m["refreshable"]:
            m["history"] = FAB.refresh_history(ws, m["id"])
            m["schedule"] = FAB.schedule(ws, m["id"])
    except pbi.PbiError as exc:
        m["errors"].append(_perr(exc))
    return m


def _service_part(out: dict) -> tuple[list, list, dict]:
    """Connections, models/dataflows and workspace names from Service."""
    conns: list = []
    models: list = []
    ws_names: dict = {}
    _inv_step("подключения в Power BI Service")
    try:
        conns = FAB.connections()
    except pbi.PbiError as exc:
        out["errors"].append(dict(_perr(exc), where="connections"))
    try:
        out["gateways"] = FAB.gateways()
    except pbi.PbiError as exc:
        log.info("gateways list: %s", exc)
    _inv_step("рабочие области")
    try:
        wss = FAB.workspaces()
    except pbi.PbiError as exc:
        out["errors"].append(dict(_perr(exc), where="workspaces"))
        wss = []
    try:
        AUTH.token("pbi")
    except pbi.PbiError as exc:
        # Without the Power BI API consent only connections are read.
        out["errors"].append(dict(_perr(exc), where="models_all"))
        for ws in wss:
            ws_names[str(ws.get("id", "")).lower()] = ws.get(
                "displayName") or ""
        return conns, models, ws_names
    items = []
    readers: dict = {}
    # Workspaces where it is not known who reads the dataflows.
    unknown_ws: set = set()
    for i, ws in enumerate(wss):
        name = ws.get("displayName") or ""
        ws_names[str(ws.get("id", "")).lower()] = name
        _inv_step("рабочая область «" + name + "»", i, len(wss))
        try:
            for x in FAB.dataflow_readers(ws):
                readers.setdefault(str(x.get("dataflowObjectId")).lower(),
                                   set()).add(
                    str(x.get("datasetObjectId")).lower())
        except pbi.PbiError as exc:
            log.info("dataflow readers of %s: %s", name, exc)
            unknown_ws.add(str(ws.get("id", "")).lower())
        for kind, getter in (("model", FAB.datasets),
                             ("dataflow", FAB.dataflows)):
            try:
                items += [(kind, ws, it) for it in getter(ws)]
            except pbi.PbiError as exc:
                out["errors"].append(dict(_perr(exc), where=kind,
                                          workspace=name))
    _inv_step("модели и потоки данных", 0, len(items))
    with ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(_inv_item, *x) for x in items]
        for n, fut in enumerate(futures, 1):
            models.append(fut.result())
            _inv_step("модели и потоки данных", n, len(items))
    for m in models:
        if m["kind"] != "dataflow":
            continue
        if m.get("upstream") is None:
            unknown_ws.add(m["workspace_id"])
        for up in m.get("upstream") or ():
            readers.setdefault(up, set()).add(m["id"])
    for m in models:
        if m["kind"] == "dataflow":
            # None: readers not known - such a dataflow is never «old».
            m["read_by"] = (None if m["workspace_id"] in unknown_ws
                            else sorted(readers.get(m["id"], ())))
    return conns, models, ws_names


def _norm_name(name: str) -> str:
    return re.sub(r"\W+", "", str(name).lower())


def _registry_names() -> tuple[dict, dict]:
    """{model id: report name} from links, {normalised name: name}."""
    try:
        reg = load_registry()
    except Exception:  # noqa: BLE001 - only a hint
        return {}, {}
    names = {r["id"]: r["name"] for r in reg["reports"]}
    by_model = {}
    for rid, envs in reg.get("service", {}).items():
        for entry in envs.values():
            if entry.get("model_id") and rid in names:
                by_model[str(entry["model_id"]).lower()] = names[rid]
    by_name = {_norm_name(n): n for n in names.values()}
    return by_model, by_name


def _recent(iso: str, days: int) -> bool:
    when = _utc(iso) if iso else None
    if when is None:
        return False
    return (datetime.now(timezone.utc) - when).days < days


def _build_inventory(out: dict, conns: list, models: list,
                     ws_names: dict, logs: Optional[dict]) -> None:
    gw_names = out.get("gateways") or {}
    log_src = (logs or {}).get("sources", {})
    log_ds = (logs or {}).get("datasets", {})
    by_model, by_name = _registry_names()
    model_by_id = {m["id"]: m for m in models}

    def named(ids: list) -> list:
        return [{"id": d, "name": model_by_id.get(d, {}).get("name", "")}
                for d in ids[:30]]

    cl = []
    for c in conns:
        det = c.get("connectionDetails") or {}
        cred = c.get("credentialDetails") or {}
        gid = str(c.get("gatewayId") or "").lower()
        cl.append({"id": str(c.get("id", "")).lower(),
                   "name": c.get("displayName") or "",
                   "type": c.get("connectivityType") or "",
                   "gateway_id": gid, "gateway": gw_names.get(gid, ""),
                   "kind": det.get("type") or "",
                   "path": det.get("path") or "",
                   "credential": cred.get("credentialType") or "",
                   "encryption": cred.get("connectionEncryption") or "",
                   "privacy": c.get("privacyLevel") or "",
                   "used_by": [], "maybe_used_by": [], "log": None})
    by_id = {c["id"]: c for c in cl}
    by_path: dict = {}
    for c in cl:
        by_path.setdefault(gwlogs.path_key(c["path"]), []).append(c)

    for m in models:
        m["report"] = (by_model.get(m["id"])
                       or by_name.get(_norm_name(m["name"]), ""))
        m["log"] = log_ds.get(m["id"])
        ref = {"kind": m["kind"], "id": m["id"], "name": m["name"],
               "workspace": m["workspace"]}
        for s in m["sources"]:
            c = by_id.get(s.get("datasource_id", ""))
            if c is None:
                cands = by_path.get(gwlogs.path_key(s["path"]), [])
                if len(cands) == 1:
                    c = cands[0]
                elif cands:
                    s["candidates"] = [x["id"] for x in cands]
                    for x in cands:
                        if ref not in x["maybe_used_by"]:
                            x["maybe_used_by"].append(ref)
            if c is not None:
                s["connection_id"] = c["id"]
                s["connection"] = c["name"]
                if ref not in c["used_by"]:
                    c["used_by"].append(ref)

    # Failed refreshes point at the source that failed: mark the
    # connection the model uses for it (wrong password and the like).
    for m in models:
        last = (m.get("history") or {}).get("last") or {}
        if str(last.get("status", "")).lower() not in ("failed", "error"):
            continue
        epath = gwlogs.path_key(last.get("error_path", ""))
        err = str(last.get("error", "")) + " " + str(last.get("error_code", ""))
        oauth = bool(re.search(r"OAuth|AADSTS", err))
        if not epath and re.search(r"clusterdetails|PowerPlatformDataflows",
                                   err):
            # The model reads a dataflow and its sign-in to dataflows
            # failed (403): the dataflows connection is the culprit.
            epath = "powerplatformdataflows"
        for s in m["sources"]:
            if not s.get("connection_id"):
                continue
            c = by_id[s["connection_id"]]
            if epath and gwlogs.path_key(s["path"]) != epath:
                continue
            if not epath and oauth and c.get("credential") != "OAuth2":
                continue
            c.setdefault("failing", []).append(
                {"name": m["name"], "workspace": m["workspace"],
                 "code": last.get("error_code", ""),
                 "error": last.get("error", ""),
                 "exact": bool(epath) or oauth})

    seen_paths = set()
    for c in cl:
        key = gwlogs.path_key(c["path"])
        seen_paths.add(key)
        # The logs are of the gateway on YK-10: personal gateways and
        # cloud connections are not in them.
        src = log_src.get(key) if c["type"] == "OnPremisesGateway" else None
        hidden_ds = []
        if src:
            hidden_ds = [d for d in src["datasets"] if d not in model_by_id]
            c["log"] = {"first": src["first"], "last": src["last"],
                        "n": src["n"], "variants": src["variants"],
                        "hidden": len(hidden_ds),
                        "datasets": named(src["datasets"])}
        # The log knows the path, not the connection: its activity keeps
        # a connection only while it is not explained by visible models
        # (models not read, or models outside the user's workspaces).
        unexplained = not models or bool(hidden_ds)
        if c["used_by"]:
            c["status"] = "used"
        elif c["maybe_used_by"]:
            c["status"] = "maybe"
        elif (src and unexplained
              and _recent(src["last"], LOG_RECENT_DAYS)):
            c["status"] = "log"
        elif not models:
            # Models were not read: nothing to say who uses it.
            c["status"] = "unknown"
        else:
            c["status"] = "unused"
        same = [x["name"] for x in by_path.get(key, [])
                if x is not c and x["used_by"]]
        c["same_path_used"] = same[:5]
    out["connections"] = sorted(cl, key=lambda c: (c["status"] != "unused",
                                                   c["name"].lower()))
    out["log_sources"] = sorted(
        (dict(s, key=k, datasets=named(s["datasets"]))
         for k, s in log_src.items() if k not in seen_paths),
        key=lambda s: s["last"], reverse=True)
    out["models"] = sorted(models, key=lambda m: (m["workspace"].lower(),
                                                  m["name"].lower()))
    hidden = []
    for did, d in log_ds.items():
        if did in model_by_id:
            continue
        hidden.append(dict(d, id=did, workspace=ws_names.get(
            d.get("workspace_id", ""), ""), report=by_model.get(did, "")))
    out["hidden_models"] = sorted(hidden, key=lambda d: d["last"],
                                  reverse=True)


def _inventory_scan() -> None:
    out: dict = {"date": now_iso(), "user": "", "errors": [],
                 "signed_in": False, "log": None, "gateways": {},
                 "connections": [], "models": [], "hidden_models": [],
                 "log_sources": []}
    logs = None
    try:
        folder, days = _gw_cfg()
        _inv_step("журналы шлюза")
        logs = gwlogs.summary(Path(folder), days, GWLOG_CACHE, _inv_step)
        out["log"] = {k: logs[k] for k in ("folder", "days", "since",
                                            "until")}
    except Exception as exc:  # noqa: BLE001 - shown in the UI
        log.exception("gateway logs")
        out["errors"].append({"code": "gw_logs", "where": "gateway_logs",
                              "params": {"detail": str(exc)}})
    conns: list = []
    models: list = []
    ws_names: dict = {}
    if AUTH.status()["signed_in"]:
        out["signed_in"] = True
        out["user"] = AUTH.user
        conns, models, ws_names = _service_part(out)
    _build_inventory(out, conns, models, ws_names, logs)
    _keep_known_history(out)
    with _INV_FILE_LOCK:
        write_json(INVENTORY_FILE, out)
    _notify_safe()


def _keep_known_history(out: dict) -> None:
    """Service gives only the last 10-30 refreshes: keep the last success
    and the oldest attempt seen by earlier scans (for the «old» rule).
    History not read this time (API error): the one of the last scan.
    "first_seen": the first scan that saw the item."""
    try:
        prev = {m["id"]: m for m in
                (load_json(INVENTORY_FILE).get("models") or [])}
    except (OSError, ValueError):
        prev = {}
    for m in out.get("models", []):
        pm = prev.get(m["id"]) or {}
        m["first_seen"] = pm.get("first_seen") or out.get("date")
        hist, old = m.get("history"), pm.get("history")
        if hist is None and old and m.get("errors"):
            m["history"] = old
            continue
        if not hist or not old:
            continue
        if not hist.get("last_ok") and old.get("last_ok"):
            hist["last_ok"] = old["last_ok"]
        firsts = [x for x in (hist.get("first"), old.get("first")) if x]
        if firsts:
            hist["first"] = min(firsts, key=lambda x: _utc(x) or
                                datetime.max.replace(tzinfo=timezone.utc))


def _inventory_run() -> None:
    status = "done"
    try:
        _inventory_scan()
    except Exception as exc:  # noqa: BLE001 - shown in the UI
        log.exception("inventory failed")
        status = "error"
        with _INV_LOCK:
            INV["error"] = _perr(exc)
    with _INV_LOCK:
        INV.update(status=status, finished=now_iso(), step="")


def _inventory_payload() -> dict:
    with _INV_LOCK:
        state = dict(INV)
    data = None
    if INVENTORY_FILE.exists():
        try:
            data = load_json(INVENTORY_FILE)
        except (OSError, ValueError):
            data = None
    with _QUEUE_LOCK:
        queue = list(REFRESH_QUEUE)
    return {"state": state, "data": data, "auth": AUTH.status(),
            "old": sorted(old_ids(data)), "stale_days": STALE_DAYS,
            "queue": queue, "running": sorted(_RUNNING),
            "not_waited": sorted(_NOT_WAITED & _RUNNING),
            "paused": QUEUE_PAUSED["on"],
            "window": _in_restore_window(),
            "window_until": _restore_window_end(),
            "parallel": max(1, int(CONFIG.get("refresh_parallel") or 1)),
            "logins": gateway_logins()}


def act_pbi_inventory(body: dict) -> dict:
    """Start reading connections, models and gateway logs."""
    with _INV_LOCK:
        if INV["status"] != "running":
            INV.update(status="running", step="", done=0, total=0,
                       started=now_iso(), finished=None, error=None)
            threading.Thread(target=_inventory_run, daemon=True).start()
    return _inventory_payload()


def act_pbi_inventory_get(body: dict) -> dict:
    return _inventory_payload()


_BRIEF: dict = {"mtime": None, "data": {}}


def inventory_brief() -> dict:
    """Counts for the top bar chip, re-read when the file changes."""
    with _INV_LOCK:
        running = INV["status"] == "running"
    try:
        mtime = INVENTORY_FILE.stat().st_mtime
    except OSError:
        return {"running": running}
    if _BRIEF["mtime"] != mtime:
        try:
            d = load_json(INVENTORY_FILE)
        except (OSError, ValueError):
            return {"running": running}
        failed = 0
        old = old_ids(d)
        for m in d.get("models", []):
            last = (m.get("history") or {}).get("last") or {}
            if str(last.get("status", "")).lower() in ("failed", "error") \
                    and not set_aside(m) and m["id"] not in old:
                failed += 1
        failed += sum(1 for h in d.get("hidden_models", [])
                      if hidden_failed(h))
        _BRIEF.update(mtime=mtime, data={
            "date": d.get("date"),
            "unused": sum(1 for c in d.get("connections", [])
                          if c.get("status") == "unused"),
            "failed": failed})
    return dict(_BRIEF["data"], running=running)


# ------------------------------------------- fixing: password, refresh
#
# New password of gateway connections (all chosen at once, encrypted
# with the gateway key - gateway_crypto), refresh of models and
# dataflows, and the state of refreshes for the report cells. The
# password lives only in the request and the job thread: it is never
# logged, stored or returned.

CRED_ERROR = "DM_GWPipeline_Gateway_InvalidConnectionCredentials"
# Gateway answers that mean the login / password itself was not accepted
# (not: gateway or data source unreachable, timeout).
CRED_REJECTED = re.compile(
    r"InvalidConnectionCredentials|Impersonation|Login failed|"
    r"password|credential|учетн|учётн|парол", re.I)


def cred_rejected(params: dict) -> bool:
    return bool(CRED_REJECTED.search(" ".join(
        str(params.get(k) or "") for k in ("error_code", "message"))))
_INV_FILE_LOCK = threading.Lock()
_INV_CACHE: dict = {"mtime": None, "data": None}
# Watcher generation per item: only the newest watcher of an item counts.
_WATCH_GEN: dict = {}
_WATCH_LOCK = threading.Lock()
# Workspaces of tests and drafts: not "the production" model of a report.
NOT_PROD_WS = re.compile(r"test|dev|demo|draft|technical|sandbox|тест",
                         re.I)


def inventory_data() -> Optional[dict]:
    """The last inventory, cached by file time."""
    try:
        mtime = INVENTORY_FILE.stat().st_mtime
    except OSError:
        return None
    if _INV_CACHE["mtime"] != mtime:
        try:
            _INV_CACHE.update(mtime=mtime, data=load_json(INVENTORY_FILE))
        except (OSError, ValueError):
            return _INV_CACHE["data"]
    return _INV_CACHE["data"]


def _update_inventory_model(model_id: str, **fields: Any) -> None:
    """Change one model in the stored inventory (refresh state)."""
    with _INV_FILE_LOCK:
        data = inventory_data()
        if not data:
            return
        for m in data.get("models", []):
            if m["id"] == model_id:
                old = m.get("history") or {}
                new = fields.get("history")
                if isinstance(new, dict):
                    if not new.get("last_ok") and old.get("last_ok"):
                        new["last_ok"] = old["last_ok"]
                    firsts = [x for x in (new.get("first"), old.get("first"))
                              if x and _utc(x)]
                    if firsts:
                        new["first"] = min(firsts, key=_utc)
                m.update(fields)
        write_json(INVENTORY_FILE, data)


def _ws_of(m: dict) -> dict:
    return {"id": m["workspace_id"],
            "type": "Personal" if m.get("personal") else "Workspace"}


def _watch_refresh(m: dict, since: Optional[str] = None) -> None:
    """Follow a started refresh until it ends (at most 4 hours).

    since: when it was started - an older last refresh in the history is
    the previous one (Service may list the new one a bit later). One
    watcher per item: a newer start (or a cancel) retires the old one,
    which then leaves _RUNNING alone.
    """
    key = m["id"]
    with _WATCH_LOCK:
        gen = _WATCH_GEN.get(key, 0) + 1
        _WATCH_GEN[key] = gen
        _RUNNING.add(key)

    def current() -> bool:
        return _WATCH_GEN.get(key) == gen

    started_at = _utc(since) if since else None
    t0 = time.time()
    try:
        time.sleep(20)
        while current() and time.time() < t0 + 4 * 3600:
            try:
                hist = FAB.item_history(_ws_of(m), m["kind"], m["id"])
            except pbi.PbiError as exc:
                log.warning("refresh watch %s: %s", m["name"], exc)
                time.sleep(60)
                continue
            if not current():
                return
            last = hist.get("last") or {}
            st = str(last.get("status", "")).lower()
            start = _utc(last.get("start") or "")
            if started_at and (start is None or
                               start < started_at - timedelta(minutes=2)):
                # Service does not list our refresh yet.
                if time.time() > t0 + 600:
                    log.warning("refresh of %s not in its history after "
                                "10 min - not followed", m["name"])
                    return
                time.sleep(15)
                continue
            if st not in ("unknown", "inprogress", "notstarted", ""):
                _update_inventory_model(key, history=hist)
                log.info("refresh of %s ended: %s", m["name"],
                         last.get("status"))
                _notify_safe()
                return
            time.sleep(30)
        if current():
            log.warning("refresh of %s still running after 4 h - not "
                        "followed", m["name"])
    finally:
        with _WATCH_LOCK:
            if current():
                _WATCH_GEN.pop(key, None)
                _RUNNING.discard(key)
                _NOT_WAITED.discard(key)
        _QUEUE_WAKE.set()


def _unwatch(key: str) -> None:
    """Stop following an item (cancelled): its watcher retires."""
    with _WATCH_LOCK:
        _WATCH_GEN.pop(key, None)
        _RUNNING.discard(key)
        _NOT_WAITED.discard(key)
    _QUEUE_WAKE.set()


def _claim(mid: str) -> bool:
    """Take a model from the queue for a start (call under _QUEUE_LOCK).
    False when it is not waiting there any more: started or removed."""
    if mid not in REFRESH_QUEUE or mid in _RUNNING:
        return False
    REFRESH_QUEUE.remove(mid)
    _RUNNING.add(mid)
    _save_queue()
    return True


def _start_refresh(m: dict) -> None:
    """Start a refresh claimed with _claim(); the claim is let go when
    the start fails, otherwise the watcher lets it go at the end."""
    since = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        FAB.refresh_item(_ws_of(m), m["kind"], m["id"])
    except BaseException:
        _RUNNING.discard(m["id"])
        _QUEUE_WAKE.set()
        raise
    try:
        hist = dict(m.get("history") or {})
        hist.pop("queue_error", None)
        hist["last"] = {"status": "Unknown", "start": since, "end": None,
                        "type": "ViaApi", "error": "", "error_code": "",
                        "error_path": ""}
        _update_inventory_model(m["id"], history=hist)
    except Exception:  # noqa: BLE001 - the refresh runs anyway
        log.exception("inventory after starting %s", m["name"])
    threading.Thread(target=_watch_refresh, args=(m, since),
                     daemon=True).start()


# Refreshes are queued and started one by one (all at once load the
# gateway and YK-11 too much): at most "refresh_parallel" (1) running,
# none started inside a Yuki-BI restore window.
REFRESH_QUEUE: list[str] = []
QUEUE_PAUSED = {"on": False}
# Running refreshes the queue no longer waits for ("не ждать").
_NOT_WAITED: set = set()
_QUEUE_LOCK = threading.Lock()
_QUEUE_WAKE = threading.Event()
_RUNNING: set = set()
# Queued models the inventory does not know yet (just published).
_QUEUE_EXTRA: dict = {}
QUEUE_FILE = APP_DIR / "pbi_queue.json"


def _in_restore_window() -> bool:
    return _restore_window_end() is not None


def _restore_window_end() -> Optional[str]:
    """"HH:MM" when the current Yuki-BI restore window ends, None outside."""
    cfg = nightly_cfg()
    now = datetime.now()
    half = cfg["window_minutes"]
    for h in cfg["restore_hours"]:
        center = now.replace(hour=h % 24, minute=0, second=0, microsecond=0)
        for c in (center, center + timedelta(days=1),
                  center - timedelta(days=1)):
            if abs((now - c).total_seconds()) <= half * 60:
                return (c + timedelta(minutes=half)).strftime("%H:%M")
    return None


def _queue_worker() -> None:
    while True:
        _QUEUE_WAKE.wait(15)
        _QUEUE_WAKE.clear()
        try:
            parallel = max(1, int(CONFIG.get("refresh_parallel") or 1))
            while True:
                with _QUEUE_LOCK:
                    busy = len(_RUNNING - _NOT_WAITED)
                    if not REFRESH_QUEUE or busy >= parallel \
                            or QUEUE_PAUSED["on"] or _in_restore_window():
                        break
                    mid = REFRESH_QUEUE[0]
                    if not _claim(mid):
                        # Already running (started by hand): not twice.
                        REFRESH_QUEUE.pop(0)
                        _save_queue()
                        continue
                m = _queued_model(mid)
                if m is None:
                    log.warning("queued refresh of %s dropped: not in the "
                                "inventory any more", mid)
                    _RUNNING.discard(mid)
                    continue
                try:
                    _start_refresh(m)
                    log.info("refresh of %s started by the queue",
                             m["name"])
                except (AppError, pbi.PbiError) as exc:
                    log.warning("queued refresh of %s: %s", m["name"], exc)
                    hist = dict(m.get("history") or {})
                    hist["queue_error"] = _perr(exc)
                    _update_inventory_model(mid, history=hist)
        except Exception:  # noqa: BLE001 - the queue keeps going
            log.exception("refresh queue")


def enqueue_refresh(ids: list[str],
                    extra: Optional[dict] = None) -> list[str]:
    """Add models to the refresh queue; returns the ones added.
    extra: {id: model} for models the inventory does not know yet
    (just published)."""
    added = []
    with _QUEUE_LOCK:
        _QUEUE_EXTRA.update(extra or {})
        for mid in ids:
            if mid not in REFRESH_QUEUE and mid not in _RUNNING:
                REFRESH_QUEUE.append(mid)
                added.append(mid)
        _save_queue()
    if added:
        log.info("queued for refresh: %s", ", ".join(
            (_queued_model(x) or {}).get("name") or x for x in added))
    _QUEUE_WAKE.set()
    return added


def _queued_model(mid: str) -> Optional[dict]:
    m = {x["id"]: x for x in
         (inventory_data() or {}).get("models", [])}.get(mid)
    return m or _QUEUE_EXTRA.get(mid)


def _save_queue() -> None:
    """Keep the queue over a restart (call under _QUEUE_LOCK)."""
    try:
        write_json(QUEUE_FILE, {"queue": REFRESH_QUEUE,
                                "paused": QUEUE_PAUSED["on"],
                                "extra": {k: v for k, v in
                                          _QUEUE_EXTRA.items()
                                          if k in REFRESH_QUEUE}})
    except OSError as exc:
        log.warning("refresh queue file: %s", exc)


def _load_queue() -> None:
    try:
        data = load_json(QUEUE_FILE)
    except (OSError, ValueError):
        return
    with _QUEUE_LOCK:
        REFRESH_QUEUE[:] = [str(x) for x in data.get("queue") or []]
        QUEUE_PAUSED["on"] = bool(data.get("paused"))
        _QUEUE_EXTRA.update(data.get("extra") or {})
    if REFRESH_QUEUE:
        log.info("refresh queue restored: %d waiting", len(REFRESH_QUEUE))


def act_pbi_queue_move(body: dict) -> dict:
    """Change the order of the queue: {"id", "action": first / up / down /
    remove / now}. "now" starts it at once - also inside a restore window
    and next to running refreshes (the user's decision)."""
    mid = str(body.get("id") or "").lower()
    action = str(body.get("action") or "")
    if action == "now":
        m = _queued_model(mid)
        if m is None:
            raise AppError("pbi_job_not_found")
        with _QUEUE_LOCK:
            claimed = _claim(mid)
        if not claimed:
            # The queue started it a moment ago (or it was removed).
            raise AppError("pbi_queue_gone")
        try:
            _start_refresh(m)
        except (AppError, pbi.PbiError):
            enqueue_refresh([mid])
            raise
        log.info("refresh of %s started by hand from the queue", m["name"])
        with _QUEUE_LOCK:
            return {"queue": list(REFRESH_QUEUE)}
    with _QUEUE_LOCK:
        if mid in REFRESH_QUEUE:
            i = REFRESH_QUEUE.index(mid)
            REFRESH_QUEUE.pop(i)
            if action == "first":
                REFRESH_QUEUE.insert(0, mid)
            elif action == "up":
                REFRESH_QUEUE.insert(max(0, i - 1), mid)
            elif action == "down":
                REFRESH_QUEUE.insert(i + 1, mid)
            elif action != "remove":
                REFRESH_QUEUE.insert(i, mid)
            _save_queue()
        queue = list(REFRESH_QUEUE)
    return {"queue": queue}


def act_pbi_queue_pause(body: dict) -> dict:
    """Pause / resume the queue: nothing new starts while paused."""
    with _QUEUE_LOCK:
        QUEUE_PAUSED["on"] = bool(body.get("paused"))
        _save_queue()
    _QUEUE_WAKE.set()
    return {"paused": QUEUE_PAUSED["on"]}


def act_pbi_running(body: dict) -> dict:
    """A running refresh: {"id", "action": cancel / pause / nowait}.

    cancel - cancel it in the service; pause - cancel and put it at the
    end of the queue; nowait - the queue stops waiting for it (it goes
    on in the service).
    """
    mid = str(body.get("id") or "").lower()
    action = str(body.get("action") or "")
    if action == "nowait":
        _NOT_WAITED.add(mid)
        _QUEUE_WAKE.set()
        return {}
    m = {x["id"]: x for x in
         (inventory_data() or {}).get("models", [])}.get(mid)
    if m is None:
        raise AppError("pbi_job_not_found")
    try:
        FAB.cancel_refresh(_ws_of(m), m["kind"], m["id"])
    except pbi.PbiError as exc:
        if exc.code == "pbi_nothing_running":
            # Already over: the watcher / next reading shows the result.
            _unwatch(mid)
            if action == "pause":
                enqueue_refresh([mid])
            _QUEUE_WAKE.set()
            return {"over": True}
        if m["kind"] == "model":
            raise AppError("cancel_not_supported",
                           detail=exc.params.get("message")
                           or exc.params.get("error_code") or exc.code) \
                from None
        else:
            raise
    _unwatch(mid)
    hist = dict(m.get("history") or {})
    last = dict(hist.get("last") or {})
    last.update(status="Cancelled", end=now_iso())
    hist["last"] = last
    _update_inventory_model(mid, history=hist)
    if action == "pause":
        enqueue_refresh([mid])
    _QUEUE_WAKE.set()
    return {}


def act_pbi_queue_clear(body: dict) -> dict:
    with _QUEUE_LOCK:
        REFRESH_QUEUE.clear()
        _save_queue()
    return {}


def act_pbi_refresh(body: dict) -> dict:
    """Start refreshes of models / dataflows: {"ids": [...]}."""
    data = inventory_data() or {}
    by_id = {m["id"]: m for m in data.get("models", [])}
    ids = [str(x).lower() for x in body.get("ids") or []]
    if not ids:
        raise AppError("pbi_nothing")
    known = [mid for mid in ids if mid in by_id]
    AUTH.token("pbi")
    if any(by_id[mid]["kind"] == "dataflow" for mid in known):
        try:
            AUTH.token("dataflow")
        except pbi.PbiError as exc:
            if exc.code in ("pbi_consent_required", "pbi_consent_settling"):
                raise AppError("dataflow_consent") from None
            raise
    added = enqueue_refresh(known)
    with _QUEUE_LOCK:
        queue = list(REFRESH_QUEUE)
    return {"queued": added, "queue": queue, "running": sorted(_RUNNING),
            "window": _in_restore_window()}


# ------------------------------------------- refresh of a production model
#
# The button «Обновить данные» in a production cell: first a live check
# of everything the refresh needs (sign-in, the model, its gateway
# connections, the dataflows it reads, the restore window, the daily
# limit), then a start only when nothing blocks, then the page asks
# pbi_prod_refresh_state until Service lists the refresh as running.

# Source kinds that live on YK-11 / file shares: they need a gateway.
NEEDS_GATEWAY = re.compile(r"^(Sql|File|Folder|Oracle|OleDb|Odbc|"
                           r"AnalysisServices|Exchange)$", re.I)
DAILY_LIMIT = 8


def _prod_model(rid: str, env: str) -> dict:
    """Inventory model of a report copy in a production environment."""
    if env not in ENVS:
        raise AppError("env_not_found", env=env)
    if not ENVS[env].get("prod"):
        raise AppError("prod_refresh_not_prod", env=env)
    with LOCK:
        reg = load_registry()
        rep = find_report(reg, rid)
        view = report_refresh(reg, rep).get(env) or {}
    if view.get("candidates"):
        raise AppError("prod_refresh_pick", candidates=view["candidates"])
    if not view.get("id"):
        raise AppError("prod_refresh_no_model")
    m = {x["id"]: x for x in
         (inventory_data() or {}).get("models", [])}.get(view["id"])
    if m is None:
        raise AppError("prod_refresh_no_model")
    return dict(m, report_name=rep["name"])


def _check(out: list, level: str, what: str, text: str = "",
           hint: str = "", **extra: Any) -> None:
    out.append(dict(extra, level=level, what=what, text=text, hint=hint))


def _check_source(s: dict, gateways: dict) -> tuple:
    """(level, text, hint) of one data source of the model, asked live."""
    gid, dsid = s.get("gateway_id") or "", s.get("datasource_id") or ""
    if not gid:
        if NEEDS_GATEWAY.match(s.get("type") or ""):
            return ("error", "не привязан к шлюзу",
                    "Service: модель → Параметры → «Подключения шлюза и "
                    "облака» → выберите подключение шлюза BI_conn")
        return ("info", "облачный источник — проверяется только при "
                "обновлении", "")
    try:
        FAB.datasource_status(gid, dsid)
    except pbi.PbiError as exc:
        p = exc.params
        code = str(p.get("error_code") or exc.code)
        if p.get("status") == 400 and cred_rejected(p):
            return ("error", f"шлюз не принял логин / пароль ({code})",
                    "окно «Подключения» → «Сменить пароль…»")
        if p.get("status") == 400:
            return ("error", f"шлюз не смог подключиться ({code}): "
                    f"{str(p.get('message') or '')[:200]}",
                    "проверьте, что шлюз на YK-10 запущен и сервер "
                    "источника доступен")
        if p.get("status") in (401, 403, 404):
            if gid in gateways:
                return ("warn", "нет прав проверить подключение "
                        f"({p.get('status')})", "")
            return ("warn", "подключение не через шлюз BI_conn — через API "
                    "не проверить", "если обновление упадёт: Service → "
                    "модель → Параметры → «Подключения шлюза и облака»")
        return ("warn", f"не удалось проверить: {code}", "")
    return ("ok", "подключается", "")


def _prod_checks(m: dict) -> list:
    """Live checks before a refresh of a production model."""
    out: list = []
    ws = _ws_of(m)
    # 1. Sign-in to Power BI.
    try:
        AUTH.token("pbi")
    except pbi.PbiError as exc:
        _check(out, "error", "Вход в Power BI", _exc_text(exc),
               "значок «Power BI» вверху → войти")
        return out
    _check(out, "ok", "Вход в Power BI", "выполнен")
    if not m.get("refreshable", True):
        _check(out, "error", "Модель", "Service не обновляет эту модель "
               "(DirectQuery / live или нет данных для обновления)")
        return out
    # 2. The refresh history: running now, today's count.
    try:
        hist = FAB.item_history(ws, m["kind"], m["id"])
    except pbi.PbiError as exc:
        _check(out, "error", "Модель в Service",
               f"не прочитана: {_exc_text(exc)}",
               "нет доступа к рабочей области или модель удалена — "
               "обновите список в окне «Подключения»")
        return out
    last = hist.get("last") or {}
    st = str(last.get("status") or "").lower()
    if st in ("unknown", "inprogress", "notstarted") or m["id"] in _RUNNING:
        _check(out, "error", "Модель в Service", "уже обновляется"
               + (f" (с {_local_hm(last.get('start'))})"
                  if last.get("start") else ""),
               "дождитесь окончания")
    else:
        prev = {"completed": "успешно", "failed": "с ошибкой",
                "cancelled": "отменено", "disabled": "отключено"}.get(
                    st, last.get("status") or "нет")
        text = f"«{m['workspace']}» · {m['name']}; прошлое обновление " \
               f"{prev}" + (f" {_local_hm(last.get('end'))}"
                            if last.get("end") else "")
        if st == "failed":
            cause, todo = _fail_text(dict(m, history=hist))
            _check(out, "warn", "Модель в Service", f"{text}: {cause}", todo)
        else:
            _check(out, "ok", "Модель в Service", text)
    n24 = hist.get("n24")
    if m["kind"] == "model" and n24 is not None:
        if n24 >= DAILY_LIMIT:
            _check(out, "error", "Лимит обновлений",
                   f"за последние 24 ч уже {n24} обновлений — без Premium "
                   f"больше {DAILY_LIMIT} в сутки Service не запустит",
                   "дождитесь, пока самое раннее из них выйдет из 24 ч")
        elif n24 >= DAILY_LIMIT - 2:
            _check(out, "warn", "Лимит обновлений",
                   f"за последние 24 ч уже {n24} из {DAILY_LIMIT} — "
                   "обновления по расписанию тоже тратят лимит")
    # 3. Data sources: the gateway tries each connection now.
    try:
        sources = FAB.item_sources(ws, m["kind"], m["id"])
    except pbi.PbiError as exc:
        sources = m.get("sources") or []
        _check(out, "warn", "Источники", "список не прочитан из Service, "
               f"проверяю по последнему обзору: {_exc_text(exc)}")
    inv = inventory_data() or {}
    gateways = inv.get("gateways") or {}
    names = {c["id"]: c.get("name") or "" for c in inv.get("connections", [])}
    seen = set()
    for s in sources:
        key = (s.get("gateway_id"), s.get("datasource_id"), s.get("path"))
        if key in seen:
            continue
        seen.add(key)
        level, text, hint = _check_source(s, gateways)
        conn = names.get(s.get("datasource_id") or "") or ""
        _check(out, level, "Источник " + (s.get("path") or s.get("type")
                                          or "?"),
               (f"«{conn}»: " if conn else "") + text, hint)
    if not sources:
        _check(out, "warn", "Источники", "Service не вернул ни одного "
               "источника")
    # 4. Dataflows the model reads: their data is what it loads.
    flows = [x for x in inv.get("models", []) if x["kind"] == "dataflow"
             and m["id"] in (x.get("read_by") or ())]
    for f in flows:
        try:
            fh = FAB.item_history(_ws_of(f), "dataflow", f["id"])
        except pbi.PbiError as exc:
            fh = f.get("history") or {}
            log.info("prod check, dataflow %s: %s", f["name"], exc)
        fl = fh.get("last") or {}
        fst = str(fl.get("status") or "").lower()
        what = f"Поток данных «{f['workspace']}» · {f['name']}"
        if fst in ("unknown", "inprogress", "notstarted"):
            _check(out, "warn", what, "сейчас обновляется — модель возьмёт "
                   "его прошлые данные", "лучше дождаться конца потока")
        elif fst in ("failed", "error"):
            _check(out, "warn", what, "последнее обновление с ошибкой — "
                   "модель возьмёт данные на "
                   + (_local_hm(fh.get("last_ok")) or "последний успех"),
                   "сначала почините поток (окно «Подключения»)")
        else:
            _check(out, "ok", what, "обновлён "
                   + (_local_hm(fl.get("end")) or ""))
    # 5. Restore window of Yuki-BI: it kills the sessions on YK-11.
    end = _restore_window_end()
    if end:
        _check(out, "error", "Окно восстановления Yuki-BI",
               f"сейчас идёт (до {end}): SQL-запросы обновления будут "
               "прерваны", "поставьте в очередь — она запустит после окна",
               queue_ok=True)
    else:
        _check(out, "ok", "Окно восстановления Yuki-BI", "сейчас не идёт")
    # 6. The queue: another refresh loading the gateway now.
    with _QUEUE_LOCK:
        busy = [x for x in _RUNNING - _NOT_WAITED if x != m["id"]]
        queued = m["id"] in REFRESH_QUEUE
    if busy:
        others = ", ".join((_queued_model(x) or {}).get("name") or x
                           for x in busy)
        _check(out, "warn", "Очередь обновлений", f"сейчас идёт: {others} "
               "— два обновления сразу грузят шлюз и YK-11")
    if queued:
        _check(out, "info", "Очередь обновлений", "модель стоит в очереди "
               "— при запуске отсюда она из очереди уберётся")
    return out


def _exc_text(exc: Exception) -> str:
    p = getattr(exc, "params", {}) or {}
    return str(p.get("message") or p.get("error_code") or p.get("detail")
               or getattr(exc, "code", "") or exc)


def _local_hm(stamp_: Optional[str]) -> str:
    t = _utc(stamp_ or "")
    return t.astimezone().strftime("%d.%m %H:%M") if t else ""


def _blocking(checks: list) -> tuple[list, bool]:
    """Errors that forbid a start; whether all of them allow the queue."""
    errs = [c for c in checks if c["level"] == "error"]
    return errs, bool(errs) and all(c.get("queue_ok") for c in errs)


def act_pbi_prod_check(body: dict) -> dict:
    """What would stop a refresh of a production model: {"report", "env"}."""
    m = _prod_model(str(body.get("report", "")), str(body.get("env", "")))
    checks = _prod_checks(m)
    errs, queue_ok = _blocking(checks)
    return {"model": _model_view(m, ""), "checks": checks,
            "ok": not errs, "queue_ok": queue_ok,
            "usual": _usual_secs(m)}


def _usual_secs(m: dict) -> Optional[int]:
    secs = sorted((m.get("history") or {}).get("ok_secs") or [])
    return secs[len(secs) // 2] if secs else None


def act_pbi_prod_refresh(body: dict) -> dict:
    """Refresh a production model now: {"report", "env", "queue": bool}.

    The checks run again here - the start goes only when none of them is
    an error. "queue": put it into the queue instead (allowed when the
    only blockers are ones the queue waits out, the restore window).
    """
    rid, env = str(body.get("report", "")), str(body.get("env", ""))
    m = _prod_model(rid, env)
    checks = _prod_checks(m)
    errs, queue_ok = _blocking(checks)
    if body.get("queue"):
        if errs and not queue_ok:
            return {"started": False, "checks": checks, "ok": False,
                    "queue_ok": False}
        enqueue_refresh([m["id"]])
        with LOCK:
            reg = load_registry()
            journal(reg, "pbi_prod_refresh", report=rid, env=env,
                    name=m["name"], workspace=m["workspace"], how="queue")
            save_registry(reg)
        with _QUEUE_LOCK:
            pos = REFRESH_QUEUE.index(m["id"]) + 1 \
                if m["id"] in REFRESH_QUEUE else None
        return {"started": False, "queued": True, "position": pos,
                "checks": checks}
    if errs:
        return {"started": False, "checks": checks, "ok": False,
                "queue_ok": queue_ok}
    with _QUEUE_LOCK:
        if m["id"] in _RUNNING:
            raise AppError("prod_refresh_running")
        if m["id"] in REFRESH_QUEUE:
            REFRESH_QUEUE.remove(m["id"])
            _save_queue()
        _RUNNING.add(m["id"])
    since = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _start_refresh(m)
    log.info("refresh of production model %s started by hand (%s %s)",
             m["name"], rid, env)
    with LOCK:
        reg = load_registry()
        journal(reg, "pbi_prod_refresh", report=rid, env=env,
                name=m["name"], workspace=m["workspace"], how="now")
        save_registry(reg)
    return {"started": True, "id": m["id"], "since": since,
            "checks": checks, "usual": _usual_secs(m)}


def act_pbi_prod_refresh_state(body: dict) -> dict:
    """Did the started refresh get going? {"report", "env", "since"}.

    phase: waiting - Service does not list it yet; running; done;
    failed (with the cause).
    """
    m = _prod_model(str(body.get("report", "")), str(body.get("env", "")))
    since = _utc(str(body.get("since") or ""))
    hist = FAB.item_history(_ws_of(m), m["kind"], m["id"])
    last = hist.get("last") or {}
    start = _utc(last.get("start") or "")
    if since and (start is None or start < since - timedelta(minutes=2)):
        return {"phase": "waiting"}
    st = str(last.get("status") or "").lower()
    if st in ("unknown", "inprogress", "notstarted", ""):
        return {"phase": "running", "start": last.get("start")}
    if st == "completed":
        return {"phase": "done", "end": last.get("end")}
    cause, todo = _fail_text(dict(m, history=hist))
    return {"phase": "failed", "status": last.get("status"),
            "error": last.get("error") or "", "cause": cause, "todo": todo}


def act_pbi_set_password(body: dict) -> dict:
    """New login / password in chosen gateway connections at once.

    body: {"ids": [connection ids], "username", "password",
    "refresh": bool - then refresh the models that failed with a
    credentials error through these connections}.
    """
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    ids = [str(x).lower() for x in body.get("ids") or []]
    if not ids or not username or not password:
        raise AppError("pwd_incomplete")
    data = inventory_data() or {}
    conns = {c["id"]: c for c in data.get("connections", [])}
    tasks = []
    for cid in ids:
        c = conns.get(cid)
        if c is None or c.get("type") != "OnPremisesGateway":
            raise AppError("pwd_bad_connection", connection=cid)
        tasks.append({"kind": "password", "connection": cid,
                      "name": c.get("name") or c.get("path")})
    if body.get("refresh"):
        by_id = {m["id"]: m for m in data.get("models", [])}
        old = old_ids(data)
        seen = set()
        for cid in ids:
            for m in data.get("models", []):
                last = (m.get("history") or {}).get("last") or {}
                if last.get("error_code") != CRED_ERROR or m["id"] in seen \
                        or set_aside(m) or m["id"] in old:
                    continue
                if any(s.get("connection_id") == cid for s in m["sources"]):
                    seen.add(m["id"])
                    tasks.append({"kind": "refresh", "model": m["id"],
                                  "name": by_id[m["id"]]["name"],
                                  "workspace": m["workspace"]})
    AUTH.token("pbi")
    keys: dict = {}
    state = {"password_failed": False, "rejected_by": ""}
    secret = gateway_crypto.credentials_json(username, password)

    def worker(task: dict, item: dict) -> dict:
        if task["kind"] == "refresh":
            if state["password_failed"]:
                raise AppError("pwd_refresh_skipped")
            enqueue_refresh([task["model"]])
            return {"queued": True}
        if state["rejected_by"]:
            # A wrong password would break every other connection too.
            raise AppError("pwd_skipped_rejected",
                           connection=state["rejected_by"])
        c = conns[task["connection"]]
        try:
            gid = c["gateway_id"]
            if gid not in keys:
                keys[gid] = FAB.gateway_key(gid)
            enc = gateway_crypto.encrypt(secret.encode("utf-8"),
                                         keys[gid]["modulus"],
                                         keys[gid]["exponent"])
            FAB.set_credentials(
                gid, c["id"], c.get("credential") or "Windows", enc,
                "Encrypted" if c.get("encryption") == "Encrypted"
                else "NotEncrypted", c.get("privacy") or "Organizational")
        except Exception:
            state["password_failed"] = True
            raise
        log.info("credentials of connection %s changed", task["name"])
        _remember_login(c["id"], username)
        # Service does not check the password - the gateway does, here.
        try:
            FAB.datasource_status(gid, c["id"])
        except pbi.PbiError as exc:
            code = str(exc.params.get("error_code") or "")
            if exc.params.get("status") == 400 and cred_rejected(exc.params):
                state["password_failed"] = True
                state["rejected_by"] = task["name"]
                log.warning("connection %s rejects the new credentials: %s",
                            task["name"], code)
                raise AppError("pwd_rejected", reason=code) from None
            # Gateway or server unreachable, timeout: says nothing about
            # the password - written, not checked.
            log.warning("status of connection %s: %s", task["name"], exc)
            return {"checked": False, "reason": code or exc.code}
        return {"checked": True}

    return _job_start("password", tasks, worker)


# Login (never the password) last written to each gateway connection: the
# API does not return it, so the password window can select by account.
GW_LOGINS = APP_DIR / "gateway_logins.json"
_GW_LOGINS_LOCK = threading.Lock()


def gateway_logins() -> dict:
    try:
        return load_json(GW_LOGINS)
    except (OSError, ValueError):
        return {}


def _remember_login(conn_id: str, username: str) -> None:
    with _GW_LOGINS_LOCK:
        data = gateway_logins()
        data[conn_id] = username
        write_json(GW_LOGINS, data)


def _model_view(m: dict, how: str) -> dict:
    return {"id": m["id"], "name": m["name"], "kind": m["kind"],
            "workspace": m["workspace"], "workspace_id": m["workspace_id"],
            "personal": m.get("personal", False), "how": how,
            "refreshable": m.get("refreshable", True),
            "history": m.get("history"), "schedule": m.get("schedule"),
            "gateway": (m.get("log") or {}).get("refresh")}


def report_refresh(reg: dict, rep: dict) -> dict:
    """Refresh state of the report's model in Service, per environment.

    The model linked for publishing wins; for a production environment
    without a link - the model of the same name outside test workspaces,
    if there is exactly one.
    """
    data = inventory_data()
    if not data:
        return {}
    models = [m for m in data.get("models", []) if m["kind"] == "model"]
    by_id = {m["id"]: m for m in models}
    entries = reg.get("service", {}).get(rep["id"], {})
    out = {}
    for env in ENV_ORDER:
        mid = str((entries.get(env) or {}).get("model_id") or "").lower()
        if mid and mid in by_id:
            out[env] = _model_view(by_id[mid], "link")
            continue
        if not ENVS[env].get("prod"):
            continue
        name = _norm_name(rep["name"])
        cands = [m for m in models if _norm_name(m["name"]) == name
                 and not m.get("personal")
                 and not NOT_PROD_WS.search(m["workspace"])]
        if len(cands) == 1:
            out[env] = _model_view(cands[0], "name")
        elif len(cands) > 1:
            out[env] = {"candidates": [c["workspace"] for c in cands]}
        else:
            out[env] = {"none": True}
    return out


def act_pbi_delete_connections(body: dict) -> dict:
    """Delete connections nobody uses: {"ids": [...]}.

    Only connections the last inventory marked "unused" are accepted;
    every deletion goes to the journal. Gateway connections go through
    the Power BI gateways API, the others through the Fabric API
    (needs Connection.ReadWrite.All).
    """
    ids = [str(x).lower() for x in body.get("ids") or []]
    if not ids:
        raise AppError("pbi_nothing")
    data = inventory_data() or {}
    conns = {c["id"]: c for c in data.get("connections", [])}
    tasks = []
    for cid in ids:
        c = conns.get(cid)
        if c is None or c.get("status") != "unused":
            raise AppError("del_not_unused", connection=(c or {}).get(
                "name") or cid)
        tasks.append({"kind": "delete", "connection": cid,
                      "name": c.get("name") or "", "path": c.get("path"),
                      "type": c.get("type")})
    AUTH.token("pbi")

    def worker(task: dict, item: dict) -> dict:
        c = conns[task["connection"]]
        if c["type"] == "OnPremisesGateway" and c.get("gateway_id"):
            FAB.delete_gateway_datasource(c["gateway_id"], c["id"])
        else:
            FAB.delete_connection(c["id"])
        with LOCK:
            reg = load_registry()
            journal(reg, "pbi_connection_deleted", name=c.get("name") or "",
                    path=c.get("path") or "", type=c.get("type") or "",
                    kind=c.get("kind") or "")
            save_registry(reg)
        with _INV_FILE_LOCK:
            inv = inventory_data()
            if inv:
                inv["connections"] = [x for x in inv.get("connections", [])
                                      if x["id"] != c["id"]]
                write_json(INVENTORY_FILE, inv)
        return {}

    return _job_start("delete", tasks, worker)


def _deletable(data: dict, by_id: dict, ids: list) -> list:
    """Items the delete buttons accept: on the tabs «Старые» or «Тест и
    без расписания» (test workspace / refreshed on request)."""
    old = old_ids(data)
    out = []
    for mid in ids:
        m = by_id.get(mid)
        if m is None or not (mid in old or set_aside(m)):
            raise AppError("del_not_aside", item=(m or {}).get("name") or mid)
        out.append(m)
    return out


def _model_links(reg: dict, mid: str) -> list:
    """Report copies of the program linked to a Service model."""
    names = {r["id"]: r["name"] for r in reg["reports"]}
    return [{"report": rid, "name": names.get(rid, rid), "env": env}
            for rid, envs in reg["service"].items()
            for env, e in (envs or {}).items()
            if str((e or {}).get("model_id") or "").lower() == mid]


def act_pbi_delete_preview(body: dict) -> dict:
    """What deleting {"ids": [...]} would touch.

    Models: Service deletes the reports on a model with it - reports of
    the same name in its workspace (Report.Read.All, needed for the exact
    list, is not asked) and links in this program. Dataflows: readers.
    """
    ids = [str(x).lower() for x in body.get("ids") or []]
    data = inventory_data() or {}
    by_id = {m["id"]: m for m in data.get("models", [])}
    items = _deletable(data, by_id, ids)
    with LOCK:
        reg = load_registry()
    reports: dict = {}
    out = []
    for m in items:
        row = {"id": m["id"], "name": m["name"], "kind": m["kind"],
               "workspace": m["workspace"], "owner": m.get("owner") or ""}
        if m["kind"] == "model":
            ws = m["workspace_id"]
            if ws not in reports and not m.get("personal"):
                try:
                    reports[ws] = [r.get("displayName") or "" for r in
                                   FAB.items(ws, "Report")]
                except pbi.PbiError as exc:
                    log.info("reports of %s: %s", m["workspace"], exc)
                    reports[ws] = None
            names = reports.get(ws)
            row["reports"] = (None if names is None else
                              [n for n in names
                               if _norm_name(n) == _norm_name(m["name"])])
            row["links"] = _model_links(reg, m["id"])
        else:
            row["read_by"] = [by_id[r]["name"] + " · " + by_id[r]["workspace"]
                              for r in m.get("read_by") or ()
                              if r in by_id]
        out.append(row)
    return {"items": out}


def act_pbi_delete_items(body: dict) -> dict:
    """Delete models / dataflows from the tabs «Старые» and «Тест и без
    расписания»: {"ids": [...]}. Every deletion goes to the journal;
    links of this program to a deleted model are dropped."""
    ids = [str(x).lower() for x in body.get("ids") or []]
    if not ids:
        raise AppError("pbi_nothing")
    data = inventory_data() or {}
    by_id = {m["id"]: m for m in data.get("models", [])}
    items = _deletable(data, by_id, ids)
    tasks = [{"kind": "delete", "model": m["id"], "name": m["name"],
              "path": m["workspace"]} for m in items]
    AUTH.token("pbi")
    if any(m["kind"] == "dataflow" for m in items):
        try:
            AUTH.token("dataflow")
        except pbi.PbiError as exc:
            if exc.code in ("pbi_consent_required", "pbi_consent_settling"):
                raise AppError("dataflow_consent") from None
            raise

    def worker(task: dict, item: dict) -> dict:
        m = by_id[task["model"]]
        if m["kind"] == "dataflow":
            FAB.delete_dataflow(_ws_of(m), m["id"])
        else:
            FAB.delete_dataset(_ws_of(m), m["id"])
        with _QUEUE_LOCK:
            if m["id"] in REFRESH_QUEUE:
                REFRESH_QUEUE.remove(m["id"])
                _save_queue()
        last_ok = (m.get("history") or {}).get("last_ok") or ""
        log.info("%s %s (%s) deleted", m["kind"], m["name"], m["workspace"])
        with LOCK:
            reg = load_registry()
            links = _model_links(reg, m["id"])
            for ln in links:
                reg["service"].get(ln["report"], {}).pop(ln["env"], None)
            journal(reg, "pbi_item_deleted", kind=m["kind"], name=m["name"],
                    workspace=m["workspace"], owner=m.get("owner") or "",
                    last_ok=last_ok,
                    links=[f"{ln['name']} ({ln['env']})" for ln in links])
            save_registry(reg)
        with _INV_FILE_LOCK:
            inv = inventory_data()
            if inv:
                inv["models"] = [x for x in inv.get("models", [])
                                 if x["id"] != m["id"]]
                write_json(INVENTORY_FILE, inv)
        return {}

    return _job_start("delete", tasks, worker)


def act_pbi_set_model(body: dict) -> dict:
    """Which Service model shows the refresh state of a report cell.

    {"report", "env", "model_id"} - empty model_id: back to matching by
    name. Only the model is stored; publishing links stay as they are.
    """
    rid, env = str(body.get("report", "")), str(body.get("env", ""))
    if env not in ENVS:
        raise AppError("bad_env", env=env)
    with LOCK:
        reg = load_registry()
        if not any(r["id"] == rid for r in reg["reports"]):
            raise AppError("report_not_found", report=rid)
        entry = reg["service"].setdefault(rid, {}).setdefault(env, {})
        if entry.get("report_id"):
            raise AppError("pbi_model_linked")
        mid = str(body.get("model_id") or "").lower()
        if mid:
            entry["model_id"] = mid
        else:
            entry.pop("model_id", None)
            if not entry:
                reg["service"][rid].pop(env, None)
        save_registry(reg)
    return {}


def _resume_watches() -> None:
    """After a restart: follow refreshes started within 4 hours."""
    data = inventory_data() or {}
    for m in data.get("models", []):
        last = (m.get("history") or {}).get("last") or {}
        if str(last.get("status", "")).lower() != "unknown":
            continue
        start = _utc(last.get("start") or "")
        if start and (datetime.now(timezone.utc) - start).total_seconds()                 < 4 * 3600:
            # Counted as running at once: the queue must not start
            # another one next to it right after the restart.
            _RUNNING.add(m["id"])
            threading.Thread(target=_watch_refresh,
                             args=(m, last.get("start")),
                             daemon=True).start()


def _inventory_timer() -> None:
    """Re-read the inventory now and then while signed in."""
    time.sleep(90)
    while True:
        minutes = int(CONFIG.get("inventory_minutes") or 30)
        # Mornings (refreshes by schedule, alerts until 10:00): 15 min.
        if minutes > 15 and datetime.now().hour < _until_time()[0] + 1:
            minutes = 15
        try:
            age = time.time() - INVENTORY_FILE.stat().st_mtime
        except OSError:
            age = 10 ** 9
        if minutes > 0 and age >= minutes * 60 \
                and AUTH.status()["signed_in"]:
            with _INV_LOCK:
                busy = INV["status"] == "running"
                if not busy:
                    INV.update(status="running", step="", done=0, total=0,
                               started=now_iso(), finished=None,
                               error=None)
            if not busy:
                _inventory_run()
        time.sleep(60)


# ------------------------------------------- Telegram: failed refreshes
#
# After every reading of the inventory (and when a followed refresh
# ends): models of production workspaces whose last refresh failed get
# one message each - only for failures before "refresh_until" (10:00) of
# today. The bot is the one of the nightly tables / ALERTS: token and
# chat from the same .env files.

NOTIFY_STATE = APP_DIR / "pbi_notify_state.json"
TELEGRAM_LIMIT = 3900
_NOTIFY_LOCK = threading.Lock()


def _tg_cfg() -> dict:
    cfg = CONFIG.get("telegram") or {}
    root = APP_DIR.parents[1]
    files = cfg.get("env_files") or [
        str(root / "ALERTS" / ".env"),
        str(root / "updating_tables" / ".env"),
        str(root / "PLAN" / "Python" / ".env")]
    return {"enabled": cfg.get("refresh_alerts", True) is not False,
            "until": str(cfg.get("refresh_until") or "10:00"),
            "env_files": files}


def _tg_credentials() -> tuple[str, str]:
    """TELEGRAM_TOKEN / TELEGRAM_CHAT_ID: environment, then the .env
    files in order (the first one that has a value wins)."""
    vals = {k: os.environ.get(k, "") for k in ("TELEGRAM_TOKEN",
                                                 "TELEGRAM_CHAT_ID")}
    for path in _tg_cfg()["env_files"]:
        try:
            lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            continue
        for line in lines:
            key, sep, val = line.partition("=")
            key = key.strip()
            if sep and key in vals and not vals[key]:
                vals[key] = val.strip().strip('"').strip("'")
    if not vals["TELEGRAM_TOKEN"] or not vals["TELEGRAM_CHAT_ID"]:
        raise AppError("tg_not_configured")
    return vals["TELEGRAM_TOKEN"], vals["TELEGRAM_CHAT_ID"]


def _tg_ssl():
    """TLS context for api.telegram.org.

    On this network the default Windows/OpenSSL check fails ("self-signed
    certificate in chain"); the certifi bundle works (ALERTS uses it).
    Order: "ca_file" in config, certifi module, certifi of the project
    .venv, the default.
    """
    import ssl
    cands = [str((CONFIG.get("telegram") or {}).get("ca_file") or "")]
    try:
        import certifi
        cands.append(certifi.where())
    except ImportError:
        pass
    cands.append(str(APP_DIR.parents[1] / ".venv" / "Lib" / "site-packages"
                     / "certifi" / "cacert.pem"))
    for path in cands:
        if path and Path(path).is_file():
            return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()


def send_telegram(text: str, reply_markup: str = "",
                  reply_to: Optional[dict] = None) -> dict:
    """Send to every chat; returns {chat: id of its first message}.
    reply_to {chat: message id}: the first chunk answers that message."""
    import urllib.parse
    import urllib.request
    token, chat = _tg_credentials()
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks, cur = [], ""
    for block in text.split("\n\n"):
        if cur and len(cur) + len(block) + 2 > TELEGRAM_LIMIT:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{block}" if cur else block
    chunks.append(cur)
    ctx = _tg_ssl()
    sends = [(one, i, chunk) for one in _tg_split(chat)
             for i, chunk in enumerate(chunks)]
    first_ids: dict = {}
    for one, i, chunk in sends:
        params = {"chat_id": one, "text": chunk[:4096],
                  "disable_web_page_preview": "true"}
        if reply_markup and i == len(chunks) - 1:
            params["reply_markup"] = reply_markup
        if i == 0 and (reply_to or {}).get(one):
            params["reply_to_message_id"] = str(reply_to[one])
            params["allow_sending_without_reply"] = "true"
        data = urllib.parse.urlencode(params).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data),
                                        timeout=20, context=ctx) as resp:
                answer = json.loads(resp.read() or b"{}")
            chat_info = (answer.get("result") or {}).get("chat") or {}
            if i == 0:
                first_ids[one] = (answer.get("result") or {}).get(
                    "message_id")
            log.info("telegram: sent, message %s to %s %s",
                     (answer.get("result") or {}).get("message_id"),
                     chat_info.get("type"),
                     chat_info.get("title") or chat_info.get("username")
                     or chat_info.get("first_name") or "")
        except OSError as exc:
            # The token is part of the URL: never put the URL in errors.
            reason = getattr(exc, "reason", exc)
            if hasattr(exc, "read"):
                try:
                    reason = json.loads(exc.read()).get("description",
                                                        reason)
                except (ValueError, OSError):
                    pass
            detail = f"{type(exc).__name__}: {reason}"
            if token in detail:
                detail = type(exc).__name__
            log.warning("telegram: %s", detail)
            raise AppError("tg_failed", detail=detail[:300]) from None
    return first_ids


NET_ERROR_RE = (r"Невозможно соединиться с удаленным сервером|"
                r"Unable to connect to the remote server|"
                r"remote name could not be resolved|"
                r"не удается разрешить удаленное имя|"
                r"connection was closed|соединение было закрыто")


def _fail_text(m: dict) -> tuple[str, str]:
    """Short cause and what to do for a failed refresh (as in the UI)."""
    last = (m.get("history") or {}).get("last") or {}
    err = str(last.get("error") or "")
    code = str(last.get("error_code") or "")
    if re.search(r"CredentialsNotSpecified|NoCredential", code + " " + err):
        return ("учётные данные источника не заданы (часто после «Взять "
                "на себя»)", "настройки модели → «Учетные данные источника "
                "данных» → «Изменить» у каждого источника")
    if code == CRED_ERROR or re.search(r"учетные данные|credential", err,
                                       re.I):
        return ("неверный логин / пароль подключения",
                "Подключения → «Сменить пароль…»")
    if re.search(NET_ERROR_RE, err, re.I):
        return ("сбой сети: шлюз YK-10 не достучался до Power BI",
                "обычно проходит само — следующее обновление по расписанию "
                "или «Обновить»")
    if re.search(r"clusterdetails|PowerPlatformDataflows", err) \
            and re.search(r"TokenExpired|\b40[13]\b|OAuth|AADSTS", err):
        return ("истёк вход OAuth к потокам данных",
                "Управление подключениями → подключение потоков данных → "
                "«Изменить» → «Войти»")
    if re.search(r"OAuth|AADSTS", code + " " + err):
        return ("истёк вход OAuth",
                "настройки модели → «Учетные данные источника данных» → "
                "«Войти»")
    if re.search(r"kill state|transport-level|severe error", err, re.I):
        return ("обновление попало на окно restore Yuki-BI",
                "обновить ещё раз вне окна")
    if re.search(r"timeout|time-out", err, re.I):
        return ("истекло время SQL-запроса", "обновить ещё раз")
    if re.search(r"duplicate value", err, re.I):
        return ("дубли в данных", "найти повтор в источнике")
    if re.search(r"memory|Resource Governing", err, re.I):
        return ("не хватило памяти", "уменьшить модель")
    if m.get("kind") == "dataflow" and not err:
        return ("поток данных не обновился",
                "причина — в журнале обновлений потока")
    return ("ошибка обновления", err[:200] or "см. журнал обновлений")


def _until_time() -> tuple[int, int]:
    try:
        h, mnt = _tg_cfg()["until"].split(":")
        return int(h), int(mnt)
    except ValueError:
        return 10, 0


def notify_refresh_failures(data: Optional[dict]) -> int:
    """Send new refresh failures of today before 10:00; returns count."""
    tg = _tg_cfg()
    if not data or not tg["enabled"]:
        return 0
    uh, um = _until_time()
    now = datetime.now()
    # Only in the morning: until 10:00 plus one scan of grace.
    late = now.hour * 60 + now.minute >= uh * 60 + um + 30
    with _NOTIFY_LOCK:
        # First run: remember the failures there are, send nothing.
        first = not NOTIFY_STATE.exists()
        try:
            state = load_json(NOTIFY_STATE)
        except (OSError, ValueError):
            state = {}
        new, keys = [], {}
        old = old_ids(data)
        for m in data.get("models", []):
            last = (m.get("history") or {}).get("last") or {}
            if str(last.get("status", "")).lower() not in ("failed",
                                                            "error"):
                continue
            if re.search(r"usage metrics", m.get("name", ""), re.I) \
                    or set_aside(m) or m.get("personal") \
                    or m["id"] in old:
                continue
            when = _utc(last.get("end") or last.get("start") or "")
            if when is None:
                continue
            key = when.isoformat()
            if state.get(m["id"]) == key:
                continue
            local = when.astimezone().replace(tzinfo=None)
            if first or late or local.date() != now.date() \
                    or (local.hour, local.minute) >= (uh, um):
                # Not this morning: remember, never send.
                keys[m["id"]] = key
                continue
            new.append((local, m))
            keys[m["id"]] = key
        sent = state.get("_sent") or {}
        cleared = _recovered(data, sent)
        if new:
            new.sort(key=lambda x: x[0])
            parts = [f"⚠ Power BI: {len(new)} "
                     f"{'отчёт не обновился' if len(new) == 1 else 'отчёта не обновились' if len(new) < 5 else 'отчётов не обновились'}"]
            for local, m in new:
                cause, todo = _fail_text(m)
                parts.append(
                    f"«{m['name']}» ({m['workspace']}) — {local:%H:%M}\n"
                    f"Причина: {cause}\nЧто сделать: {todo}")
            parts.append("Подробности и «Обновить» — программа «Версии "
                         "отчётов» → «Подключения».")
            ids = send_telegram("\n\n".join(parts))
            log.info("telegram: %d failed refresh(es) sent", len(new))
            for local, m in new:
                sent[m["id"]] = {"fail": keys[m["id"]], "msg": ids,
                                 "at": local.strftime("%H:%M"),
                                 "cause": _fail_text(m)[0]}
        if cleared:
            _send_all_clear(cleared, sent)
        if keys or first or cleared or new:
            state.update(keys)
            state["_sent"] = sent
            write_json(NOTIFY_STATE, state)
        return len(new)


def _recovered(data: dict, sent: dict) -> list:
    """Models from sent failure messages that refreshed fine afterwards
    (gone ones / older than 2 days are just forgotten)."""
    by_id = {m["id"]: m for m in data.get("models", [])}
    now = datetime.now(timezone.utc)
    out = []
    for mid, info in list(sent.items()):
        fail = _utc(str(info.get("fail") or ""))
        m = by_id.get(mid)
        if fail is None or m is None or now - fail > timedelta(days=2):
            sent.pop(mid, None)
            continue
        last = (m.get("history") or {}).get("last") or {}
        end = _utc(str(last.get("end") or ""))
        if str(last.get("status", "")).lower() == "completed" \
                and end is not None and end > fail:
            out.append((end.astimezone().replace(tzinfo=None), m, info))
    return out


def _send_all_clear(cleared: list, sent: dict) -> None:
    """One "отбой" message per original alert, as a reply to it."""
    groups: dict = {}
    for end, m, info in cleared:
        key = json.dumps(info.get("msg") or {}, sort_keys=True)
        groups.setdefault(key, []).append((end, m, info))
    for key, items in groups.items():
        items.sort(key=lambda x: x[0])
        one = len(items) == 1
        parts = ["✅ Отбой: " + ("отчёт обновился" if one
                               else f"отчёты обновились ({len(items)})")]
        for end, m, info in items:
            parts.append(
                f"«{m['name']}» ({m['workspace']}) — обновился в "
                f"{end:%H:%M}, данные свежие.\n"
                f"Ошибка в {info.get('at', '?')} ({info.get('cause', '')}) "
                f"была разовой, ничего делать не нужно.")
        try:
            send_telegram("\n\n".join(parts),
                          reply_to=json.loads(key) or None)
        except AppError as exc:
            log.warning("telegram all-clear: %s", exc)
            continue
        for _, m, _ in items:
            sent.pop(m["id"], None)
        log.info("telegram: all-clear for %d model(s) sent", len(items))


def on_demand(m: dict) -> bool:
    """Refreshed on request: schedule off (model) / last refresh by hand
    (dataflow - no schedule through the API). Same rule as the UI."""
    if m.get("kind") == "dataflow":
        last = (m.get("history") or {}).get("last") or {}
        return str(last.get("type") or "") == "OnDemand"
    sch = m.get("schedule")
    return bool(sch) and sch.get("enabled") is False


# Old: not refreshed successfully for STALE_DAYS (or never, and created /
# first seen that long ago). A dataflow read by a model or dataflow that
# is not old is never old; nor one whose readers are not known. The UI
# takes the list from the server ("old" of the inventory, tab «Старые»).
STALE_DAYS = 60
# A dataflow nobody reads that fails in all the history Service gives
# (10 tries) is old once it has been failing this long.
FAILING_DAYS = 3


def _days_ago(stamp_: Optional[str], now: datetime) -> Optional[float]:
    when = _utc(stamp_) if stamp_ else None
    return None if when is None else (now - when).total_seconds() / 86400


def _self_old(m: dict, now: datetime) -> bool:
    if m.get("refreshable") is False:
        return False
    hist = m.get("history")
    if hist is None:
        # History not read (API error): not known, not old.
        return False
    last = hist.get("last") or {}
    if str(last.get("status") or "").lower() in ("unknown", "inprogress",
                                                  "notstarted"):
        return False
    age = _days_ago(hist.get("last_ok") or hist.get("first")
                    or last.get("start") or last.get("end")
                    or m.get("created") or m.get("first_seen"), now)
    return age is not None and age >= STALE_DAYS


def old_ids(data: Optional[dict]) -> set:
    """Ids of old models and dataflows."""
    models = (data or {}).get("models") or []
    now = datetime.now(timezone.utc)
    alive = {m["id"] for m in models if not _self_old(m, now)}
    old = set()
    for m in models:
        flow = m.get("kind") == "dataflow"
        readers = m.get("read_by")
        if flow and readers is None:
            continue
        read = any(r in alive for r in readers or ())
        if m["id"] in alive:
            # A dataflow failing in all the history Service gives (10
            # tries) for a while that nothing alive reads: not wanted.
            hist = m.get("history") or {}
            failing = _days_ago(hist.get("first"), now)
            if flow and not read and not hist.get("last_ok") \
                    and int(hist.get("n") or 0) >= 10 \
                    and failing is not None and failing >= FAILING_DAYS:
                old.add(m["id"])
            continue
        if flow and read:
            continue
        old.add(m["id"])
    return old


# Test workspaces: a failed refresh there is not an error (often on
# purpose). "Technical" is not one - its dataflows feed production.
TEST_WS = re.compile(r"test|тест|dev|demo|draft|sandbox", re.I)


def set_aside(m: dict) -> bool:
    """Kept apart from errors: on request or in a test workspace. Same
    rule as the UI (tab «Тест и без расписания»)."""
    return on_demand(m) or bool(TEST_WS.search(m.get("workspace") or ""))


def hidden_failed(h: dict) -> bool:
    """A model seen only in the gateway log counts as an error only when
    its last refresh failed, recently, and not in a test workspace - the
    same rules as for the models Service lists (UI: hiddenBad)."""
    r = h.get("refresh") or {}
    if not r.get("last_failed") or TEST_WS.search(h.get("workspace") or ""):
        return False
    try:
        when = datetime.fromisoformat(str(r.get("last_fail"))[:19])
    except ValueError:
        return True
    return (datetime.now(timezone.utc).replace(tzinfo=None) - when).days \
        <= STALE_DAYS


def _notify_safe() -> None:
    try:
        notify_refresh_failures(inventory_data())
    except Exception as exc:  # noqa: BLE001 - retried after the next scan
        log.warning("telegram notify: %s", exc)


def act_tg_test(body: dict) -> dict:
    """Send a test message to the bot chat."""
    uh, um = _until_time()
    send_telegram("✅ «Версии отчётов»: уведомления о необновившихся "
                  f"отчётах Power BI подключены (ошибки до {uh:02d}:{um:02d}).")
    return {}


# ------------------------------------------- Telegram: menu, /status
#
# The app reads the bot's incoming messages (long polling getUpdates) and
# answers the menu commands (TG_MENU: whole status or one part of it,
# as a command, a keyboard button or a word) with what the header lamps
# show; /menu or /start shows the keyboard. Only
# messages from the configured chat are answered; others are ignored.
# Nothing else in the project reads this bot's updates. Off with
# "telegram": {"commands": false} in config.json.

# Menu: (command, button text, description, other words, blocks).
TG_MENU = [
    ("status", "📊 Статус", "всё сразу", ("статус", "status"),
     ("restore", "dbs", "tables", "dwh", "pbi")),
    ("bases", "🗄 Базы", "Yuki-BI / ZUP-BI и окно restore", ("базы",),
     ("restore", "dbs")),
    ("nightly", "🌙 Ночные таблицы", "что к перезапуску и почему",
     ("ночные", "ночные таблицы"), ("tables",)),
    ("reports", "📈 Отчёты Power BI", "необновившиеся модели и очередь",
     ("отчёты", "отчеты"), ("pbi",)),
    ("dwh", "🏭 DWH", "загрузка DWH и сверка", (), ("dwh",)),
]
TG_HELP_CMD = re.compile(
    r"^\s*(/start|/help|/menu|📋 меню|меню|помощь)(@\w+)?\s*$", re.I)


def _tg_command(text: str) -> Optional[tuple]:
    """Menu entry asked by a message (command, button or word)."""
    t = text.strip().lower()
    m = re.match(r"^/(\w+)(@\w+)?$", t)
    for e in TG_MENU:
        if (m and m.group(1) == e[0]) or t == e[1].lower() \
                or t in e[3]:
            return e
    return None


def _tg_menu() -> list:
    """Menu entries; DWH only when the app has DWH sources."""
    return [e for e in TG_MENU if e[0] != "dwh" or CONFIG.get("dwh")]


def _tg_keyboard() -> str:
    """Buttons under the input field: the menu and the whole status."""
    return json.dumps({"keyboard": [[{"text": "📋 Меню"},
                                     {"text": "📊 Статус"}]],
                       "resize_keyboard": True, "is_persistent": True},
                      ensure_ascii=False)


def _tg_help() -> str:
    return "«Версии отчётов»: «📋 Меню» внизу — кнопки управления.\n" \
        "Команды:\n" + "\n".join(
        f"/{e[0]} — {e[2]}" for e in _tg_menu())


def _tg_when(stamp_: Any) -> str:
    when = _utc(str(stamp_ or ""))
    if when is None:
        return "—"
    local = when.astimezone().replace(tzinfo=None)
    if local.date() == datetime.now().date():
        return f"сегодня {local:%H:%M}"
    return f"{local:%d.%m %H:%M}"


def _tg_restore_line() -> str:
    end = _restore_window_end()
    if end:
        return f"🔄 Сейчас окно restore Yuki-BI — до {end}"
    cfg = nightly_cfg()
    now = datetime.now()
    half = timedelta(minutes=cfg["window_minutes"])
    starts = [now.replace(hour=h % 24, minute=0, second=0, microsecond=0)
              + timedelta(days=d) - half
              for h in cfg["restore_hours"] for d in (0, 1)]
    nxt = min(s for s in starts if s > now)
    mins = int((nxt - now).total_seconds() // 60)
    return f"🕐 Следующее окно restore — с {nxt:%H:%M} (через " \
           f"{mins // 60} ч {mins % 60:02d} мин)" if mins >= 60 else \
           f"⚠ Окно restore через {mins} мин (с {nxt:%H:%M})"


def _tg_nightly_check() -> tuple[Optional[dict], list[str]]:
    """(check, alerts) or (None, lines to show instead)."""
    n = nightly_state()
    if not n.get("enabled"):
        return None, ["Ночные таблицы в программе не настроены"]
    c = n.get("check") or {}
    if not c:
        return None, ["⏳ Базы и ночные таблицы: первая проверка ещё идёт"]
    if not c.get("ok"):
        return None, [f"❌ Ночные таблицы: ошибка проверки — "
                      f"{c.get('error', '')}"]
    return n, []


def _tg_db_lines() -> list[str]:
    n, msg = _tg_nightly_check()
    if n is None:
        return msg
    c = n["check"]
    alerts = (n.get("alerts") or {}).get("active") or []
    out = []
    for d in c.get("dbs") or []:
        mine = [a for a in alerts
                if a["key"].startswith("yuki" if d["db"].startswith("Yuki")
                                       else "zup")]
        online = d.get("state") == "ONLINE" and d.get("access") == "MULTI_USER"
        if not online:
            line = f"🔄 {d['db']}: {d.get('state')} / {d.get('access')}"
        elif d.get("fresh") and not mine:
            line = f"✅ {d['db']}: бэкап {_tg_when(d.get('backup'))}"
        else:
            line = (f"❌ {d['db']}: "
                    f"{'' if d.get('fresh') else 'УСТАРЕЛА, '}"
                    f"бэкап {_tg_when(d.get('backup'))}")
        out.append(line)
        out += [f"   ⚠ {a['title']}" for a in mine]
    return out


def _tg_table_lines() -> list[str]:
    n, msg = _tg_nightly_check()
    if n is None:
        return msg
    c = n["check"]
    alerts = (n.get("alerts") or {}).get("active") or []
    out = []
    run = n.get("run") or {}
    steps = c.get("steps") or []
    other = [a for a in alerts if not re.match(r"^(yuki|zup)", a["key"])]
    if run.get("alive"):
        all_ = run.get("steps") or []
        done = sum(1 for s in all_ if s.get("state") in ("ok", "error",
                                                          "skipped"))
        out.append(f"🔄 Ночные таблицы: идёт ручной прогон {done}/{len(all_)}")
    else:
        wait = sum(1 for s in steps if s.get("status") == "wait")
        rerun = sum(1 for s in steps if s.get("status") == "rerun")
        if wait:
            out.append(f"❌ Ночные таблицы: ждут свежую базу — {wait}")
        elif rerun:
            out.append(f"⚠ Ночные таблицы: к перезапуску — {rerun}")
        elif other:
            out.append(f"❌ Ночные таблицы: проблем — {len(other)}")
        else:
            out.append("✅ Ночные таблицы: все OK")
    out += [f"   • {s['title']}: {'; '.join(s.get('reasons') or [])}"
            for s in steps if s.get("status") != "ok"]
    out += [f"   ⚠ {a['title']}" for a in other]
    return out


def _tg_dwh_lines() -> list[str]:
    out = []
    for d in dwh_state():
        if d["pending"]:
            out.append(f"⏳ {d['title']}: проверяю…")
        elif not d["ok"]:
            out.append(f"❌ {d['title']}: нет связи")
        elif not d["last_update"]:
            out.append(f"❌ {d['title']}: нет данных")
        else:
            when = _utc(str(d["last_update"]))
            age = (datetime.now(timezone.utc) - when).total_seconds() / 3600 \
                if when else 0
            mark = "🔄" if d["running"] else "❌" if age > d["stale_hours"] \
                else "⚠" if d["errors"] else "✅"
            extra = " (идёт загрузка)" if d["running"] else \
                f" (ошибок: {d['errors']})" if d["errors"] else ""
            out.append(f"{mark} {d['title']}: {_tg_when(d['last_update'])}"
                       f"{extra}")
    if len(dwh_state()) >= 2:
        c = compare_summary()
        if c.get("checked"):
            n = (c.get("schema_diffs") or 0) + (c.get("code_mismatch") or 0)
            out.append("❌ Сверка DWH: ошибка сверки" if c.get("schema_errors")
                       else f"⚠ Сверка DWH: расхождений {n}" if n
                       else "✅ Сверка DWH: совпадает")
    return out


def _tg_pbi_lines() -> list[str]:
    auth = AUTH.status()
    out = []
    if not auth.get("configured"):
        out.append("❌ Power BI: вход не настроен")
    elif not auth.get("signed_in"):
        out.append("⚠ Power BI: нужно войти в программе")
    d = inventory_data()
    if not d:
        return out + ["⏳ Подключения: ещё не проверялись"]
    old = old_ids(d)
    bad = []
    for m in d.get("models", []):
        last = (m.get("history") or {}).get("last") or {}
        if str(last.get("status", "")).lower() in ("failed", "error") \
                and not set_aside(m) and m["id"] not in old:
            cause, _ = _fail_text(m)
            bad.append(f"   • «{m['name']}» ({m.get('workspace', '')}), "
                       f"{_tg_when(last.get('end') or last.get('start'))}"
                       f" — {cause}")
    for h in d.get("hidden_models", []):
        if hidden_failed(h):
            r = h.get("refresh") or {}
            bad.append(f"   • модель из журнала шлюза ({h.get('workspace') or '?'}"
                       f"), {_tg_when(r.get('last_fail'))}")
    unused = sum(1 for c in d.get("connections", [])
                 if c.get("status") == "unused")
    head = f"Подключения (проверено {_tg_when(d.get('date'))}): "
    if bad:
        out.append(f"❌ {head}не обновились — {len(bad)}")
        out += bad[:15] + ([f"   … и ещё {len(bad) - 15}"]
                           if len(bad) > 15 else [])
    else:
        out.append(f"✅ {head}ошибок нет")
    if unused:
        out.append(f"   лишних подключений: {unused}")
    queue = _refresh_queue_ids()
    if queue:
        out.append(f"🔄 Обновляются или в очереди: {len(queue)}")
    return out


def _refresh_queue_ids() -> list:
    with _QUEUE_LOCK:
        return list(REFRESH_QUEUE) + sorted(_RUNNING)


_TG_BLOCKS = {"restore": lambda: [_tg_restore_line()], "dbs": _tg_db_lines,
              "tables": _tg_table_lines, "dwh": _tg_dwh_lines,
              "pbi": _tg_pbi_lines}


def status_text(blocks: tuple = TG_MENU[0][4], title: str = "Статус") -> str:
    """Current state as plain text: the header lamps of the app."""
    head = f"{title} на {datetime.now():%d.%m.%Y %H:%M}"
    parts = []
    for key in blocks:
        try:
            lines = _TG_BLOCKS[key]()
        except Exception as exc:  # noqa: BLE001 - one block must not
            log.exception("status block")  # break the others
            lines = [f"❌ не удалось прочитать: {exc}"]
        if lines:
            parts.append("\n".join(lines))
    # Bases and their tables read better together in the full status.
    if "dbs" in blocks and "tables" in blocks and len(parts) > 2:
        parts[1:3] = [parts[1] + "\n" + parts[2]]
    return "\n\n".join([head] + (parts or ["нечего показывать — в программе "
                                           "это не настроено"]))


def _tg_api(token: str, method: str, params: dict, timeout: int) -> dict:
    import urllib.parse
    import urllib.request
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data),
                                timeout=timeout, context=_tg_ssl()) as resp:
        return json.loads(resp.read() or b"{}")


# Inline buttons: the bot's control panel. callback_data (<= 64 bytes):
#   m - menu, v:<view> - a part of the status, n:ask / n:run / n:check -
#   nightly tables, r:askall / r:all / r:<model id> - refresh failed
#   models, q:pause / q:resume - the refresh queue, i:run - re-read
#   Power BI. Starting something always goes through a confirmation
#   button, except one model's refresh.

TG_ERRORS = {
    "pbi_not_signed_in": "нужно войти в Power BI в программе",
    "nightly_running": "прогон уже идёт — дождитесь окончания",
    "nightly_not_configured": "не указан скрипт перезапуска",
    "dataflow_consent": "нет разрешения на обновление потоков данных",
    "pbi_nothing": "нечего обновлять",
}


def _tg_err(exc: Exception) -> str:
    code = getattr(exc, "code", "")
    if isinstance(code, str) and code:
        params = getattr(exc, "params", {}) or {}
        detail = params.get("detail") or params.get("message") or ""
        return "❌ " + TG_ERRORS.get(code, code) + (f": {detail}"
                                                    if detail else "")
    return f"❌ {type(exc).__name__}: {exc}"[:500]


def _ik(rows: list) -> str:
    return json.dumps({"inline_keyboard": [
        [{"text": t, "callback_data": c} for t, c in r] for r in rows if r]},
        ensure_ascii=False)


def _tg_failed_models() -> list[dict]:
    """Failed models the bot offers to refresh (as «Что исправить»)."""
    d = inventory_data() or {}
    old = old_ids(d)
    out = []
    for m in d.get("models", []):
        last = (m.get("history") or {}).get("last") or {}
        if str(last.get("status", "")).lower() in ("failed", "error") \
                and not set_aside(m) and m["id"] not in old \
                and m.get("refreshable") is not False \
                and not re.search(r"usage metrics", m.get("name", ""), re.I):
            out.append(m)
    return out


def _tg_main() -> tuple[str, str]:
    rows = [[("📊 Статус", "v:status"), ("🗄 Базы", "v:bases")],
            [("🌙 Ночные таблицы", "v:nightly"),
             ("📈 Отчёты Power BI", "v:reports")]]
    if CONFIG.get("dwh"):
        rows.append([("🏭 DWH", "v:dwh")])
    return "«Версии отчётов» — что показать?", _ik(rows)


def _tg_nightly_todo(n: dict) -> list[dict]:
    return [s for s in n["check"].get("steps") or []
            if s.get("status") != "ok"]


def _tg_view(key: str) -> tuple[str, str]:
    """Text and buttons of one part of the status."""
    entry = next(e for e in TG_MENU if e[0] == key)
    text = status_text(entry[4], entry[1])
    rows: list = []
    if key in ("nightly", "status"):
        n, _ = _tg_nightly_check()
        if n is not None and not (n.get("run") or {}).get("alive") \
                and _tg_nightly_todo(n):
            rows.append([(f"▶ Перезапустить ночные таблицы "
                          f"({len(_tg_nightly_todo(n))})", "n:ask")])
        if key == "nightly":
            rows.append([("🔁 Проверить сейчас", "n:check")])
    if key in ("reports", "status"):
        failed = _tg_failed_models()
        if failed:
            rows.append([(f"▶ Обновить не обновившиеся ({len(failed)})",
                          "r:askall")])
        if key == "reports":
            rows += [[("▶ " + m["name"][:40], "r:" + m["id"])]
                     for m in failed[:6]]
            with _QUEUE_LOCK:
                busy = bool(REFRESH_QUEUE)
            if QUEUE_PAUSED["on"]:
                rows.append([("▶ Продолжить очередь", "q:resume")])
            elif busy:
                rows.append([("⏸ Пауза очереди", "q:pause")])
            rows.append([("🔄 Перечитать Power BI", "i:run")])
    rows.append([("🔄 Показать заново", "v:" + key), ("« Меню", "m")])
    return text, _ik(rows)


def _tg_confirm(what: str) -> tuple[str, str]:
    if what == "n":
        n, msg = _tg_nightly_check()
        if n is None:
            return "\n".join(msg), _ik([[("« Меню", "m")]])
        if not _tg_nightly_todo(n):
            return "Перезапускать нечего — все ночные таблицы OK.", \
                _ik([[("« Ночные таблицы", "v:nightly")]])
        text = ("Перезапустить ночные таблицы:\n"
                + "\n".join(f"• {s['title']}" for s in _tg_nightly_todo(n))
                + "\n\nСкрипт сам дождётся конца окна restore и свежей "
                  "базы; итог пришлёт сюда.")
        return text, _ik([[("✅ Да, запустить", "n:run"),
                           ("Отмена", "v:nightly")]])
    failed = _tg_failed_models()
    if not failed:
        return "Не обновившихся отчётов нет.", _ik([[("« Отчёты",
                                                      "v:reports")]])
    text = ("Поставить в очередь на обновление (по одному):\n"
            + "\n".join(f"• {m['name']} ({m.get('workspace', '')})"
                        for m in failed[:30]))
    return text, _ik([[("✅ Да, обновить", "r:all"),
                       ("Отмена", "v:reports")]])


def _tg_edit(token: str, chat: str, msg_id: Any, text: str,
             markup: str) -> None:
    try:
        _tg_api(token, "editMessageText",
                {"chat_id": chat, "message_id": msg_id, "text": text[:4096],
                 "reply_markup": markup,
                 "disable_web_page_preview": "true"}, 20)
    except OSError as exc:
        # "message is not modified" (same text) is not an error.
        if getattr(exc, "code", 0) != 400:
            raise


def _tg_split(chat: str) -> list[str]:
    """TELEGRAM_CHAT_ID may hold several chats: "451181540,-5144116427"."""
    return [c.strip() for c in str(chat).split(",") if c.strip()]


def _tg_send(token: str, chat: str, text: str, markup: str = "") -> None:
    for one in _tg_split(chat):
        params = {"chat_id": one, "text": text[:4096],
                  "disable_web_page_preview": "true"}
        if markup:
            params["reply_markup"] = markup
        _tg_api(token, "sendMessage", params, 20)


def _tg_after_inventory(token: str, chat: str) -> None:
    """Send the Power BI part once the re-reading is over."""
    for _ in range(120):
        time.sleep(15)
        with _INV_LOCK:
            if INV["status"] != "running":
                break
    try:
        text, markup = _tg_view("reports")
        _tg_send(token, chat, text, markup)
    except Exception:  # noqa: BLE001 - only a follow-up
        log.exception("telegram after inventory")


def _tg_callback(token: str, chat: str, q: dict) -> None:
    """A pressed inline button."""
    data = str(q.get("data") or "")
    msg_id = (q.get("message") or {}).get("message_id")
    frm = q.get("from") or {}
    note, answered = "", False
    text: Optional[str] = None
    markup = ""
    if data != "m" and not data.startswith("v:") and not _tg_admin(frm):
        # Others in a group only look: no checks, restarts or queue.
        log.info("telegram: button %s refused for %s (not an admin)", data,
                 frm.get("username") or frm.get("id"))
        try:
            _tg_api(token, "answerCallbackQuery",
                    {"callback_query_id": q["id"], "show_alert": "true",
                     "text": "👀 Только просмотр: проверки, перезапуски и "
                             "очередь обновлений запускает администратор "
                             "бота."}, 20)
        except OSError:
            pass
        return
    try:
        if data in ("n:run", "n:check", "i:run", "r:all") \
                or data.startswith("q:") \
                or (data.startswith("r:") and data != "r:askall"):
            log.info("telegram: button %s by %s", data,
                     frm.get("username") or frm.get("id"))
        if data == "m":
            text, markup = _tg_main()
        elif data.startswith("v:") and any(e[0] == data[2:]
                                           for e in TG_MENU):
            text, markup = _tg_view(data[2:])
        elif data == "n:check":
            _tg_api(token, "answerCallbackQuery",
                    {"callback_query_id": q["id"],
                     "text": "Проверяю, до 3 минут…"}, 20)
            answered = True
            nightly_check()
            text, markup = _tg_view("nightly")
        elif data == "n:ask":
            text, markup = _tg_confirm("n")
        elif data == "n:run":
            act_nightly_run({"mode": "needed"})
            note = "Запущено"
            text, markup = _tg_view("nightly")
            text = "▶ Перезапуск запущен, итог придёт сообщением.\n\n" + text
        elif data == "r:askall":
            text, markup = _tg_confirm("r")
        elif data.startswith("r:"):
            ids = [m["id"] for m in _tg_failed_models()] if data == "r:all" \
                else [data[2:]]
            res = act_pbi_refresh({"ids": ids})
            note = f"В очереди: {len(res['queue'])}"
            text, markup = _tg_view("reports")
            text = (f"▶ Поставлено в очередь: {len(res['queued'])}"
                    + (" (начнётся после окна restore)" if res["window"]
                       else "") + "\n\n" + text)
        elif data in ("q:pause", "q:resume"):
            act_pbi_queue_pause({"paused": data == "q:pause"})
            note = "Пауза" if data == "q:pause" else "Очередь продолжена"
            text, markup = _tg_view("reports")
        elif data == "i:run":
            act_pbi_inventory({})
            note = "Перечитываю, пришлю итог"
            threading.Thread(target=_tg_after_inventory,
                             args=(token, chat), daemon=True).start()
            text, markup = _tg_view("reports")
            text = "🔄 Перечитываю Power BI — итог пришлю отдельным " \
                   "сообщением.\n\n" + text
        else:
            text, markup = _tg_main()
    except Exception as exc:  # noqa: BLE001 - shown in the chat
        log.warning("telegram button %s: %s", data, type(exc).__name__)
        note = _tg_err(exc)
    if not answered:
        try:
            _tg_api(token, "answerCallbackQuery",
                    {"callback_query_id": q["id"], "text": note[:190],
                     "show_alert": "true" if note.startswith("❌")
                     else "false"}, 20)
        except OSError:
            pass
    elif note.startswith("❌"):
        _tg_send(token, chat, note)
    if text is not None:
        _tg_edit(token, chat, msg_id, text, markup)


def _tg_message(token: str, chat: str, text: str) -> None:
    entry = _tg_command(text)
    if entry:
        log.info("telegram: /%s asked", entry[0])
        body, markup = _tg_view(entry[0])
        _tg_send(token, chat, body, markup)
    elif TG_HELP_CMD.match(text):
        if re.match(r"^\s*/start", text):
            _tg_send(token, chat, _tg_help(), _tg_keyboard())
        body, markup = _tg_main()
        _tg_send(token, chat, body, markup)


def _tg_admin(frm: dict) -> bool:
    """Whether a Telegram user may press action buttons: config.json
    "telegram": {"admins": [user ids]}, by default the owners of the
    private chats in TELEGRAM_CHAT_ID (a private chat id = user id)."""
    admins = (CONFIG.get("telegram") or {}).get("admins")
    if admins is None:
        try:
            admins = [c for c in _tg_split(_tg_credentials()[1])
                      if not c.startswith("-")]
        except AppError:
            admins = []
    return str(frm.get("id", "")) in {str(a).strip() for a in admins}


def _tg_chats(chat: str) -> tuple:
    """Chats the bot answers in: TELEGRAM_CHAT_ID (comma-separated; the
    alerts go to all of them) and config.json "telegram": {"chats": [...]}
    (answers only, no alerts)."""
    extra = (CONFIG.get("telegram") or {}).get("chats") or []
    out = _tg_split(chat) + [str(c).strip() for c in extra if str(c).strip()]
    return tuple(dict.fromkeys(out))


_TG_FOREIGN: set = set()


def _tg_foreign(c: dict) -> None:
    """Log a chat the bot is not allowed to answer in (once per run):
    its id is what goes into "telegram": {"chats": [...]}."""
    cid = str(c.get("id"))
    if cid in _TG_FOREIGN:
        return
    _TG_FOREIGN.add(cid)
    log.info("telegram: chat %s (%s «%s») is not in telegram.chats — "
             "ignored", cid, c.get("type", ""),
             c.get("title") or c.get("username") or "")


def _tg_handle(token: str, chats: tuple, u: dict) -> None:
    try:
        if u.get("my_chat_member"):
            c = u["my_chat_member"].get("chat") or {}
            if str(c.get("id")) not in chats:
                _tg_foreign(c)
            return
        if u.get("callback_query"):
            q = u["callback_query"]
            c = (q.get("message") or {}).get("chat") or {}
            if str(c.get("id")) in chats:
                _tg_callback(token, str(c["id"]), q)
            else:
                _tg_foreign(c)
            return
        msg = u.get("message") or {}
        c = msg.get("chat") or {}
        if str(c.get("id")) in chats:
            _tg_message(token, str(c["id"]), str(msg.get("text") or ""))
        elif c:
            _tg_foreign(c)
    except Exception as exc:  # noqa: BLE001 - one update, keep going
        log.warning("telegram update: %s", type(exc).__name__)


def _tg_bot_poller() -> None:
    """Answer the menu and buttons in the bot chat (long polling)."""
    offset, menu_set = None, False
    while True:
        cfg = CONFIG.get("telegram") or {}
        if cfg.get("commands", True) is False:
            time.sleep(300)
            continue
        try:
            token, chat = _tg_credentials()
        except AppError:
            time.sleep(600)
            continue
        chats = _tg_chats(chat)
        if menu_set != chats:
            # The «Menu» button: only in these chats, so the bot's other
            # users (if any) see nothing new.
            for one in chats:
                try:
                    _tg_api(token, "setMyCommands", {
                        "commands": json.dumps(
                            [{"command": "menu",
                              "description": "кнопки управления"}]
                            + [{"command": e[0], "description": e[2]}
                               for e in _tg_menu()], ensure_ascii=False),
                        "scope": json.dumps({"type": "chat",
                                             "chat_id": one})}, 20)
                except Exception as exc:  # noqa: BLE001 - commands work
                    log.warning("telegram setMyCommands %s: %s", one,
                                type(exc).__name__)
            menu_set = chats
        try:
            if offset is None:
                # Skip what was written while the app was not running.
                res = _tg_api(token, "getUpdates", {"offset": -1,
                                                    "timeout": 0}, 20)
                upd = res.get("result") or []
                offset = upd[-1]["update_id"] + 1 if upd else 0
                continue
            res = _tg_api(token, "getUpdates",
                          {"offset": offset, "timeout": 50,
                           "allowed_updates": '["message", "callback_query",'
                                              ' "my_chat_member"]'}, 70)
            for u in res.get("result") or []:
                offset = u["update_id"] + 1
                # Own thread: a button may run for minutes (check).
                threading.Thread(target=_tg_handle, args=(token, chats, u),
                                 daemon=True).start()
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            # 409: someone else reads this bot (another copy of the app
            # or a webhook) - wait, never take it over.
            detail = f"{type(exc).__name__}: {getattr(exc, 'code', '')}"
            log.warning("telegram poll: %s", detail)
            time.sleep(60)


# ---------------------------------------------------- report usage
#
# Which reports are opened: the "Report Usage Metrics Model" Power BI
# keeps in every workspace where someone opened "Usage metrics" (90
# days of views). Read with DAX (executeQueries), cached for 6 hours.

USAGE_FILE = APP_DIR / "pbi_usage.json"
USAGE_TTL = 6 * 3600
USAGE_MODEL = "report usage metrics model"
_USAGE_LOCK = threading.Lock()
USAGE_DAX_VIEWS = """EVALUATE
SUMMARIZECOLUMNS(
    Views[ReportGuid],
    "views", SUM(Views[GranularViewsCount]),
    "viewers", DISTINCTCOUNT(Views[UserGuid]),
    "last", MAX(Views[Date]),
    "views30", CALCULATE(SUM(Views[GranularViewsCount]),
                         Views[Date] >= TODAY() - 30),
    "viewers30", CALCULATE(DISTINCTCOUNT(Views[UserGuid]),
                           Views[Date] >= TODAY() - 30)
)"""
USAGE_DAX_REPORTS = """EVALUATE
SELECTCOLUMNS(Reports, "id", Reports[ReportGuid], "name", Reports[DisplayName])"""
USAGE_DAX_RANGE = """EVALUATE
ROW("first", MIN(Views[Date]), "last", MAX(Views[Date]))"""


def _row(row: dict, name: str) -> Any:
    """Value of a column of an executeQueries row ("[x]" or "T[x]")."""
    for key, val in row.items():
        if key == f"[{name}]" or key.endswith(f"[{name}]"):
            return val
    return None


def _usage_read() -> dict:
    data = inventory_data() or {}
    models = data.get("models", [])
    spaces = sorted({m["workspace"] for m in models
                     if not m.get("personal")})
    out: dict = {"date": now_iso(), "reports": [], "errors": [],
                 "with_metrics": [], "without_metrics": [],
                 "first": None, "last": None}
    seen = set()
    for m in models:
        if m["name"].strip().lower() != USAGE_MODEL or m.get("personal"):
            continue
        ws = _ws_of(m)
        seen.add(m["workspace"])
        try:
            names = {str(_row(r, "id") or "").lower(): _row(r, "name")
                     for r in FAB.execute_dax(ws, m["id"], USAGE_DAX_REPORTS)}
            rng = (FAB.execute_dax(ws, m["id"], USAGE_DAX_RANGE) or [{}])[0]
            for key in ("first", "last"):
                val = _row(rng, key)
                if val and (out[key] is None or (val < out[key]
                                                 if key == "first"
                                                 else val > out[key])):
                    out[key] = val
            for r in FAB.execute_dax(ws, m["id"], USAGE_DAX_VIEWS):
                rid = str(_row(r, "ReportGuid") or "").lower()
                name = names.get(rid) or rid
                if re.search(r"usage metrics", str(name), re.I):
                    continue
                out["reports"].append({
                    "id": rid, "name": name, "workspace": m["workspace"],
                    "workspace_id": m["workspace_id"],
                    "views": int(_row(r, "views") or 0),
                    "viewers": int(_row(r, "viewers") or 0),
                    "views30": int(_row(r, "views30") or 0),
                    "viewers30": int(_row(r, "viewers30") or 0),
                    "last": _row(r, "last")})
            out["with_metrics"].append(m["workspace"])
        except pbi.PbiError as exc:
            out["errors"].append(dict(_perr(exc), workspace=m["workspace"]))
    out["without_metrics"] = [w for w in spaces if w not in seen]
    return out


def act_pbi_usage(body: dict) -> dict:
    """Views of reports per workspace (cached; "force" re-reads)."""
    with _USAGE_LOCK:
        cached = None
        try:
            cached = load_json(USAGE_FILE)
        except (OSError, ValueError):
            pass
        fresh = cached and USAGE_FILE.exists() and \
            time.time() - USAGE_FILE.stat().st_mtime < USAGE_TTL
        if fresh and not body.get("force"):
            return cached
        AUTH.token("pbi")
        data = _usage_read()
        write_json(USAGE_FILE, data)
        return data


ACTIONS = {
    "tg_test": act_tg_test,
    "pbi_refresh": act_pbi_refresh,
    "pbi_prod_check": act_pbi_prod_check,
    "pbi_prod_refresh": act_pbi_prod_refresh,
    "pbi_prod_refresh_state": act_pbi_prod_refresh_state,
    "pbi_queue_clear": act_pbi_queue_clear,
    "pbi_queue_move": act_pbi_queue_move,
    "pbi_queue_pause": act_pbi_queue_pause,
    "pbi_running": act_pbi_running,
    "pbi_usage": act_pbi_usage,
    "pbi_set_password": act_pbi_set_password,
    "pbi_set_model": act_pbi_set_model,
    "pbi_delete_connections": act_pbi_delete_connections,
    "pbi_delete_preview": act_pbi_delete_preview,
    "pbi_delete_items": act_pbi_delete_items,
    "pbi_inventory": act_pbi_inventory,
    "pbi_inventory_get": act_pbi_inventory_get,
    "pbi_login": act_pbi_login,
    "pbi_logout": act_pbi_logout,
    "pbi_status": act_pbi_status,
    "pbi_items": act_pbi_items,
    "pbi_link": act_pbi_link,
    "pbi_unlink": act_pbi_unlink,
    "pbi_publish": act_pbi_publish,
    "pbi_check": act_pbi_check,
    "pbi_diff": act_pbi_diff,
    "pbi_download": act_pbi_download,
    "pbi_job": act_pbi_job,
    "pbi_apps": act_pbi_apps,
    "fix_version": act_fix_version,
    "rename": act_rename,
    "copy": act_copy,
    "server": act_server,
    "link": act_link,
    "autolink": act_autolink,
    "unlink": act_unlink,
    "rename_report": act_rename_report,
    "delete_report": act_delete_report,
    "archive_report": act_archive_report,
    "restore_report": act_restore_report,
    "remove_report": act_remove_report,
    "ignore": act_ignore,
    "prod_confirm": act_prod_confirm,
    "open": act_open,
    "open_path": act_open_path,
    "get_config": act_get_config,
    "save_config": act_save_config,
    "test_path": act_test_path,
    "test_dwh": act_test_dwh,
    "refresh_dwh": act_refresh_dwh,
    "compare_dwh": act_compare_dwh,
    "code_status": act_code_status,
    "code_commit_push": act_code_commit_push,
    "code_pull": act_code_pull,
    "nightly_check": act_nightly_check,
    "nightly_status": act_nightly_status,
    "nightly_run": act_nightly_run,
}


# ---------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    """Static page + JSON API on localhost."""

    server_version = "ReportManager/" + __version__

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug(fmt, *args)

    def _send(self, code: int, payload: Any,
              ctype: str = "application/json; charset=utf-8") -> None:
        data = (payload if isinstance(payload, bytes)
                else json.dumps(payload, ensure_ascii=False).encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path.split("#")[0] in ("/", "/index.html"):
            page = (STATIC_DIR / "index.html").read_bytes()
            self._send(200, page, "text/html; charset=utf-8")
        elif self.path.split("?")[0] == "/api/state":
            if "fresh=1" in self.path:
                clear_hash_cache()
            try:
                self._send(200, shared_state())
            except Exception as exc:  # noqa: BLE001 - shown in the UI
                log.exception("state failed")
                self._send(500, {"code": "internal", "params":
                                 {"detail": str(exc)}})
        else:
            self._send(404, {"code": "not_found", "params": {}})

    def do_POST(self) -> None:
        # Only same-origin requests from the app page are accepted.
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if origin and origin.split("//", 1)[-1] != host:
            self._send(403, {"code": "forbidden", "params": {}})
            return
        name = self.path.removeprefix("/api/")
        if name == "shutdown":
            self._send(200, {})
            threading.Thread(target=self.server.shutdown,
                             daemon=True).start()
            return
        action = ACTIONS.get(name)
        if action is None:
            self._send(404, {"code": "not_found", "params": {}})
            return
        if not name.startswith(("nightly_", "get_config", "test_",
                                "refresh_dwh", "compare_dwh", "pbi_")):
            clear_hash_cache()  # the action may change report folders
        try:
            size = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(size) or b"{}")
            self._send(200, action(body))
        except (AppError, pbi.PbiError) as exc:
            self._send(400, {"code": exc.code, "params": exc.params})
        except Exception as exc:  # noqa: BLE001 - shown in the UI
            log.exception("action %s failed", name)
            self._send(500, {"code": "internal",
                             "params": {"detail": str(exc)}})


_STATE_LOCK = threading.Lock()
_STATE_LAST: dict = {"started": 0.0, "state": None}


def shared_state() -> dict:
    """build_state for the page: requests that arrive while one is being
    built wait for it and get the next one built after they came - not a
    queue of builds (the page asks every 10 s, a build may take seconds)."""
    asked = time.time()
    with _STATE_LOCK:
        if _STATE_LAST["state"] is not None and _STATE_LAST["started"] >= asked:
            return _STATE_LAST["state"]
        started = time.time()
        state = build_state()
        _STATE_LAST.update(started=started, state=state)
        return state


def _warm_up() -> None:
    """One-time hash migration, then the first state (network reads)."""
    try:
        with LOCK:
            reg = load_registry()
            if migrate_hashes(reg):
                save_registry(reg)
    except Exception:  # noqa: BLE001 - statuses still work, retried
        log.exception("hash migration failed")
    try:
        shared_state()  # page requests meanwhile wait for this one
    except Exception:  # noqa: BLE001 - the page will show the error
        log.exception("warm-up failed")


def main() -> None:
    """Start the server and open the browser."""
    logging.basicConfig(
        filename=LOG_FILE,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        encoding="utf-8",
    )
    load_config()
    port = int(CONFIG.get("port") or 8765)
    url = f"http://127.0.0.1:{port}/"
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        webbrowser.open(url)  # already running
        return
    threading.Thread(target=_open_watcher, daemon=True).start()
    threading.Thread(target=_dwh_watcher, daemon=True).start()
    threading.Thread(target=_nightly_watcher, daemon=True).start()
    # First read of network report folders takes a while: warm the cache
    # before the page asks for it (after the one-time hash migration).
    threading.Thread(target=_warm_up, daemon=True).start()
    threading.Thread(target=_hash_refresher, daemon=True).start()
    threading.Thread(target=_inventory_timer, daemon=True).start()
    threading.Thread(target=_tg_bot_poller, daemon=True).start()
    _load_queue()
    try:
        _resume_watches()
    except Exception:  # noqa: BLE001 - only a convenience
        log.exception("resume refresh watches")
    threading.Thread(target=_queue_worker, daemon=True).start()
    threading.Thread(target=_recheck_stale, daemon=True).start()
    log.info("started %s on %s", __version__, url)
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)
    httpd.serve_forever()
    log.info("stopped")


if __name__ == "__main__":
    main()

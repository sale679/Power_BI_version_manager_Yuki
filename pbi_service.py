"""Power BI Service: sign-in, publishing of PBIP and published version.

Python stdlib only. Sign-in is the OAuth device code flow of Microsoft
Entra ID with a public client app registered by the user; the refresh
token is kept encrypted with Windows DPAPI (only this Windows user on
this computer can read it).

Publishing uses the Fabric REST API item definitions (works for Power BI
reports and semantic models, also in Pro workspaces): the files of the
.SemanticModel and .Report folders are sent as base64 parts. An existing
item is updated in place, so its id - and its place in the workspace
app - is kept.

The published version is found by content: getDefinition returns the
files of the published items, they are normalised the same way as the
local files (JSON canonical, line endings, server parameter and active
page masked) and hashed.
"""

import base64
import ctypes
import difflib
import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("report_manager.pbi")

FABRIC = "https://api.fabric.microsoft.com/v1"
PBI_REST = "https://api.powerbi.com/v1.0/myorg"
LOGIN = "https://login.microsoftonline.com"
FABRIC_SCOPES = ("https://api.fabric.microsoft.com/Item.ReadWrite.All "
                 "https://api.fabric.microsoft.com/Workspace.Read.All "
                 "https://api.fabric.microsoft.com/Connection.Read.All")
PBI_SCOPES = ("https://analysis.windows.net/powerbi/api/Dataset.ReadWrite.All "
              "https://analysis.windows.net/powerbi/api/Dataflow.Read.All")
APPS_SCOPES = "https://analysis.windows.net/powerbi/api/App.Read.All"
# Refresh of dataflows: asked separately (stage "dataflow"), the rest
# works without it.
DATAFLOW_SCOPES = ("https://analysis.windows.net/powerbi/api/"
                   "Dataflow.ReadWrite.All")
# Deleting connections that are not gateway data sources (Fabric API):
# asked separately (stage "connwrite").
CONNWRITE_SCOPES = "https://api.fabric.microsoft.com/Connection.ReadWrite.All"
# Power BI API scopes asked in the second sign-in step (one consent).
PBI_CONSENT = (PBI_SCOPES, APPS_SCOPES)
# Seconds after a consent during which "no consent" is a delay, not a no.
CONSENT_SETTLE = 120
SCOPES = {"fabric": FABRIC_SCOPES, "pbi": PBI_SCOPES, "apps": APPS_SCOPES,
          "dataflow": DATAFLOW_SCOPES, "connwrite": CONNWRITE_SCOPES}
# Extra consents asked one by one, each for its own feature.
EXTRA_STAGES = ("dataflow", "connwrite")
BASE_SCOPES = "openid profile offline_access"
GUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
HTTP_TIMEOUT = 90
LRO_TIMEOUT = 600
SKIP_DIRS = (".pbi",)
SKIP_FILES = (".platform",)


class PbiError(Exception):
    """Error of the Power BI side; code + params for the UI."""

    def __init__(self, error_code: str, /, **params: Any) -> None:
        super().__init__(f"{error_code} {params}")
        self.code = error_code
        self.params = params


# ---------------------------------------------------------------- DPAPI

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, protect: bool) -> bytes:
    """Encrypt/decrypt with the current Windows user's DPAPI key."""
    buf = ctypes.create_string_buffer(data, len(data))
    inp = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    crypt32 = ctypes.windll.crypt32
    func = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    if not func(ctypes.byref(inp), None, None, None, None, 0,
                ctypes.byref(out)):
        raise OSError(ctypes.GetLastError(), "DPAPI failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


# ----------------------------------------------------------------- HTTP

def _request(method: str, url: str, token: str = "",
             body: Any = None, form: Optional[dict] = None,
             retries: int = 5) -> tuple[int, dict, Any]:
    """HTTP call; JSON in/out. Returns (status, headers, json-or-None).

    429/503 are retried after Retry-After. Other 4xx/5xx raise PbiError.
    """
    data = None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                raw = resp.read()
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, hdrs, _parse(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            hdrs = {k.lower(): v for k, v in exc.headers.items()}
            if exc.code in (429, 503) and attempt < retries:
                time.sleep(_retry_after(hdrs, 5 * (attempt + 1)))
                continue
            payload = _parse(raw)
            if form is not None:
                # Token endpoint errors are handled by the caller.
                return exc.code, hdrs, payload
            raise PbiError("pbi_http", status=exc.code, url=_short(url),
                           **_error_info(payload)) from exc
        except urllib.error.URLError as exc:
            if attempt < 2:
                time.sleep(3)
                continue
            raise PbiError("pbi_network", url=_short(url),
                           detail=str(exc.reason)) from exc
    raise PbiError("pbi_network", url=_short(url), detail="retries")


def _parse(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        return {"text": raw.decode("utf-8", "replace")[:500]}


def _retry_after(hdrs: dict, default: float) -> float:
    try:
        return min(60.0, max(1.0, float(hdrs.get("retry-after", default))))
    except ValueError:
        return default


def _short(url: str) -> str:
    return url.split("?", 1)[0].replace(FABRIC, "").replace(PBI_REST, "")


def _error_info(payload: Any) -> dict:
    """errorCode/message from Fabric or Power BI error bodies."""
    if not isinstance(payload, dict):
        return {}
    err = payload.get("error") if isinstance(payload.get("error"),
                                             dict) else payload
    info = {"error_code": str(err.get("errorCode") or err.get("code")
                              or ""),
            "message": str(err.get("message") or payload.get("text")
                           or "")[:600]}
    details = err.get("moreDetails") or err.get("details")
    if isinstance(details, list) and details:
        info["message"] += " | " + "; ".join(
            str(d.get("message", "")) for d in details[:3]
            if isinstance(d, dict))
    return info


# ----------------------------------------------------------------- auth

class Auth:
    """Device code sign-in and token cache for one app registration."""

    def __init__(self, token_file: Path) -> None:
        self.token_file = token_file
        self.tenant = ""
        self.client_id = ""
        self.lock = threading.RLock()
        self.access: dict[str, tuple[str, float]] = {}
        self.refresh_token = ""
        self.user = ""
        self.pending: Optional[dict] = None   # device code in progress
        self.last_error: Optional[dict] = None
        # Consent per Power BI API audience ("pbi" refresh, "apps"
        # reading apps): True / False; absent - not checked yet.
        self.consent: dict[str, bool] = {}
        # Microsoft needs a little while to store a just given consent:
        # until then "no consent" answers are not believed.
        self.consent_at = 0.0
        self.on_consent: Optional[Any] = None   # called after consent
        self._load()

    # -- config / storage
    def configure(self, tenant: str, client_id: str) -> None:
        with self.lock:
            tenant = tenant.strip() or "organizations"
            if (tenant, client_id) != (self.tenant, self.client_id):
                if self.client_id and self.client_id != client_id:
                    self.logout()
                self.tenant, self.client_id = tenant, client_id.strip()

    @property
    def configured(self) -> bool:
        return bool(GUID_RE.match(self.client_id or ""))

    def _load(self) -> None:
        if not self.token_file.exists():
            return
        try:
            data = json.loads(_dpapi(self.token_file.read_bytes(), False))
            self.refresh_token = data.get("refresh_token", "")
            self.user = data.get("user", "")
            self._stored_client = data.get("client_id", "")
        except (OSError, ValueError) as exc:
            log.warning("token file unreadable: %s", exc)

    def _save(self) -> None:
        data = json.dumps({"refresh_token": self.refresh_token,
                           "user": self.user,
                           "client_id": self.client_id}).encode()
        tmp = self.token_file.with_suffix(".tmp")
        tmp.write_bytes(_dpapi(data, True))
        tmp.replace(self.token_file)

    def logout(self) -> None:
        with self.lock:
            self.access.clear()
            self.refresh_token = ""
            self.user = ""
            self.pending = None
            self.consent = {}
            try:
                self.token_file.unlink()
            except FileNotFoundError:
                pass

    @property
    def pbi_consent(self) -> Optional[bool]:
        """All Power BI API consents: True, False if any missing, None."""
        vals = [self.consent.get(a) for a in ("pbi", "apps")]
        if False in vals:
            return False
        return True if all(vals) else None

    def status(self) -> dict:
        with self.lock:
            pend = None
            if self.pending and self.pending["expires"] > time.time():
                pend = {k: self.pending[k] for k in
                        ("user_code", "verification_uri", "expires",
                         "stage")}
            stored = getattr(self, "_stored_client", self.client_id)
            return {"configured": self.configured,
                    "signed_in": bool(self.refresh_token)
                    and stored in ("", self.client_id),
                    "user": self.user, "pending": pend,
                    "pbi_consent": self.pbi_consent,
                    "consent": dict(self.consent),
                    "error": self.last_error}

    # -- device code flow
    def start_login(self, stage: str = "fabric") -> dict:
        """Start a device code sign-in.

        Stage "fabric" is the sign-in itself; stage "pbi" asks the
        user's consent for the Power BI API (dataset refresh) - one
        request can hold the scopes of only one API.
        """
        if not self.configured:
            raise PbiError("pbi_not_configured")
        scopes = (FABRIC_SCOPES if stage == "fabric"
                  else SCOPES[stage] if stage in EXTRA_STAGES
                  else " ".join(PBI_CONSENT))
        url = f"{LOGIN}/{self.tenant}/oauth2/v2.0/devicecode"
        status, _, data = _request("POST", url, form={
            "client_id": self.client_id,
            "scope": f"{scopes} {BASE_SCOPES}"})
        if status != 200:
            raise PbiError("pbi_login_failed", **_oauth_error(data))
        with self.lock:
            self.last_error = None
            self.pending = {
                "device_code": data["device_code"],
                "user_code": data["user_code"],
                "verification_uri": data.get(
                    "verification_uri", "https://microsoft.com/devicelogin"),
                "interval": int(data.get("interval", 5)),
                "expires": time.time() + int(data.get("expires_in", 900)),
                "stage": stage,
            }
            pend = dict(self.pending)
        threading.Thread(target=self._poll, args=(pend,),
                         daemon=True).start()
        keys = ("user_code", "verification_uri", "expires")
        return {k: pend[k] for k in keys}

    def _poll(self, pend: dict) -> None:
        url = f"{LOGIN}/{self.tenant}/oauth2/v2.0/token"
        interval = pend["interval"]
        while time.time() < pend["expires"]:
            time.sleep(interval)
            with self.lock:
                if self.pending is None or \
                        self.pending["device_code"] != pend["device_code"]:
                    return
            try:
                status, _, data = _request("POST", url, form={
                    "grant_type":
                        "urn:ietf:params:oauth:grant-type:device_code",
                    "client_id": self.client_id,
                    "device_code": pend["device_code"]})
            except PbiError as exc:
                log.warning("device code poll: %s", exc)
                continue
            if status == 200:
                with self.lock:
                    stage = pend.get("stage", "fabric")
                    self._take(data, stage)
                    if stage == "fabric":
                        self.user = _id_token_user(data.get("id_token",
                                                            ""))
                    self._stored_client = self.client_id
                    self.pending = None
                    self._save()
                    if stage in EXTRA_STAGES:
                        self.consent[stage] = True
                        self.consent_at = time.time()
                        self.pending = None
                        self._save()
                        log.info("%s consent given", stage)
                        return
                    if stage == "pbi":
                        self.consent = {"pbi": True, "apps": True}
                        self.consent_at = time.time()
                        log.info("Power BI API consent given")
                        if self.on_consent:
                            self.on_consent()
                        return
                    log.info("signed in to Power BI as %s", self.user)
                    # Still under the lock, so the UI never sees a gap
                    # between the two codes.
                    self._check_pbi_consent()
                return
            err = (data or {}).get("error", "")
            if err == "authorization_pending":
                continue
            if err == "slow_down":
                interval += 5
                continue
            with self.lock:
                self.pending = None
                self.last_error = _oauth_error(data)
            log.warning("sign-in failed: %s", self.last_error)
            return
        with self.lock:
            if self.pending and \
                    self.pending["device_code"] == pend["device_code"]:
                self.pending = None
                self.last_error = {"error": "expired_token",
                                   "description": ""}

    def probe_pbi(self) -> None:
        """Find out once whether the Power BI API consents are given."""
        with self.lock:
            if not self.refresh_token:
                return
            for aud in ("pbi", "apps"):
                if aud in self.consent:
                    continue
                try:
                    self.token(aud)
                    self.consent[aud] = True
                except PbiError as exc:
                    log.warning("Power BI token (%s): %s", aud, exc)

    def _check_pbi_consent(self) -> None:
        """Get Power BI tokens; without consent start the second step."""
        self.consent = {}
        self.probe_pbi()
        if self.pbi_consent is False:
            try:
                self.start_login("pbi")
            except PbiError as exc2:
                log.warning("consent sign-in: %s", exc2)

    def _take(self, data: dict, audience: str) -> None:
        self.access[audience] = (data["access_token"],
                                 time.time() + int(data.get("expires_in",
                                                            3600)) - 120)
        if data.get("refresh_token"):
            self.refresh_token = data["refresh_token"]

    def token(self, audience: str = "fabric") -> str:
        """Access token for "fabric", "pbi" or "apps"; refreshed."""
        with self.lock:
            cached = self.access.get(audience)
            if cached and cached[1] > time.time():
                return cached[0]
            if not self.refresh_token:
                raise PbiError("pbi_not_signed_in")
            scopes = SCOPES[audience]
            status, _, data = _request(
                "POST", f"{LOGIN}/{self.tenant}/oauth2/v2.0/token",
                form={"grant_type": "refresh_token",
                      "client_id": self.client_id,
                      "refresh_token": self.refresh_token,
                      "scope": f"{scopes} {BASE_SCOPES}"})
            if status != 200:
                info = _oauth_error(data)
                # AADSTS65001: no consent for this API - the sign-in
                # itself is fine, keep it.
                consent = ("AADSTS65001" in info["description"]
                           or (data or {}).get("suberror")
                           == "consent_required")
                if consent:
                    if time.time() - self.consent_at < CONSENT_SETTLE:
                        raise PbiError("pbi_consent_settling", **info)
                    self.consent[audience] = False
                    raise PbiError("pbi_consent_required", **info)
                if (data or {}).get("error") == "invalid_grant":
                    self.logout()
                    raise PbiError("pbi_not_signed_in", **info)
                raise PbiError("pbi_token_failed", **info)
            self._take(data, audience)
            self._save()
            return self.access[audience][0]


def _oauth_error(data: Any) -> dict:
    data = data if isinstance(data, dict) else {}
    desc = str(data.get("error_description", ""))
    return {"error": str(data.get("error", "")),
            "description": desc.split("\r\n")[0][:400]}


def _id_token_user(id_token: str) -> str:
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return str(claims.get("preferred_username") or claims.get("name")
                   or "")
    except (IndexError, ValueError):
        return ""


REFRESH_CODES = {
    "DM_GWPipeline_Gateway_InvalidConnectionCredentials":
        "неверные учётные данные подключения (логин / пароль)",
    "DM_GWPipeline_Gateway_MashupDataAccessError": "ошибка чтения данных",
    "DM_GWPipeline_Client_GatewayUnreachable": "шлюз недоступен",
    "DM_GWPipeline_Gateway_DataSourceAccessError":
        "нет доступа к источнику данных",
    "DMTS_OAuthTokenRefreshFailedError":
        "истёк вход OAuth — заново ввести учётные данные в настройках модели",
    "DMTS_DatasourceHasNoCredentialError":
        "у источника не заданы учётные данные",
}


def _refresh_error(raw: Any) -> dict:
    """{"text", "code", "path"} of a refresh error (serviceExceptionJson).

    Power BI nests the cause: {"error": {"code", "pbi.error": {"code",
    "details": [{"code", "detail": {"value"}}]}}}; the details hold the
    underlying message and the data source kind / path.
    """
    if not raw:
        return {"text": "", "code": "", "path": ""}
    try:
        exc = json.loads(raw)
    except (ValueError, TypeError):
        return {"text": str(raw)[:600], "code": "", "path": ""}
    if not isinstance(exc, dict):
        return {"text": str(raw)[:600], "code": "", "path": ""}
    desc = exc.get("errorDescription")
    if "error" not in exc and isinstance(desc, str)             and desc.lstrip().startswith("{"):
        # {"errorCode": "...ProcessingError", "errorDescription": "<JSON>"}
        inner = _refresh_error(desc)
        if inner["code"]:
            return inner
    if "error" not in exc:
        text = str(desc or exc.get("errorCode") or "")
        return {"text": text[:600], "code": str(exc.get("errorCode") or ""),
                "path": ""}
    err = exc.get("error") or {}
    pe = err.get("pbi.error") or {}
    code = str(pe.get("code") or err.get("code") or "")
    det = {}
    for d in pe.get("details") or []:
        val = (d.get("detail") or {}).get("value")
        if val is not None:
            det[str(d.get("code", ""))] = str(val)
    msg = det.get("DM_ErrorDetailNameCode_UnderlyingErrorMessage", "")
    # ValueError.DataSourcePath, CredentialError.DataSourcePath, ...
    kind = next((v for k, v in det.items()
                 if k.endswith(".DataSourceKind")), "")
    path = next((v for k, v in det.items()
                 if k.endswith(".DataSourcePath")), "")
    parts = [REFRESH_CODES.get(code, code)]
    if msg and msg not in parts[0]:
        parts.append(msg)
    if path:
        parts.append(f"источник: {kind} {path}".strip())
    return {"text": " — ".join(p for p in parts if p)[:600], "code": code,
            "path": path}


def source_path(details: Any) -> str:
    """Path of a data source as in connections and gateway logs.

    Power BI returns connectionDetails as {"server", "database"} or
    {"path"} / {"url"}; connections and the gateway use "server;database"
    or the path / url.
    """
    if isinstance(details, str):
        try:
            details = json.loads(details)
        except ValueError:
            return details
    if not isinstance(details, dict):
        return ""
    if details.get("path"):
        return str(details["path"])
    if details.get("server"):
        db = details.get("database")
        return f"{details['server']};{db}" if db else str(details["server"])
    if details.get("url"):
        return str(details["url"])
    return ";".join(str(v) for v in details.values() if v)


# --------------------------------------------------------------- Fabric

class Fabric:
    """Calls of the Fabric and Power BI REST APIs as the signed-in user."""

    def __init__(self, auth: Auth) -> None:
        self.auth = auth
        self._ws_cache: dict[str, tuple[str, str]] = {}

    def _call(self, method: str, path: str, body: Any = None,
              audience: str = "fabric") -> tuple[int, dict, Any]:
        base = FABRIC if audience in ("fabric", "connwrite") else PBI_REST
        return _request(method, base + path, self.auth.token(audience),
                        body=body)

    def _paged(self, path: str, key: str = "value") -> list[dict]:
        out, url = [], path
        while url:
            _, _, data = self._call("GET", url)
            out.extend((data or {}).get(key, []))
            token = (data or {}).get("continuationToken")
            if not token:
                break
            sep = "&" if "?" in path else "?"
            url = f"{path}{sep}continuationToken=" + urllib.parse.quote(
                token)
        return out

    def _lro(self, status: int, hdrs: dict, data: Any,
             want_result: bool) -> Any:
        """Wait for a long-running operation (202) and return its result."""
        if status != 202:
            return data
        loc = hdrs.get("location", "")
        op_id = hdrs.get("x-ms-operation-id", "")
        op_url = f"{FABRIC}/operations/{op_id}" if op_id else loc
        deadline = time.time() + LRO_TIMEOUT
        time.sleep(_retry_after(hdrs, 2))
        while time.time() < deadline:
            _, h2, state = _request("GET", op_url, self.auth.token())
            st = str((state or {}).get("status", ""))
            if st == "Succeeded":
                if not want_result:
                    return state
                _, _, res = _request("GET", op_url + "/result",
                                     self.auth.token())
                return res
            if st in ("Failed", "Undefined"):
                raise PbiError("pbi_operation_failed",
                               **_error_info(state or {}))
            time.sleep(_retry_after(h2, 3))
        raise PbiError("pbi_operation_timeout")

    # -- workspaces and items
    def workspaces(self) -> list[dict]:
        return self._paged("/workspaces")

    def resolve_workspace(self, name_or_id: str) -> tuple[str, str]:
        """(id, name) of a workspace given by name or GUID."""
        key = name_or_id.strip()
        if not key:
            raise PbiError("pbi_no_workspace")
        if key.lower() in self._ws_cache:
            return self._ws_cache[key.lower()]
        found = [w for w in self.workspaces()
                 if w.get("id", "").lower() == key.lower()
                 or w.get("displayName", "").strip().lower() == key.lower()]
        if not found:
            raise PbiError("pbi_workspace_not_found", workspace=key)
        if len(found) > 1:
            raise PbiError("pbi_workspace_ambiguous", workspace=key)
        res = (found[0]["id"], found[0].get("displayName", key))
        self._ws_cache[key.lower()] = res
        return res

    def items(self, ws: str, kind: str) -> list[dict]:
        return self._paged(f"/workspaces/{ws}/items?type={kind}")

    # -- definitions
    def get_definition(self, ws: str, kind: str, item: str) -> dict:
        """Definition files of an item: {path: bytes}."""
        coll = "semanticModels" if kind == "SemanticModel" else "reports"
        fmt = "?format=TMDL" if kind == "SemanticModel" else ""
        status, hdrs, data = self._call(
            "POST", f"/workspaces/{ws}/{coll}/{item}/getDefinition{fmt}")
        data = self._lro(status, hdrs, data, True)
        parts = ((data or {}).get("definition") or {}).get("parts", [])
        return {p["path"]: base64.b64decode(p.get("payload", ""))
                for p in parts}

    def update_definition(self, ws: str, kind: str, item: str,
                          parts: dict, allow_purge: bool = False) -> None:
        coll = "semanticModels" if kind == "SemanticModel" else "reports"
        body: dict = {"definition": {"parts": _encode(parts)}}
        if kind == "SemanticModel" and allow_purge:
            body["options"] = {"allowPurgeData": True}
        status, hdrs, data = self._call(
            "POST", f"/workspaces/{ws}/{coll}/{item}/updateDefinition",
            body)
        self._lro(status, hdrs, data, False)

    def create(self, ws: str, kind: str, name: str, parts: dict) -> str:
        """Create an item with a definition; returns its id."""
        coll = "semanticModels" if kind == "SemanticModel" else "reports"
        status, hdrs, data = self._call(
            "POST", f"/workspaces/{ws}/{coll}",
            {"displayName": name, "definition": {"parts": _encode(parts)}})
        res = self._lro(status, hdrs, data, True)
        if isinstance(res, dict) and res.get("id"):
            return res["id"]
        # Some operations return no body: find the new item by name.
        for it in self.items(ws, kind):
            if it.get("displayName") == name:
                return it["id"]
        raise PbiError("pbi_created_not_found", name=name)

    # -- apps (Power BI REST, read only: an app cannot be updated by API)
    def apps(self) -> list[dict]:
        """Apps the user can see: one per workspace.

        [{id, name, workspace_id, last_update, published_by}]. The
        reports of an app are not read: that needs Report.Read.All.
        """
        _, _, data = self._call("GET", "/apps", audience="apps")
        return [{"id": app.get("id"), "name": app.get("name", ""),
                 "workspace_id": str(app.get("workspaceId") or "").lower(),
                 "last_update": app.get("lastUpdate"),
                 "published_by": app.get("publishedBy", "")}
                for app in (data or {}).get("value") or []]

    # -- data refresh (Power BI REST)
    def refresh(self, ws: str, model: str) -> None:
        self._call("POST", f"/groups/{ws}/datasets/{model}/refreshes",
                   {"notifyOption": "MailOnFailure"}, audience="pbi")

    # -- inventory: connections, models, dataflows (read only)
    def connections(self) -> list[dict]:
        """All connections the user has a role on (Fabric API)."""
        return self._paged("/connections")

    def gateways(self) -> dict[str, str]:
        """{gateway id: name} of the gateways the user administers."""
        _, _, data = self._call("GET", "/gateways", audience="pbi")
        return {str(g.get("id", "")).lower(): g.get("name", "")
                for g in (data or {}).get("value") or []}

    @staticmethod
    def _group(ws: dict) -> str:
        """Power BI REST prefix of a workspace (My workspace: none)."""
        if str(ws.get("type", "")).lower() == "personal":
            return ""
        return f"/groups/{ws['id']}"

    def datasets(self, ws: dict) -> list[dict]:
        _, _, data = self._call("GET", self._group(ws) + "/datasets",
                                audience="pbi")
        return (data or {}).get("value") or []

    def dataflows(self, ws: dict) -> list[dict]:
        if not self._group(ws):
            return []
        _, _, data = self._call("GET", self._group(ws) + "/dataflows",
                                audience="pbi")
        return (data or {}).get("value") or []

    def dataflow_readers(self, ws: dict) -> list[dict]:
        """Which datasets of the workspace read which dataflows:
        [{datasetObjectId, dataflowObjectId, workspaceObjectId}]."""
        if not self._group(ws):
            return []
        _, _, data = self._call(
            "GET", self._group(ws) + "/datasets/upstreamDataflows",
            audience="pbi")
        return (data or {}).get("value") or []

    def dataflow_upstream(self, ws: dict, item: str) -> list[str]:
        """Ids of the dataflows a dataflow reads (linked entities)."""
        if not self._group(ws):
            return []
        _, _, data = self._call(
            "GET", f"{self._group(ws)}/dataflows/{item}/upstreamDataflows",
            audience="pbi")
        return [str(d.get("targetDataflowId") or "").lower()
                for d in (data or {}).get("value") or []
                if d.get("targetDataflowId")]

    def dataflow_data_time(self, ws: dict, item: str) -> Optional[str]:
        """When the data of a dataflow was last written (the latest
        partition refreshTime of its tables) - the last success even
        when the refresh history is too short to show it."""
        if not self._group(ws):
            return None
        _, _, data = self._call(
            "GET", f"{self._group(ws)}/dataflows/{item}", audience="pbi")
        times = [str(p["refreshTime"])
                 for e in (data or {}).get("entities") or []
                 for p in e.get("partitions") or [] if p.get("refreshTime")]
        return max(times) if times else None

    def delete_dataset(self, ws: dict, item: str) -> None:
        """Delete a semantic model; Service deletes the reports on it
        too (Dataset.ReadWrite.All)."""
        self._call("DELETE", f"{self._group(ws)}/datasets/{item}",
                   audience="pbi")

    def delete_dataflow(self, ws: dict, item: str) -> None:
        """Delete a dataflow (needs Dataflow.ReadWrite.All)."""
        self._call("DELETE", f"{self._group(ws)}/dataflows/{item}",
                   audience="dataflow")

    def item_sources(self, ws: dict, kind: str, item: str) -> list[dict]:
        """Data sources of a dataset or dataflow: [{type, path, ...}]."""
        coll = "datasets" if kind == "model" else "dataflows"
        _, _, data = self._call(
            "GET", f"{self._group(ws)}/{coll}/{item}/datasources",
            audience="pbi")
        return [{"type": d.get("datasourceType") or "",
                 "path": source_path(d.get("connectionDetails")),
                 "datasource_id": str(d.get("datasourceId") or "").lower(),
                 "gateway_id": str(d.get("gatewayId") or "").lower()}
                for d in (data or {}).get("value") or []]

    def refresh_history(self, ws: dict, model: str,
                        top: int = 30) -> dict:
        """Last refresh and last successful one of a dataset."""
        _, _, data = self._call(
            "GET", f"{self._group(ws)}/datasets/{model}/refreshes?$top={top}",
            audience="pbi")
        rows = (data or {}).get("value") or []
        return _history(rows, "serviceExceptionJson")

    def dataflow_history(self, ws: dict, flow: str) -> dict:
        _, _, data = self._call(
            "GET", f"{self._group(ws)}/dataflows/{flow}/transactions",
            audience="pbi")
        rows = ((data or {}).get("value") or [])[:10]
        return _history(rows, "")

    def execute_dax(self, ws: dict, dataset: str, dax: str) -> list[dict]:
        """Rows of a DAX query (executeQueries; needs Build on the model)."""
        _, _, data = self._call(
            "POST", f"{self._group(ws)}/datasets/{dataset}/executeQueries",
            {"queries": [{"query": dax}],
             "serializerSettings": {"includeNulls": True}}, audience="pbi")
        res = ((data or {}).get("results") or [{}])[0]
        if res.get("error"):
            raise PbiError("pbi_dax_failed",
                           message=str(res["error"])[:400])
        return ((res.get("tables") or [{}])[0]).get("rows") or []

    def cancel_refresh(self, ws: dict, kind: str, item: str) -> None:
        """Cancel the running refresh of a dataset or dataflow.

        Dataflows: the running transaction is cancelled. Datasets: only
        refreshes Power BI lets cancel (enhanced refresh, Premium); on
        Pro the service answers with an error, raised as is.
        """
        g = self._group(ws)
        if kind == "dataflow":
            _, _, data = self._call(
                "GET", f"{g}/dataflows/{item}/transactions",
                audience="pbi")
            rows = (data or {}).get("value") or []
            run = [r for r in rows if str(r.get("status", "")).lower()
                   in ("inprogress", "notstarted", "unknown", "")]
            if not run:
                raise PbiError("pbi_nothing_running")
            self._call("POST",
                       f"{g}/dataflows/transactions/{run[0]['id']}/cancel",
                       audience="dataflow")
            return
        _, _, data = self._call(
            "GET", f"{g}/datasets/{item}/refreshes?$top=1", audience="pbi")
        rows = (data or {}).get("value") or []
        if not rows or str(rows[0].get("status", "")).lower() not in (
                "unknown", "inprogress", "notstarted"):
            raise PbiError("pbi_nothing_running")
        rid = rows[0].get("requestId") or rows[0].get("id")
        self._call("DELETE", f"{g}/datasets/{item}/refreshes/{rid}",
                   audience="pbi")

    def schedule(self, ws: dict, model: str) -> Optional[dict]:
        _, _, data = self._call(
            "GET", f"{self._group(ws)}/datasets/{model}/refreshSchedule",
            audience="pbi")
        if not isinstance(data, dict):
            return None
        return {"enabled": bool(data.get("enabled")),
                "days": data.get("days") or [],
                "times": data.get("times") or [],
                "tz": data.get("localTimeZoneId", "")}

    # -- credentials of gateway connections, refresh (write)
    def gateway_key(self, gateway: str) -> dict:
        """Public key of a gateway: {"exponent", "modulus"} (base64)."""
        _, _, data = self._call("GET", f"/gateways/{gateway}",
                                audience="pbi")
        key = (data or {}).get("publicKey") or {}
        if not key.get("modulus"):
            raise PbiError("pbi_no_gateway_key", gateway=gateway)
        return key

    def set_credentials(self, gateway: str, datasource: str,
                        cred_type: str, encrypted: str,
                        encrypted_connection: str, privacy: str) -> None:
        """New credentials of a gateway data source (= connection)."""
        self._call("PATCH", f"/gateways/{gateway}/datasources/{datasource}",
                   {"credentialDetails": {
                       "credentialType": cred_type,
                       "credentials": encrypted,
                       "encryptedConnection": encrypted_connection,
                       "encryptionAlgorithm": "RSA-OAEP",
                       "privacyLevel": privacy}}, audience="pbi")

    def datasource_status(self, gateway: str, datasource: str) -> None:
        """Let the gateway try to connect with the stored credentials.
        Returns quietly when it works; raises PbiError (pbi_http, status
        400, error_code DM_GWPipeline_...) when it does not."""
        self._call("GET", f"/gateways/{gateway}/datasources/{datasource}/status",
                   audience="pbi")

    def delete_gateway_datasource(self, gateway: str, datasource: str) -> None:
        """Delete a connection of an on-premises gateway (Power BI API)."""
        self._call("DELETE", f"/gateways/{gateway}/datasources/{datasource}",
                   audience="pbi")

    def delete_connection(self, connection: str) -> None:
        """Delete a connection of another kind (Fabric API)."""
        self._call("DELETE", f"/connections/{connection}",
                   audience="connwrite")

    def refresh_item(self, ws: dict, kind: str, item: str) -> None:
        """Start a refresh of a dataset or a dataflow."""
        if kind == "dataflow":
            self._call("POST",
                       f"{self._group(ws)}/dataflows/{item}/refreshes",
                       {"notifyOption": "NoNotification"},
                       audience="dataflow")
        else:
            self._call("POST", f"{self._group(ws)}/datasets/{item}/refreshes",
                       {"notifyOption": "NoNotification"}, audience="pbi")

    def item_history(self, ws: dict, kind: str, item: str) -> dict:
        if kind == "dataflow":
            return self.dataflow_history(ws, item)
        return self.refresh_history(ws, item)

    def last_refresh(self, ws: str, model: str) -> Optional[dict]:
        _, _, data = self._call(
            "GET", f"/groups/{ws}/datasets/{model}/refreshes?$top=1",
            audience="pbi")
        rows = (data or {}).get("value") or []
        if not rows:
            return None
        row = rows[0]
        error = _refresh_error(row.get("serviceExceptionJson"))["text"]
        return {"status": row.get("status"), "start": row.get("startTime"),
                "end": row.get("endTime"), "type": row.get("refreshType"),
                "error": error[:400]}


def _history(rows: list[dict], exc_key: str) -> dict:
    """{"last": {...}, "last_ok": end time} of a refresh history."""
    def one(row: dict) -> dict:
        err = (_refresh_error(row.get(exc_key)) if exc_key
               else {"text": "", "code": "", "path": ""})
        return {"status": row.get("status"), "start": row.get("startTime"),
                "end": row.get("endTime"), "type": row.get("refreshType"),
                "error": err["text"], "error_code": err["code"],
                "error_path": err["path"]}
    # "first": start of the oldest refresh known - how long an item has
    # been failing when there is no success in the history.
    # "ok_secs": how long the last successful refreshes took (newest
    # first) - the page estimates from them how long a running one lasts.
    out: dict = {"last": one(rows[0]) if rows else None, "last_ok": None,
                 "first": rows[-1].get("startTime") if rows else None,
                 "n": len(rows), "ok_secs": []}
    # "n24": refreshes started in the last 24 hours - Pro allows 8 a day.
    day_ago = datetime.now(timezone.utc) - timedelta(hours=24)
    out["n24"] = sum(1 for row in rows
                     if (_parse_time(row.get("startTime")) or day_ago)
                     > day_ago)
    for row in rows:
        if str(row.get("status", "")).lower() not in ("completed",
                                                       "success"):
            continue
        if out["last_ok"] is None:
            out["last_ok"] = row.get("endTime")
        secs = _duration(row.get("startTime"), row.get("endTime"))
        if secs is not None and len(out["ok_secs"]) < 5:
            out["ok_secs"].append(secs)
    return out


def _parse_time(value: Any) -> Optional[datetime]:
    """An ISO time of the refresh history (UTC when no zone), or None."""
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _duration(start: Any, end: Any) -> Optional[int]:
    """Seconds between two ISO times of the refresh history, or None."""
    try:
        a = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        b = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
    except ValueError:
        return None
    secs = int((b - a).total_seconds())
    return secs if secs >= 0 else None


def _encode(parts: dict) -> list[dict]:
    return [{"path": path, "payload": base64.b64encode(data).decode(),
             "payloadType": "InlineBase64"}
            for path, data in sorted(parts.items())]


# ------------------------------------------------------ local projects

def project_items(root: Path) -> tuple[Path, Path]:
    """The .SemanticModel and .Report folders of a PBIP project."""
    models = sorted(p for p in root.iterdir()
                    if p.is_dir() and p.name.lower().endswith(
                        ".semanticmodel"))
    reports = sorted(p for p in root.iterdir()
                     if p.is_dir() and p.name.lower().endswith(".report"))
    if len(models) != 1 or len(reports) != 1:
        raise PbiError("pbi_project_layout", path=str(root),
                       models=len(models), reports=len(reports))
    return models[0], reports[0]


def item_files(folder: Path) -> dict[str, bytes]:
    """Definition files of one item folder (Desktop-local files skipped)."""
    out = {}
    for path in sorted(folder.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(folder)
        if rel.parts[0] in SKIP_DIRS or rel.name in SKIP_FILES:
            continue
        out[rel.as_posix()] = path.read_bytes()
    return out


def report_pbir(model_id: str) -> bytes:
    """definition.pbir bound to a semantic model in the workspace."""
    return json.dumps({
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/"
                   "item/report/definitionProperties/2.0.0/schema.json",
        "version": "4.0",
        "datasetReference": {"byConnection": {
            "connectionString": f"semanticmodelid={model_id}"}},
    }, indent=2).encode()


# ---------------------------------------------------- content compare

# JSON keys that change without a change of the report: the open page,
# and the schema version (the service upgrades it on its own saves).
NOISE_KEYS = ("activePageName", "$schema")
# model.tmdl annotation listing the tools a model was edited with.
_PROTOOLING_RE = re.compile(r"(?m)^annotation PBI_ProTooling = .*\n?")
# Version of the content hash: stored with every hash, so that hashes
# made by an older normalisation are not compared with new ones.
# 2 - a model table compares its columns / measures / partitions
# regardless of their order (Desktop and the service save them in a
# different order).
HASH_VERSION = 2
_TABLE_PATH_RE = re.compile(r"(^|/)definition/tables/[^/]+\.tmdl$")


def _canon_table(text: str) -> str:
    """Table TMDL with its items in a fixed order: the order of columns,
    measures and partitions in the file does not change the model."""
    header, blocks = tmdl_split(text)
    items = sorted("\n".join(_trim(b)) for k, b in blocks
                   if not k.startswith("annotation PBI_ProTooling"))
    return "\n\n".join(x for x in ["\n".join(_trim(header))] + items if x)


def _canon_json(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _canon_json(v) for k, v in obj.items()
                if k not in NOISE_KEYS}
    if isinstance(obj, list):
        return [_canon_json(v) for v in obj]
    return obj


def normalize(path: str, data: bytes, server_re: re.Pattern) -> bytes:
    """Content without formatting noise and environment values."""
    low = path.lower()
    if low.endswith((".json", ".pbism", ".pbir")):
        try:
            obj = json.loads(data.decode("utf-8-sig"))
            return json.dumps(_canon_json(obj), sort_keys=True,
                              ensure_ascii=False,
                              separators=(",", ":")).encode()
        except ValueError:
            pass
    if low.endswith((".tmdl", ".json", ".m", ".dax", ".txt")):
        text = data.decode("utf-8-sig", errors="surrogateescape")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if low.endswith("expressions.tmdl"):
            text = server_re.sub(r"\1<server>\3", text)
        if low.endswith("model.tmdl"):
            text = _PROTOOLING_RE.sub("", text)
        if _TABLE_PATH_RE.search(low):
            return _canon_table(text).encode("utf-8",
                                             errors="surrogateescape")
        lines = [ln.rstrip() for ln in text.split("\n")]
        while lines and not lines[-1]:
            lines.pop()
        return "\n".join(lines).encode("utf-8", errors="surrogateescape")
    return data


def _registered_resources(report: dict) -> Optional[set]:
    """Lower-case StaticResources paths that report.json registers.

    None when report.json cannot be read: then nothing is skipped.
    """
    raw = report.get("definition/report.json")
    if raw is None:
        return None
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
        out = set()
        for pkg in doc.get("resourcePackages") or []:
            for it in pkg.get("items") or []:
                if it.get("path"):
                    out.add(f"staticresources/{pkg.get('name', '')}/"
                            f"{it['path']}".lower())
        return out
    except (ValueError, AttributeError, TypeError):
        return None


def content_map(model: dict, report: dict,
                server_re: re.Pattern) -> dict[str, str]:
    """{"model/<path>" | "report/<path>": sha256} of comparable files.

    The report binding (definition.pbir) and .platform differ by design
    between a local folder and the service and are not compared. Nor
    are the model diagram layout and images the report does not
    register: the service drops both on publish.
    """
    used = _registered_resources(report)
    out = {}
    for prefix, files in (("model", model), ("report", report)):
        for path, data in files.items():
            if comparable(prefix, path, used):
                out[f"{prefix}/{path.lower()}"] = hashlib.sha256(
                    normalize(path, data, server_re)).hexdigest()
    return out


def comparable(prefix: str, path: str, used: Optional[set]) -> bool:
    """Whether a definition file takes part in the comparison.

    Not compared: Desktop-local files, the report binding, the model
    diagram layout, the DAX query view tabs (DAXQueries) and images the
    report does not register - the service keeps none of them.
    """
    name = path.rsplit("/", 1)[-1]
    low = path.lower()
    if name in SKIP_FILES or path.split("/", 1)[0] in SKIP_DIRS:
        return False
    if prefix == "report":
        if low == "definition.pbir":
            return False
        return not (used is not None and low.startswith("staticresources/")
                    and low not in used)
    return low != "diagramlayout.json" and not low.startswith("daxqueries/")


def _diff_lines(path: str, data: Optional[bytes],
                server_re: re.Pattern) -> list[str]:
    """Normalised text of a file, one JSON key per line."""
    if data is None:
        return []
    if path.lower().endswith((".json", ".pbism", ".pbir")):
        try:
            obj = json.loads(data.decode("utf-8-sig"))
            return json.dumps(_canon_json(obj), ensure_ascii=False,
                              indent=1, sort_keys=True).split("\n")
        except ValueError:
            pass
    text = normalize(path, data, server_re)
    if b"\0" in text[:4096]:
        return [f"(двоичный файл, {len(data)} байт)"]
    return text.decode("utf-8", "replace").split("\n")


def file_diffs(local: tuple[dict, dict], remote: tuple[dict, dict],
               server_re: re.Pattern, max_lines: int = 400) -> list[dict]:
    """Line diffs of the compared files: local (-) against service (+).

    local, remote = (model files, report files). Returns
    [{"key", "kind": "differ"|"only_local"|"only_service", "diff",
    "cut"}] for the files whose normalised content differs.
    """
    lmap = content_map(local[0], local[1], server_re)
    rmap = content_map(remote[0], remote[1], server_re)
    index = []
    for side in (local, remote):
        idx = {}
        for prefix, files in (("model", side[0]), ("report", side[1])):
            for path, data in files.items():
                idx[f"{prefix}/{path.lower()}"] = (path, data)
        index.append(idx)
    out = []
    for key in sorted(set(lmap) | set(rmap)):
        if lmap.get(key) == rmap.get(key):
            continue
        lpath, ldata = index[0].get(key, (None, None))
        rpath, rdata = index[1].get(key, (None, None))
        kind = ("differ" if key in lmap and key in rmap
                else "only_local" if key in lmap else "only_service")
        name = lpath or rpath
        lines = list(difflib.unified_diff(
            _diff_lines(name, ldata if key in lmap else None, server_re),
            _diff_lines(name, rdata if key in rmap else None, server_re),
            n=2, lineterm=""))[2:]
        out.append({"key": key, "kind": kind,
                    "diff": "\n".join(lines[:max_lines]),
                    "cut": max(0, len(lines) - max_lines)})
    return out


def apply_definition(model_dir: Path, report_dir: Path,
                     remote: tuple[dict, dict]) -> None:
    """Make a local project hold the service definition.

    Compared files are replaced by the service ones (and removed when
    the service has none); the rest - Desktop settings, the report
    binding, the diagram layout, DAX query tabs - stay as they are.
    """
    used = _registered_resources(remote[1])
    for folder, prefix, files in ((model_dir, "model", remote[0]),
                                  (report_dir, "report", remote[1])):
        wanted = {p.lower(): p for p in files if comparable(prefix, p, used)}
        for rel in item_files(folder):
            if comparable(prefix, rel, used) and rel.lower() not in wanted:
                (folder / rel).unlink()
        for rel in wanted.values():
            target = folder / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(files[rel])
        for sub in sorted((d for d in folder.rglob("*") if d.is_dir()),
                          key=lambda d: len(d.parts), reverse=True):
            if not any(sub.iterdir()):
                sub.rmdir()


# ------------------------------------------------ selective transfer
#
# A difference is split into units the user can take one by one: in a
# model table file each measure / column / partition / hierarchy /
# table annotation is a unit ("<file>#<kind> <name>", the table
# header with its own properties is "<file>#"); any other file is one
# unit ("<file>"). Report pages and pages.json follow automatically
# when a page is added or removed.

_TMDL_ITEM_RE = re.compile(
    r"^\t(measure|column|hierarchy|partition|calculationGroup|annotation"
    r"|changedProperty|extendedProperty)\s+('(?:[^']|'')*'|[^\s=]+)")
_TABLE_FILE_RE = re.compile(r"^model/definition/tables/[^/]+\.tmdl$")
_PAGE_RE = re.compile(r"^report/definition/pages/([^/]+)/")
_KIND_RU = {"measure": "мера", "column": "колонка", "hierarchy": "иерархия",
            "partition": "запрос (partition)", "annotation": "аннотация",
            "calculationGroup": "группа вычислений",
            "changedProperty": "изменённое свойство",
            "extendedProperty": "доп. свойство"}


def tmdl_split(text: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """Table TMDL -> (header lines, [(item key, lines)]).

    An item starts at a one-tab line "measure|column|... <name>"; its
    /// description lines above belong to it.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    header: list[str] = []
    blocks: list[tuple[str, list[str]]] = []
    seen: dict[str, int] = {}
    cur: Optional[list[str]] = None
    pending: list[str] = []
    for ln in lines:
        if ln.startswith("\t///"):
            pending.append(ln)
            continue
        m = _TMDL_ITEM_RE.match(ln)
        if m:
            key = f"{m.group(1)} {m.group(2)}"
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > 1:
                key += f" ({seen[key]})"
            cur = pending + [ln]
            pending = []
            blocks.append((key, cur))
            continue
        target = cur if cur is not None else header
        target.extend(pending)
        pending = []
        target.append(ln)
    (cur if cur is not None else header).extend(pending)
    return header, blocks


def _trim(lines: list[str]) -> list[str]:
    out = [ln.rstrip() for ln in lines]
    while out and not out[-1]:
        out.pop()
    while out and not out[0]:
        out.pop(0)
    return out


def tmdl_join(header: list[str], blocks: list[tuple[str, list[str]]]) -> str:
    parts = [_trim(header)] + [_trim(b) for _, b in blocks]
    return "\n\n".join("\n".join(x) for x in parts if x) + "\n"


def tmdl_merge(local: str, remote: str, keys: set) -> str:
    """Local table TMDL with the chosen items ("" = header) as in remote."""
    lh, lb = tmdl_split(local)
    rh, rb = tmdl_split(remote)
    rdict = dict(rb)
    lkeys = {k for k, _ in lb}
    out = [(k, rdict[k] if k in keys else b) for k, b in lb
           if not (k in keys and k not in rdict)]
    prev = None
    for k, b in rb:
        if k in keys and k not in lkeys:
            pos = next((i + 1 for i, (kk, _) in enumerate(out)
                        if kk == prev), None)
            if prev is None:
                pos = 0
            out.insert(len(out) if pos is None else pos, (k, b))
        prev = k
    return tmdl_join(rh if "" in keys else lh, out)


def _index(side: tuple[dict, dict]) -> dict[str, tuple[str, bytes]]:
    idx = {}
    for prefix, files in (("model", side[0]), ("report", side[1])):
        for path, data in files.items():
            idx[f"{prefix}/{path.lower()}"] = (path, data)
    return idx


def _text(data: bytes) -> str:
    return data.decode("utf-8-sig", errors="replace")


def _unified(a: list[str], b: list[str], max_lines: int) -> tuple[str, int]:
    lines = list(difflib.unified_diff(a, b, n=2, lineterm=""))[2:]
    return "\n".join(lines[:max_lines]), max(0, len(lines) - max_lines)


def diff_units(local: tuple[dict, dict], remote: tuple[dict, dict],
               server_re: re.Pattern, max_lines: int = 300) -> list[dict]:
    """Differences as units: [{"id", "file", "kind", "item", "diff",
    "cut"}]; kind is differ | only_local | only_service."""
    out = []
    lidx, ridx = _index(local), _index(remote)
    for f in file_diffs(local, remote, server_re, max_lines):
        key = f["key"]
        if f["kind"] == "differ" and _TABLE_FILE_RE.match(key):
            lh, lb = tmdl_split(_text(lidx[key][1]))
            rh, rb = tmdl_split(_text(ridx[key][1]))
            if _trim(lh) != _trim(rh):
                diff, cut = _unified(_trim(lh), _trim(rh), max_lines)
                out.append({"id": key + "#", "file": key, "kind": "differ",
                            "item": "", "diff": diff, "cut": cut})
            ld, rd = dict(lb), dict(rb)
            names = [k for k, _ in lb] + [k for k, _ in rb if k not in ld]
            for name in names:
                a, b = _trim(ld.get(name, [])), _trim(rd.get(name, []))
                if a == b or (name.startswith("annotation PBI_ProTooling")):
                    continue
                diff, cut = _unified(a, b, max_lines)
                kind = ("differ" if name in ld and name in rd
                        else "only_local" if name in ld else "only_service")
                out.append({"id": f"{key}#{name}", "file": key,
                            "kind": kind, "item": name, "diff": diff,
                            "cut": cut})
            continue
        out.append({"id": key, "file": key, "kind": f["kind"], "item": None,
                    "diff": f["diff"], "cut": f["cut"]})
    return out


def unit_label(item: Optional[str]) -> str:
    if item is None:
        return ""
    if item == "":
        return "свойства таблицы"
    kind, _, name = item.partition(" ")
    return f"{_KIND_RU.get(kind, kind)} {name.strip(chr(39))}"


def _with_page_deps(ids: set, lmap: dict, rmap: dict) -> set:
    """Add what a chosen page change needs: a new page brings its page
    file and pages.json; a removed page takes its whole folder."""
    out = set(ids)
    pages_json = "report/definition/pages/pages.json"
    for key in list(ids):
        m = _PAGE_RE.match(key.split("#", 1)[0])
        if not m:
            continue
        page = f"report/definition/pages/{m.group(1)}/page.json"
        if page in rmap and page not in lmap:
            out.add(page)
            out.add(pages_json)
        if key == page and page in lmap and page not in rmap:
            out.add(pages_json)
            prefix = f"report/definition/pages/{m.group(1)}/"
            out |= {k for k in lmap if k.startswith(prefix)}
    return out


def apply_units(model_dir: Path, report_dir: Path, remote: tuple[dict, dict],
                ids: list[str], server_re: re.Pattern) -> list[str]:
    """Take the chosen units from the service into a local project.

    Returns the unit ids applied (with the page dependencies added).
    """
    local = (item_files(model_dir), item_files(report_dir))
    lmap = content_map(local[0], local[1], server_re)
    rmap = content_map(remote[0], remote[1], server_re)
    chosen = _with_page_deps(set(ids), lmap, rmap)
    lidx, ridx = _index(local), _index(remote)
    folders = {"model": model_dir, "report": report_dir}
    blocks: dict[str, set] = {}
    for uid in chosen:
        if "#" in uid:
            key, _, item = uid.partition("#")
            blocks.setdefault(key, set()).add(item)
            continue
        prefix, _, _ = uid.partition("/")
        if uid in ridx:
            rel = lidx[uid][0] if uid in lidx else ridx[uid][0]
            target = folders[prefix] / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(ridx[uid][1])
        elif uid in lidx:
            (folders[prefix] / lidx[uid][0]).unlink()
    for key, items in blocks.items():
        rel, ldata = lidx[key]
        merged = tmdl_merge(_text(ldata), _text(ridx[key][1]), items)
        bom = ldata.startswith(b"\xef\xbb\xbf")
        crlf = b"\r\n" in ldata
        text = merged.replace("\n", "\r\n") if crlf else merged
        (model_dir / rel).write_bytes(
            (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
    for folder in folders.values():
        for sub in sorted((d for d in folder.rglob("*") if d.is_dir()),
                          key=lambda d: len(d.parts), reverse=True):
            if not any(sub.iterdir()):
                sub.rmdir()
    return sorted(chosen)


def content_hash(cmap: dict[str, str]) -> str:
    sha = hashlib.sha256()
    for key in sorted(cmap):
        sha.update(key.encode() + b"\0" + cmap[key].encode() + b"\n")
    return sha.hexdigest()


def diff_maps(local: dict[str, str], remote: dict[str, str],
              limit: int = 12) -> dict:
    """What differs between two content maps (for the UI)."""
    only_l = sorted(set(local) - set(remote))
    only_r = sorted(set(remote) - set(local))
    differ = sorted(k for k in set(local) & set(remote)
                    if local[k] != remote[k])
    return {"only_local": only_l[:limit], "only_service": only_r[:limit],
            "differ": differ[:limit],
            "counts": [len(only_l), len(only_r), len(differ)]}


def read_param(files: dict, server_re: re.Pattern) -> Optional[str]:
    """Server parameter value in a model's expressions.tmdl."""
    for path, data in files.items():
        if path.lower().endswith("expressions.tmdl"):
            m = server_re.search(data.decode("utf-8-sig", "replace"))
            if m:
                return m.group(2)
    return None


def local_snapshot(root: Path, server_re: re.Pattern
                   ) -> tuple[dict, dict, dict]:
    """(model files, report files, content map) of a local project."""
    model_dir, report_dir = project_items(root)
    model, report = item_files(model_dir), item_files(report_dir)
    return model, report, content_map(model, report, server_re)


def with_retry(func: Callable[[], Any], tries: int = 2) -> Any:
    """Run once more on a transient network error."""
    for attempt in range(tries):
        try:
            return func()
        except PbiError as exc:
            if exc.code != "pbi_network" or attempt == tries - 1:
                raise
            time.sleep(5)
    return None

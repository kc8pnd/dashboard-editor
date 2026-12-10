"""
PI Web API client with SSPI/Negotiate (Windows integrated) authentication.

Uses requests-negotiate-sspi on Windows. On other platforms (dev boxes) the
import is optional and requests are sent unauthenticated.
"""
from __future__ import annotations

import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

import requests
import urllib3

try:  # Windows only
    from requests_negotiate_sspi import HttpNegotiateAuth  # type: ignore
except Exception:  # pragma: no cover - non-Windows / missing package
    HttpNegotiateAuth = None  # type: ignore

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

log = logging.getLogger(__name__)

BAD_STATES = {
    "bad", "bad input", "bad data", "i/o timeout", "no data", "no result",
    "pt created", "shutdown", "scan off", "scan timeout", "comm fail",
    "calc failed", "calc timeout", "configure", "not connected",
    "out of service", "invalid data", "unit down", "intf shut", "failed",
    "error", "over range", "under range", "no sample", "doubtful",
}

_REQ_ERRORS = (requests.RequestException, ValueError)


# --------------------------------------------------------------------------- #
# Value container + helpers
# --------------------------------------------------------------------------- #
def to_number(v: Any) -> Optional[float]:
    """float from int/float/numeric string; None for anything else."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    elif isinstance(v, str):
        s = v.strip().replace(",", "")
        if not s:
            return None
        try:
            f = float(s)
        except ValueError:
            return None
    else:
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


@dataclass
class PIValue:
    value: Any = None
    timestamp: Optional[datetime] = None
    good: bool = False

    @property
    def number(self) -> Optional[float]:
        return to_number(self.value) if self.good else None

    @property
    def is_number(self) -> bool:
        return self.number is not None

    @property
    def text(self) -> Optional[str]:
        if self.value is None:
            return None
        if isinstance(self.value, float):
            return f"{self.value:g}"
        return str(self.value)

    def age_sec(self) -> Optional[float]:
        if self.timestamp is None:
            return None
        return (datetime.now(timezone.utc) - self.timestamp).total_seconds()

    def to_dict(self) -> Dict[str, Any]:
        v = self.value
        if not (v is None or isinstance(v, (bool, int, float, str))):
            v = self.text
        return {
            "value": v,
            "number": self.number,
            "text": self.text,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "good": self.good,
            "age_sec": self.age_sec(),
        }


_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?"
    r"(Z|[+-]\d{2}:?\d{2})?$"
)


def _parse_ts(ts: Any) -> Optional[datetime]:
    """Parse e.g. '2026-12-03T22:31:05.1234567Z' to an aware UTC datetime."""
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    if not isinstance(ts, str):
        return None
    m = _TS_RE.match(ts.strip())
    if not m:
        return None
    y, mo, d, h, mi, s, frac, tz = m.groups()
    usec = int((frac or "0")[:6].ljust(6, "0"))
    try:
        dt = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), usec,
                      tzinfo=timezone.utc)
    except ValueError:
        return None
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        tz = tz[1:].replace(":", "")
        dt -= sign * timedelta(hours=int(tz[:2]), minutes=int(tz[2:]))
    return dt


def _extract(raw: Any) -> PIValue:
    """Convert a PI Web API value object into a PIValue."""
    if not isinstance(raw, dict):
        return PIValue(None, None, False)
    # streamsets items wrap the value object under "Value"
    if isinstance(raw.get("Value"), dict) and "Timestamp" in raw["Value"]:
        raw = raw["Value"]

    ts = _parse_ts(raw.get("Timestamp"))
    val = raw.get("Value")
    good = bool(raw.get("Good", True))

    if isinstance(val, dict):  # digital / system state
        name = val.get("Name")
        if val.get("IsSystem") or (isinstance(name, str) and name.strip().lower() in BAD_STATES):
            good = False
        val = name if name is not None else val.get("Value")
    elif isinstance(val, str) and val.strip().lower() in BAD_STATES:
        good = False
    elif val is None:
        good = False

    if raw.get("Errors") or raw.get("Exception"):
        good = False
    return PIValue(val, ts, good)


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class PIClient:
    BATCH_SIZE = 100

    def __init__(self, base_url: str, server: str, timeout: float = 5.0, max_workers: int = 6):
        self.base_url = (base_url or "").rstrip("/")
        self.server = (server or "").strip("\\\\")
        self.timeout = timeout
        self.max_workers = max(1, int(max_workers))
        self._local = threading.local()
        self._lock = threading.Lock()
        self.tags: Dict[str, str] = {}          # alias -> tag name
        self.webids: Dict[str, str] = {}        # alias -> WebId
        self._webid_cache: Dict[str, str] = {}  # tag name (lower) -> WebId
        self._dataserver_webid: Optional[str] = None

    # -- transport ---------------------------------------------------------- #
    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            if HttpNegotiateAuth is not None:
                s.auth = HttpNegotiateAuth()
            s.verify = False
            s.headers.update({"Accept": "application/json",
                              "X-Requested-With": "XMLHttpRequest"})
            self._local.session = s
        return s

    def _get(self, path: str, params: Any = None) -> Optional[dict]:
        url = path if path.startswith("http") else f"{self.base_url}/{path.lstrip('/')}"
        try:
            r = self._session().get(url, params=params, timeout=self.timeout)
        except requests.RequestException as e:
            log.warning("PI GET %s failed: %s", url, e)
            self._local.session = None  # start fresh next call
            return None
        if r.status_code >= 400:
            log.warning("PI GET %s -> HTTP %s: %s", url, r.status_code, r.text[:300])
            return None
        try:
            return r.json()
        except ValueError:
            log.warning("PI GET %s returned non-JSON", url)
            return None

    def _map(self, fn, items: Iterable) -> list:
        items = list(items)
        if not items:
            return []
        if len(items) == 1:
            return [fn(items[0])]
        with ThreadPoolExecutor(max_workers=min(self.max_workers, len(items))) as ex:
            return list(ex.map(fn, items))

    # -- tags / WebIds ------------------------------------------------------ #
    def register_tags(self, alias_to_tag: Dict[str, str]) -> None:
        with self._lock:
            for alias, tag in (alias_to_tag or {}).items():
                if not alias or not tag:
                    continue
                if self.tags.get(alias) != tag:
                    self.tags[alias] = tag
                    self.webids.pop(alias, None)
                cached = self._webid_cache.get(tag.lower())
                if cached:
                    self.webids[alias] = cached

    def _lookup_webid(self, tagname: str) -> Optional[str]:
        key = tagname.lower()
        with self._lock:
            if key in self._webid_cache:
                return self._webid_cache[key]
        data = self._get("points", {"path": f"\\\\\\\\{self.server}\\\\{tagname}",
                                    "selectedFields": "WebId"})
        webid = data.get("WebId") if isinstance(data, dict) else None
        if webid:
            with self._lock:
                self._webid_cache[key] = webid
        return webid

    def resolve_webids(self, aliases: Optional[Iterable[str]] = None) -> List[str]:
        """Look up WebIds for registered aliases lacking one; return unresolved aliases."""
        with self._lock:
            wanted = list(aliases) if aliases is not None else list(self.tags)
            todo = [a for a in wanted if a in self.tags and a not in self.webids]
            unresolved = [a for a in wanted if a not in self.tags]
        results = self._map(lambda a: (a, self._lookup_webid(self.tags[a])), todo)
        with self._lock:
            for alias, webid in results:
                if webid:
                    self.webids[alias] = webid
                else:
                    unresolved.append(alias)
        if unresolved:
            log.info("Unresolved PI tags: %s", unresolved)
        return unresolved

    def _webid(self, alias: str) -> Optional[str]:
        w = self.webids.get(alias)
        if w is None and alias in self.tags:
            self.resolve_webids([alias])
            w = self.webids.get(alias)
        return w

    # -- reads -------------------------------------------------------------- #
    def _read_one_current(self, webid: str) -> PIValue:
        return _extract(self._get(f"streams/{webid}/value"))

    def read_current(self, aliases: Optional[Iterable[str]] = None) -> Dict[str, PIValue]:
        aliases = list(aliases) if aliases is not None else list(self.tags)
        self.resolve_webids([a for a in aliases if a not in self.webids])
        out: Dict[str, PIValue] = {a: PIValue(None, None, False) for a in aliases}

        by_webid: Dict[str, List[str]] = {}
        for a in aliases:
            w = self.webids.get(a)
            if w:
                by_webid.setdefault(w, []).append(a)
        webids = list(by_webid)
        if not webids:
            return out

        failed: List[str] = []
        for i in range(0, len(webids), self.BATCH_SIZE):
            chunk = webids[i:i + self.BATCH_SIZE]
            data = self._get("streamsets/value", [("webId", w) for w in chunk])
            items = data.get("Items") if isinstance(data, dict) else None
            if not items:
                failed.extend(chunk)
                continue
            seen = set()
            for item in items:
                w = item.get("WebId")
                if w in by_webid:
                    seen.add(w)
                    pv = _extract(item.get("Value"))
                    for a in by_webid[w]:
                        out[a] = pv
            failed.extend(w for w in chunk if w not in seen)

        if failed:  # fallback: individual reads in parallel
            for w, pv in zip(failed, self._map(self._read_one_current, failed)):
                for a in by_webid[w]:
                    out[a] = pv
        return out

    def read_interpolated(self, alias: str, start: str = "*-2h", end: str = "*",
                          interval: str = "1m") -> List[PIValue]:
        webid = self._webid(alias)
        if not webid:
            return []
        data = self._get(f"streams/{webid}/interpolated",
                         {"startTime": start, "endTime": end, "interval": interval})
        items = data.get("Items") if isinstance(data, dict) else None
        return [_extract(i) for i in (items or [])]

    def read_recorded(self, alias: str, start: str = "*-2h", end: str = "*",
                      max_count: int = 20000) -> List[PIValue]:
        webid = self._webid(alias)
        if not webid:
            return []
        data = self._get(f"streams/{webid}/recorded",
                         {"startTime": start, "endTime": end, "maxCount": int(max_count)})
        items = data.get("Items") if isinstance(data, dict) else None
        return [_extract(i) for i in (items or [])]

    def read_recorded_many(self, aliases: Iterable[str], **kw) -> Dict[str, List[PIValue]]:
        aliases = list(dict.fromkeys(aliases))
        self.resolve_webids([a for a in aliases if a not in self.webids])
        return dict(zip(aliases, self._map(lambda a: self.read_recorded(a, **kw), aliases)))

    def read_interpolated_many(self, aliases: Iterable[str], **kw) -> Dict[str, List[PIValue]]:
        aliases = list(dict.fromkeys(aliases))
        self.resolve_webids([a for a in aliases if a not in self.webids])
        return dict(zip(aliases, self._map(lambda a: self.read_interpolated(a, **kw), aliases)))

    # -- search ------------------------------------------------------------- #
    def _get_dataserver_webid(self) -> Optional[str]:
        if self._dataserver_webid:
            return self._dataserver_webid
        data = self._get("dataservers", {"path": f"\\\\\\\\{self.server}", "selectedFields": "WebId"})
        if isinstance(data, dict) and data.get("WebId"):
            self._dataserver_webid = data["WebId"]
        return self._dataserver_webid

    def search_points(self, query: str, max_count: int = 100) -> List[dict]:
        """
        Search PI points by name.

        PI Web API exposes name searching on the data server's points
        collection: GET dataservers/{webId}/points?nameFilter=<pattern>
        (wildcards * and ?). Falls back to the indexed search/query endpoint.
        """
        q = (query or "").strip()
        if not q:
            return []
        pattern = q if any(c in q for c in "*?") else f"*{q}*"
        fields = ("Items.WebId;Items.Name;Items.Path;Items.Descriptor;"
                  "Items.EngineeringUnits;Items.PointType")

        items = None
        ds = self._get_dataserver_webid()
        if ds:
            data = self._get(f"dataservers/{ds}/points",
                             {"nameFilter": pattern, "maxCount": int(max_count),
                              "selectedFields": fields})
            items = data.get("Items") if isinstance(data, dict) else None
        if items is None:
            data = self._get("search/query", {"q": f"name:{pattern}",
                                              "scope": f"pi:{self.server}",
                                              "count": int(max_count)})
            items = data.get("Items") if isinstance(data, dict) else None

        out = []
        for it in items or []:
            if not isinstance(it, dict):
                continue
            out.append({
                "name": it.get("Name"),
                "webid": it.get("WebId") or it.get("WebID"),
                "path": it.get("Path") or (it.get("Links") or {}).get("Self"),
                "descriptor": it.get("Descriptor") or it.get("Description") or "",
                "engunits": it.get("EngineeringUnits") or it.get("UoM") or "",
                "pointtype": it.get("PointType") or "",
            })
        with self._lock:
            for r in out:
                if r["name"] and r["webid"]:
                    self._webid_cache.setdefault(r["name"].lower(), r["webid"])
        return out


# --------------------------------------------------------------------------- #
# Proxy used by the Flask app
# --------------------------------------------------------------------------- #
def _tags_from_cfg(cfg: dict) -> Dict[str, str]:
    """Accept {alias: tag}, {alias: {tag: ...}}, [{alias, tag}], or [tag] forms."""
    pi_cfg = cfg.get("pi") if isinstance(cfg.get("pi"), dict) else {}
    raw = cfg.get("tags") or pi_cfg.get("tags") or {}
    out: Dict[str, str] = {}
    if isinstance(raw, dict):
        for alias, tag in raw.items():
            if isinstance(tag, dict):
                tag = tag.get("tag") or tag.get("name")
            if alias and tag:
                out[str(alias)] = str(tag)
    elif isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str):
                out[entry] = entry
            elif isinstance(entry, dict):
                tag = entry.get("tag") or entry.get("name")
                alias = entry.get("alias") or entry.get("id") or tag
                if alias and tag:
                    out[str(alias)] = str(tag)
    return out


class PIProxy:
    def __init__(self, cfg: dict):
        cfg = cfg or {}
        pi_cfg = cfg.get("pi") if isinstance(cfg.get("pi"), dict) else cfg
        self.client = PIClient(
            base_url=pi_cfg.get("base_url") or pi_cfg.get("web_api_url") or pi_cfg.get("url", ""),
            server=pi_cfg.get("server") or pi_cfg.get("data_server", ""),
            timeout=float(pi_cfg.get("timeout", 5.0)),
            max_workers=int(pi_cfg.get("max_workers", 6)),
        )
        self.alias_to_tag: Dict[str, str] = _tags_from_cfg(cfg)
        self.client.register_tags(self.alias_to_tag)

    def tag_name(self, alias: str) -> str:
        return self.alias_to_tag.get(alias, alias)

    def _ensure(self, aliases: Iterable[str]) -> List[str]:
        """Register unknown aliases as raw tag names (e.g. picked from search results)."""
        aliases = [a for a in dict.fromkeys(aliases) if a]
        new = {a: a for a in aliases if a not in self.alias_to_tag}
        if new:
            self.alias_to_tag.update(new)
            self.client.register_tags(new)
        return aliases

    def resolve_webids(self) -> List[str]:
        try:
            return self.client.resolve_webids()
        except _REQ_ERRORS as e:
            log.warning("resolve_webids failed: %s", e)
            return list(self.alias_to_tag)

    def read_current(self) -> Dict[str, PIValue]:
        try:
            return self.client.read_current()
        except _REQ_ERRORS as e:
            log.warning("read_current failed: %s", e)
            return {a: PIValue(None, None, False) for a in self.alias_to_tag}

    def get_interpolated(self, alias: str, start: str = "*-2h", end: str = "*",
                         interval: str = "1m") -> List[PIValue]:
        self._ensure([alias])
        try:
            return self.client.read_interpolated(alias, start=start, end=end, interval=interval)
        except _REQ_ERRORS as e:
            log.warning("get_interpolated(%s) failed: %s", alias, e)
            return []

    def get_interpolated_many(self, aliases: Iterable[str], **kw) -> Dict[str, List[PIValue]]:
        aliases = self._ensure(aliases)
        try:
            return self.client.read_interpolated_many(aliases, **kw)
        except _REQ_ERRORS as e:
            log.warning("get_interpolated_many failed: %s", e)
            return {a: [] for a in aliases}

    def get_recorded_many(self, aliases: Iterable[str], **kw) -> Dict[str, List[PIValue]]:
        aliases = self._ensure(aliases)
        try:
            return self.client.read_recorded_many(aliases, **kw)
        except _REQ_ERRORS as e:
            log.warning("get_recorded_many failed: %s", e)
            return {a: [] for a in aliases}

    def search_tags(self, query: str, max_count: int = 100) -> List[dict]:
        try:
            return self.client.search_points(query, max_count=max_count)
        except _REQ_ERRORS as e:
            log.warning("search_tags(%r) failed: %s", query, e)
            return []

    def get_snapshots(self, aliases: List[str]) -> Dict[str, Dict[str, Any]]:
        """Current values for aliases (or raw tag names) as JSON-friendly dicts."""
        aliases = self._ensure(aliases or [])
        if not aliases:
            return {}
        try:
            values = self.client.read_current(aliases)
        except _REQ_ERRORS as e:
            log.warning("get_snapshots failed: %s", e)
            values = {}
        out: Dict[str, Dict[str, Any]] = {}
        for a in aliases:
            d = values.get(a, PIValue(None, None, False)).to_dict()
            d["tag"] = self.tag_name(a)
            out[a] = d
        return out

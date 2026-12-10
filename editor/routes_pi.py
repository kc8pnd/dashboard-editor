"""PI Web API proxy routes for the dashboard editor.

All endpoints degrade gracefully: if the PI proxy is missing or the PI Web API
server cannot be reached, they return empty results (with HTTP 200) instead of
raising a 500.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import datetime
from typing import Any

from flask import Blueprint, current_app, jsonify, request

from ..pi_client import PIProxy, PIValue

log = logging.getLogger(__name__)

bp = Blueprint("pi", __name__, url_prefix="/api/pi")

DEFAULT_START = "*-8h"
DEFAULT_END = "*"
DEFAULT_INTERVAL = "1m"
MAX_TAGS = 500


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _proxy() -> PIProxy | None:
    """Return the configured PIProxy, or None if not configured."""
    proxy = current_app.config.get("PI_PROXY")
    if proxy is None:
        log.warning("PI_PROXY not configured; returning empty results")
    return proxy


def _jsonable(obj: Any) -> Any:
    """Recursively convert values into JSON-serialisable types."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    return obj


def _value_to_dict(val: Any) -> dict:
    """Convert a PIValue (or dict-like value) to a plain dict."""
    if val is None:
        return {}
    if isinstance(val, dict):
        return _jsonable(val)
    to_dict = getattr(val, "to_dict", None)
    if callable(to_dict):
        return _jsonable(to_dict())
    if dataclasses.is_dataclass(val) and not isinstance(val, type):
        return _jsonable(dataclasses.asdict(val))
    if hasattr(val, "__dict__"):
        return _jsonable({k: v for k, v in vars(val).items() if not k.startswith("_")})
    return {"value": _jsonable(val)}


def _history_point(val: Any) -> dict:
    """Reduce a PIValue to the fields used by history responses."""
    d = _value_to_dict(val)
    return {
        "value": d.get("value"),
        "number": d.get("number"),
        "timestamp": d.get("timestamp"),
        "good": d.get("good", False),
    }


def _split_tags(raw: str | None) -> list[str]:
    """Split a comma-separated tag list, stripping blanks and duplicates."""
    if not raw:
        return []
    seen: set[str] = set()
    tags: list[str] = []
    for t in raw.split(","):
        t = t.strip()
        if t and t not in seen:
            seen.add(t)
            tags.append(t)
    return tags[:MAX_TAGS]


def _time_params(src: dict) -> tuple[str, str, str]:
    start = (src.get("start") or DEFAULT_START).strip() or DEFAULT_START
    end = (src.get("end") or DEFAULT_END).strip() or DEFAULT_END
    interval = (src.get("interval") or DEFAULT_INTERVAL).strip() or DEFAULT_INTERVAL
    return start, end, interval


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #

@bp.get("/search")
def search():
    """Search PI tags by name."""
    q = (request.args.get("q") or "").strip()
    proxy = _proxy()
    if not q or proxy is None:
        return jsonify([])
    try:
        results = proxy.search_tags(q) or []
    except Exception as exc:  # connection errors, timeouts, bad responses
        log.warning("PI search failed for %r: %s", q, exc)
        return jsonify([])

    out = []
    for r in results:
        d = _value_to_dict(r)
        out.append({
            "name": d.get("name", ""),
            "webid": d.get("webid", d.get("WebId", "")),
            "descriptor": d.get("descriptor", ""),
            "engunits": d.get("engunits", ""),
            "pointtype": d.get("pointtype", ""),
        })
    return jsonify(out)


@bp.get("/snapshots")
def snapshots():
    """Current values for a comma-separated list of tags."""
    tags = _split_tags(request.args.get("tags"))
    proxy = _proxy()
    if not tags or proxy is None:
        return jsonify({})
    try:
        result = proxy.get_snapshots(tags) or {}
    except Exception as exc:
        log.warning("PI snapshots failed for %d tag(s): %s", len(tags), exc)
        return jsonify({})

    if isinstance(result, dict):
        items = result.items()
    else:  # tolerate a list aligned with the requested tags
        items = zip(tags, result)

    out = {}
    for alias, val in items:
        d = _value_to_dict(val)
        out[str(alias)] = {
            "value": d.get("value"),
            "number": d.get("number"),
            "text": d.get("text"),
            "timestamp": d.get("timestamp"),
            "good": d.get("good", False),
            "age_sec": d.get("age_sec"),
            "tag": d.get("tag", alias),
        }
    return jsonify(out)


@bp.get("/value/<path:tag>")
def value(tag: str):
    """Current value for a single tag."""
    tag = tag.strip()
    proxy = _proxy()
    if not tag or proxy is None:
        return jsonify({})
    try:
        val = (proxy.get_snapshots([tag]) or {}).get(tag)
    except Exception as exc:
        log.warning("PI value failed for %r: %s", tag, exc)
        return jsonify({})
    return jsonify(_value_to_dict(val))


@bp.get("/history/<path:tag>")
def history(tag: str):
    """Interpolated history for a single tag."""
    tag = tag.strip()
    start, end, interval = _time_params(request.args)
    proxy = _proxy()
    if not tag or proxy is None:
        return jsonify([])
    try:
        values = proxy.get_interpolated(tag, start=start, end=end, interval=interval) or []
    except Exception as exc:
        log.warning("PI history failed for %r (%s..%s @ %s): %s",
                    tag, start, end, interval, exc)
        return jsonify([])
    return jsonify([_history_point(v) for v in values])


@bp.post("/batch")
def batch():
    """Interpolated history for many tags.

    Body may be either a JSON array of tag names, or an object:
        {"tags": [...], "start": "*-8h", "end": "*", "interval": "1m"}
    """
    body = request.get_json(silent=True)
    if isinstance(body, list):
        raw_tags, opts = body, {}
    elif isinstance(body, dict):
        raw_tags, opts = body.get("tags") or [], body
    else:
        return jsonify({})

    if not isinstance(raw_tags, list):
        return jsonify({})
    tags = _split_tags(",".join(str(t) for t in raw_tags if t is not None))
    start, end, interval = _time_params(
        {k: str(opts[k]) for k in ("start", "end", "interval") if opts.get(k)}
    )

    proxy = _proxy()
    if not tags or proxy is None:
        return jsonify({})

    out: dict[str, list] = {}
    for tag in tags:
        try:
            values = proxy.get_interpolated(tag, start=start, end=end, interval=interval) or []
            out[tag] = [_value_to_dict(v) for v in values]
        except Exception as exc:
            log.warning("PI batch history failed for %r: %s", tag, exc)
            out[tag] = []
    return jsonify(out)

"""REST API for creating, reading, updating and deleting dashboard YAML files."""

from __future__ import annotations

import dataclasses
import re
import uuid
from pathlib import Path
from typing import Any

from flask import Blueprint, Response, current_app, g, jsonify, request

from ..models import (
    DashboardDefinition,
    WidgetDefinition,
    WidgetPosition,
    list_dashboards,
    load_dashboard,
    save_dashboard,
)

bp = Blueprint("editor", __name__, url_prefix="/api/editor")

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_YAML_EXTS = (".yaml", ".yml")
_POS_KEYS = ("row", "col", "w", "h")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _error(message: str, status: int):
    return jsonify({"error": message}), status


def _to_dict(obj: Any) -> Any:
    """Convert a model instance to a plain dict (dataclass or custom)."""
    if obj is None or isinstance(obj, (dict, list, str, int, float, bool)):
        return obj
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)
    return dict(vars(obj))


def _from_dict(cls: type, data: dict) -> Any:
    """Build a model instance from a plain dict."""
    if hasattr(cls, "from_dict"):
        return cls.from_dict(data)
    return cls(**data)


def _build_position(data: Any) -> dict:
    if not isinstance(data, dict):
        raise ValueError("pos must be an object with row, col, w, h")
    missing = [k for k in _POS_KEYS if k not in data]
    if missing:
        raise ValueError(f"pos missing keys: {', '.join(missing)}")
    try:
        pos = {k: int(data[k]) for k in _POS_KEYS}
    except (TypeError, ValueError):
        raise ValueError("pos values must be integers")
    if pos["row"] < 0 or pos["col"] < 0 or pos["w"] < 1 or pos["h"] < 1:
        raise ValueError("pos row/col must be >= 0 and w/h must be >= 1")
    return _to_dict(_from_dict(WidgetPosition, pos))


def _build_widget(data: dict) -> dict:
    """Validate widget data via WidgetDefinition and return it as a dict."""
    data = dict(data)
    if "pos" in data:
        data["pos"] = _build_position(data["pos"])
    return _to_dict(_from_dict(WidgetDefinition, data))


def _build_dashboard(data: dict) -> DashboardDefinition:
    return _from_dict(DashboardDefinition, data)


def _dashboards_dir() -> Path:
    return Path(getattr(g, "dashboards_dir", None) or current_app.config.get("DASHBOARDS_DIR", "dashboards"))


def _valid_id(dashboard_id: str) -> bool:
    return bool(_ID_RE.match(dashboard_id or ""))


def _find_path(dashboard_id: str) -> Path | None:
    """Return the existing YAML file for an id, or None."""
    if not _valid_id(dashboard_id):
        return None
    base = _dashboards_dir()
    for ext in _YAML_EXTS:
        path = base / f"{dashboard_id}{ext}"
        if path.is_file():
            return path
    return None


def _new_path(dashboard_id: str) -> Path:
    return _dashboards_dir() / f"{dashboard_id}.yaml"


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "dashboard"


def _unique_id(base: str) -> str:
    candidate, n = base, 2
    while _find_path(candidate) is not None:
        candidate = f"{base}-{n}"
        n += 1
    return candidate


def _load_dict(path: Path) -> dict:
    return _to_dict(load_dashboard(path))


def _save_dict(path: Path, data: dict) -> dict:
    dashboard = _build_dashboard(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    save_dashboard(str(path), dashboard)
    return _to_dict(dashboard)


def _json_body() -> dict | None:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def _find_widget_index(widgets: list[dict], widget_id: str) -> int | None:
    for i, w in enumerate(widgets):
        if str(w.get("id")) == str(widget_id):
            return i
    return None


# ---------------------------------------------------------------------------
# Request hooks & error handling
# ---------------------------------------------------------------------------


@bp.before_request
def _set_dashboards_dir():
    g.dashboards_dir = Path(current_app.config.get("DASHBOARDS_DIR", "dashboards"))


@bp.errorhandler(Exception)
def _handle_unexpected(exc: Exception):
    current_app.logger.exception("Editor API error: %s", exc)
    return _error("Internal server error", 500)


# ---------------------------------------------------------------------------
# Dashboard endpoints
# ---------------------------------------------------------------------------


@bp.get("/dashboards")
def get_dashboards():
    dashboards = list_dashboards(str(_dashboards_dir()))
    return jsonify([_to_dict(d) for d in dashboards])


@bp.get("/dashboards/<dashboard_id>")
def get_dashboard(dashboard_id: str):
    path = _find_path(dashboard_id)
    if path is None:
        return _error(f"Dashboard '{dashboard_id}' not found", 404)
    data = _load_dict(path)
    data.setdefault("id", dashboard_id)
    return jsonify(data)


@bp.post("/dashboards")
def create_dashboard():
    body = _json_body()
    if body is None:
        return _error("Request body must be a JSON object", 400)

    title = str(body.get("title") or "").strip()
    if not title:
        return _error("'title' is required", 400)

    data: dict[str, Any] = {"title": title, "widgets": []}
    if "refresh_sec" in body and body["refresh_sec"] is not None:
        try:
            refresh = int(body["refresh_sec"])
        except (TypeError, ValueError):
            return _error("'refresh_sec' must be an integer", 400)
        if refresh <= 0:
            return _error("'refresh_sec' must be positive", 400)
        data["refresh_sec"] = refresh
    if body.get("local_tz"):
        data["local_tz"] = str(body["local_tz"])

    dashboard_id = _unique_id(_slugify(title))
    try:
        saved = _save_dict(_new_path(dashboard_id), data)
    except (ValueError, TypeError, KeyError) as exc:
        return _error(f"Invalid dashboard: {exc}", 400)

    saved.setdefault("id", dashboard_id)
    return jsonify(saved), 201


@bp.put("/dashboards/<dashboard_id>")
def update_dashboard(dashboard_id: str):
    path = _find_path(dashboard_id)
    if path is None:
        return _error(f"Dashboard '{dashboard_id}' not found", 404)

    body = _json_body()
    if body is None:
        return _error("Request body must be a JSON object", 400)

    body = dict(body)
    body.pop("id", None)  # id is derived from the filename
    try:
        body["widgets"] = [_build_widget(w) for w in body.get("widgets") or []]
        saved = _save_dict(path, body)
    except (ValueError, TypeError, KeyError) as exc:
        return _error(f"Invalid dashboard: {exc}", 400)

    saved.setdefault("id", dashboard_id)
    return jsonify(saved)


@bp.delete("/dashboards/<dashboard_id>")
def delete_dashboard(dashboard_id: str):
    path = _find_path(dashboard_id)
    if path is None:
        return _error(f"Dashboard '{dashboard_id}' not found", 404)
    path.unlink()
    return "", 204


@bp.get("/dashboards/<dashboard_id>/yaml")
def get_dashboard_yaml(dashboard_id: str):
    path = _find_path(dashboard_id)
    if path is None:
        return _error(f"Dashboard '{dashboard_id}' not found", 404)
    return Response(path.read_text(encoding="utf-8"), mimetype="text/yaml")


# ---------------------------------------------------------------------------
# Widget endpoints
# ---------------------------------------------------------------------------


@bp.post("/dashboards/<dashboard_id>/widgets")
def add_widget(dashboard_id: str):
    path = _find_path(dashboard_id)
    if path is None:
        return _error(f"Dashboard '{dashboard_id}' not found", 404)

    body = _json_body()
    if body is None:
        return _error("Request body must be a JSON object", 400)

    data = _load_dict(path)
    widgets = list(data.get("widgets") or [])

    widget_data = dict(body)
    if not widget_data.get("id"):
        widget_data["id"] = f"w-{uuid.uuid4().hex[:8]}"
    if _find_widget_index(widgets, widget_data["id"]) is not None:
        return _error(f"Widget '{widget_data['id']}' already exists", 400)

    try:
        widget = _build_widget(widget_data)
        widgets.append(widget)
        data["widgets"] = widgets
        _save_dict(path, data)
    except (ValueError, TypeError, KeyError) as exc:
        return _error(f"Invalid widget: {exc}", 400)

    return jsonify(widget), 201


@bp.put("/dashboards/<dashboard_id>/widgets/reorder")
def reorder_widgets(dashboard_id: str):
    path = _find_path(dashboard_id)
    if path is None:
        return _error(f"Dashboard '{dashboard_id}' not found", 404)

    body = _json_body()
    if body is None or not isinstance(body.get("widgets"), list):
        return _error("Body must be {widgets: [{id, pos: {row, col, w, h}}, ...]}", 400)

    data = _load_dict(path)
    existing = {str(w.get("id")): w for w in data.get("widgets") or []}

    seen: set[str] = set()
    reordered: list[dict] = []
    try:
        for item in body["widgets"]:
            if not isinstance(item, dict) or "id" not in item:
                raise ValueError("each entry must be an object with an 'id'")
            wid = str(item["id"])
            if wid not in existing:
                return _error(f"Widget '{wid}' not found", 404)
            if wid in seen:
                raise ValueError(f"duplicate widget id '{wid}'")
            seen.add(wid)
            widget = dict(existing[wid])
            if "pos" in item:
                widget["pos"] = item["pos"]
            reordered.append(_build_widget(widget))

        # Keep any widgets not mentioned in the request, in their original order.
        for wid, widget in existing.items():
            if wid not in seen:
                reordered.append(widget)

        data["widgets"] = reordered
        saved = _save_dict(path, data)
    except (ValueError, TypeError, KeyError) as exc:
        return _error(f"Invalid reorder request: {exc}", 400)

    return jsonify({"widgets": saved.get("widgets", reordered)})


@bp.put("/dashboards/<dashboard_id>/widgets/<widget_id>")
def update_widget(dashboard_id: str, widget_id: str):
    path = _find_path(dashboard_id)
    if path is None:
        return _error(f"Dashboard '{dashboard_id}' not found", 404)

    body = _json_body()
    if body is None:
        return _error("Request body must be a JSON object", 400)

    data = _load_dict(path)
    widgets = list(data.get("widgets") or [])
    idx = _find_widget_index(widgets, widget_id)
    if idx is None:
        return _error(f"Widget '{widget_id}' not found", 404)

    merged = {**widgets[idx], **body, "id": widgets[idx].get("id", widget_id)}
    try:
        widget = _build_widget(merged)
        widgets[idx] = widget
        data["widgets"] = widgets
        _save_dict(path, data)
    except (ValueError, TypeError, KeyError) as exc:
        return _error(f"Invalid widget: {exc}", 400)

    return jsonify(widget)


@bp.delete("/dashboards/<dashboard_id>/widgets/<widget_id>")
def delete_widget(dashboard_id: str, widget_id: str):
    path = _find_path(dashboard_id)
    if path is None:
        return _error(f"Dashboard '{dashboard_id}' not found", 404)

    data = _load_dict(path)
    widgets = list(data.get("widgets") or [])
    idx = _find_widget_index(widgets, widget_id)
    if idx is None:
        return _error(f"Widget '{widget_id}' not found", 404)

    widgets.pop(idx)
    data["widgets"] = widgets
    try:
        _save_dict(path, data)
    except (ValueError, TypeError, KeyError) as exc:
        return _error(f"Could not save dashboard: {exc}", 400)

    return "", 204

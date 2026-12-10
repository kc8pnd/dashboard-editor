"""Read-only live view rendering of dashboards."""

import logging
from pathlib import Path

from flask import Blueprint, abort, current_app, jsonify, render_template

from ..models import load_dashboard

log = logging.getLogger(__name__)

bp = Blueprint("display", __name__, url_prefix="/display")


def _load_dashboard_dict(dashboard_id: str) -> dict:
    """Load a dashboard file, return as dict, or abort 404."""
    ddir = Path(current_app.config.get("DASHBOARDS_DIR", "dashboards"))
    for ext in (".yaml", ".yml"):
        path = ddir / f"{dashboard_id}{ext}"
        if path.is_file():
            try:
                dash = load_dashboard(str(path))
                if dash is None:
                    break
                # Convert dataclass to dict
                if hasattr(dash, "to_dict"):
                    data = dash.to_dict()
                else:
                    data = {"title": dash.title, "refresh_sec": dash.refresh_sec,
                            "local_tz": dash.local_tz,
                            "widgets": [dict(id=w.id, type=w.type, title=w.title,
                                             pos=w.pos.to_dict() if hasattr(w.pos, "to_dict")
                                             else {"row": w.pos.row, "col": w.pos.col, "w": w.pos.w, "h": w.pos.h},
                                             config=w.config)
                                        for w in dash.widgets]}
                data.setdefault("id", dashboard_id)
                return data
            except Exception:
                log.exception("Error loading dashboard %r", dashboard_id)
                break
    abort(404)


def _widget_tags(data: dict) -> list[str]:
    """Unique non-empty widget config.tag values in order."""
    seen: set[str] = set()
    tags: list[str] = []
    for w in data.get("widgets") or []:
        tag = (w.get("config") or {}).get("tag", "")
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return tags


@bp.route("/<dashboard_id>")
def view(dashboard_id: str):
    data = _load_dashboard_dict(dashboard_id)
    proxy = current_app.config.get("PI_PROXY")
    return render_template("dashboard.html",
                           dashboard=data,
                           pi_config={"base_url": getattr(proxy, "base_url", "") if proxy else ""})


@bp.route("/<dashboard_id>/data")
def data(dashboard_id: str):
    data = _load_dashboard_dict(dashboard_id)
    tags = _widget_tags(data)
    proxy = current_app.config.get("PI_PROXY")
    if not tags or proxy is None:
        return {"error": "no tags or PI not configured"}, 200
    try:
        snaps = proxy.get_snapshots(tags)
    except Exception:
        log.exception("PI snapshot failed for %r", dashboard_id)
        return {}, 200
    return {t: snaps.get(t, {}) for t in tags}

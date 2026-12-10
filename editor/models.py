"""Data models and YAML persistence for the dashboard editor."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from typing import Any, Optional

import yaml

WIDGET_TYPES = ("chart", "value", "gauge", "run-status", "table")

DEFAULT_WIDGET_CONFIG: dict[str, Any] = {
    "tag": "",
    "display": "line",
    "color": "#4CAF50",
    "units": "",
}


def _default_config() -> dict[str, Any]:
    return dict(DEFAULT_WIDGET_CONFIG)


@dataclass
class WidgetPosition:
    row: int
    col: int
    w: int
    h: int

    def to_dict(self) -> dict[str, int]:
        return {"row": self.row, "col": self.col, "w": self.w, "h": self.h}


@dataclass
class WidgetDefinition:
    id: str
    type: str = "value"
    title: str = ""
    pos: WidgetPosition = field(default_factory=lambda: WidgetPosition(1, 1, 3, 1))
    config: dict[str, Any] = field(default_factory=_default_config)

    def __post_init__(self) -> None:
        # Fill in any missing config keys with defaults, preserving extras.
        merged = _default_config()
        merged.update(self.config or {})
        self.config = merged


@dataclass
class DashboardDefinition:
    title: str
    refresh_sec: int = 30
    widgets: list[WidgetDefinition] = field(default_factory=list)
    local_tz: str = "UTC"


# --------------------------------------------------------------------------- #
# Validation / parsing helpers
# --------------------------------------------------------------------------- #


def _as_int(value: Any, name: str, minimum: Optional[int] = None) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, got bool")
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer, got {value!r}") from None
    if minimum is not None and result < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {result}")
    return result


def _parse_pos(raw: Any, ctx: str) -> WidgetPosition:
    if not isinstance(raw, dict):
        raise ValueError(f"{ctx}.pos must be a mapping")
    missing = [k for k in ("row", "col", "w", "h") if k not in raw]
    if missing:
        raise ValueError(f"{ctx}.pos missing keys: {', '.join(missing)}")
    return WidgetPosition(
        row=_as_int(raw["row"], f"{ctx}.pos.row", 1),
        col=_as_int(raw["col"], f"{ctx}.pos.col", 1),
        w=_as_int(raw["w"], f"{ctx}.pos.w", 1),
        h=_as_int(raw["h"], f"{ctx}.pos.h", 1),
    )


def _parse_widget(raw: Any, index: int) -> WidgetDefinition:
    ctx = f"widgets[{index}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{ctx} must be a mapping")

    wid = raw.get("id")
    if wid is None or str(wid).strip() == "":
        raise ValueError(f"{ctx}.id is required")

    wtype = str(raw.get("type", "value"))
    if wtype not in WIDGET_TYPES:
        raise ValueError(
            f"{ctx}.type must be one of {', '.join(WIDGET_TYPES)}, got {wtype!r}"
        )

    if "pos" not in raw:
        raise ValueError(f"{ctx}.pos is required")

    config = raw.get("config") or {}
    if not isinstance(config, dict):
        raise ValueError(f"{ctx}.config must be a mapping")

    title = raw.get("title")
    return WidgetDefinition(
        id=str(wid),
        type=wtype,
        title="" if title is None else str(title),
        pos=_parse_pos(raw["pos"], ctx),
        config=dict(config),
    )


def _parse_dashboard(data: Any) -> DashboardDefinition:
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("dashboard file must contain a top-level mapping")

    title = data.get("title")
    title = "" if title is None else str(title)

    refresh_sec = _as_int(data.get("refresh_sec", 30), "refresh_sec", 1)

    local_tz = str(data.get("local_tz") or "UTC")

    raw_widgets = data.get("widgets") or []
    if not isinstance(raw_widgets, list):
        raise ValueError("widgets must be a list")

    widgets = [_parse_widget(w, i) for i, w in enumerate(raw_widgets)]

    seen: set[str] = set()
    for w in widgets:
        if w.id in seen:
            raise ValueError(f"duplicate widget id {w.id!r}")
        seen.add(w.id)

    return DashboardDefinition(
        title=title,
        refresh_sec=refresh_sec,
        widgets=widgets,
        local_tz=local_tz,
    )


# --------------------------------------------------------------------------- #
# YAML dumper with nice formatting
# --------------------------------------------------------------------------- #


class _QuotedStr(str):
    """String value that should be emitted with double quotes."""


class _FlowDict(dict):
    """Mapping that should be emitted in flow style: {a: 1, b: 2}."""


class _DashboardDumper(yaml.SafeDumper):
    def increase_indent(self, flow: bool = False, indentless: bool = False):
        # Indent list items under their parent key ("widgets:\n  - id: ...").
        return super().increase_indent(flow, False)


def _represent_quoted_str(dumper: yaml.SafeDumper, data: _QuotedStr):
    return dumper.represent_scalar("tag:yaml.org,2002:str", str(data), style='"')


def _represent_flow_dict(dumper: yaml.SafeDumper, data: _FlowDict):
    return dumper.represent_mapping(
        "tag:yaml.org,2002:map", data.items(), flow_style=True
    )


def _represent_dict_ordered(dumper: yaml.SafeDumper, data: dict):
    # Preserve insertion order instead of sorting keys.
    return dumper.represent_mapping("tag:yaml.org,2002:map", data.items())


_DashboardDumper.add_representer(_QuotedStr, _represent_quoted_str)
_DashboardDumper.add_representer(_FlowDict, _represent_flow_dict)
_DashboardDumper.add_representer(dict, _represent_dict_ordered)


def _quote_values(value: Any) -> Any:
    """Recursively wrap string values so they are emitted double-quoted."""
    if isinstance(value, str):
        return _QuotedStr(value)
    if isinstance(value, dict):
        return {k: _quote_values(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_quote_values(v) for v in value]
    return value


def _widget_to_dict(w: WidgetDefinition) -> dict[str, Any]:
    config: dict[str, Any] = {}
    # Known keys first in a stable order, then any extras.
    for key in DEFAULT_WIDGET_CONFIG:
        if key in w.config:
            config[key] = w.config[key]
    for key, val in w.config.items():
        if key not in config:
            config[key] = val

    return {
        "id": _QuotedStr(w.id),
        "type": _QuotedStr(w.type),
        "title": _QuotedStr(w.title),
        "pos": _FlowDict(w.pos.to_dict()),
        "config": _quote_values(config),
    }


def _dashboard_to_dict(dash: DashboardDefinition) -> dict[str, Any]:
    return {
        "title": _QuotedStr(dash.title),
        "refresh_sec": int(dash.refresh_sec),
        "local_tz": _QuotedStr(dash.local_tz),
        "widgets": [_widget_to_dict(w) for w in dash.widgets],
    }


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def load_dashboard(path: str) -> Optional[DashboardDefinition]:
    """Load and validate a dashboard YAML file.

    Returns None if the file does not exist. Raises ValueError if the file
    exists but is malformed or fails validation.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except (FileNotFoundError, IsADirectoryError):
        return None
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML in {path}: {exc}") from exc

    return _parse_dashboard(data)


def save_dashboard(path: str, dash: DashboardDefinition) -> None:
    """Serialize a dashboard to YAML, writing atomically."""
    text = yaml.dump(
        _dashboard_to_dict(dash),
        Dumper=_DashboardDumper,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=1000,
    )

    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".dash-", suffix=".yaml.tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass
        raise


def list_dashboards(dashboards_dir: str) -> list[dict[str, Any]]:
    """List dashboards in a directory.

    Returns a list of {id, title, path, widget_count, updated_epoch}, sorted
    by title. Returns an empty list if the directory does not exist. Files
    that cannot be parsed are skipped.
    """
    try:
        entries = os.listdir(dashboards_dir)
    except (FileNotFoundError, NotADirectoryError):
        return []

    results: list[dict[str, Any]] = []
    for name in entries:
        stem, ext = os.path.splitext(name)
        if ext.lower() not in (".yaml", ".yml") or name.startswith("."):
            continue
        path = os.path.join(dashboards_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            dash = load_dashboard(path)
            updated = int(os.path.getmtime(path))
        except (ValueError, OSError):
            continue
        if dash is None:
            continue
        results.append(
            {
                "id": stem,
                "title": dash.title or stem,
                "path": path,
                "widget_count": len(dash.widgets),
                "updated_epoch": updated,
            }
        )

    results.sort(key=lambda d: (str(d["title"]).lower(), d["id"]))
    return results

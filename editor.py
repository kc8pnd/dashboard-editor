#!/usr/bin/env python3
"""
Dashboard Editor — visual web GUI for industrial PI-process dashboards.

Usage:
    python editor.py              # run with auto-reload
    python editor.py --no-reload  # run server directly (no file watcher)
"""

import logging
import os
import py_compile
import subprocess
import sys
import time

import yaml
from flask import Flask, redirect, render_template, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.yaml")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("dashboard-editor")


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def load_config() -> dict:
    if not os.path.exists(CONFIG_PATH):
        log.warning("Config file not found at %s — copy config.example.yaml to config.yaml", CONFIG_PATH)
        return {}
    try:
        with open(CONFIG_PATH) as f:
            cfg = yaml.safe_load(f) or {}
        log.info("Loaded config from %s", CONFIG_PATH)
        return cfg
    except (OSError, yaml.YAMLError) as exc:
        log.error("Failed to load config: %s", exc)
        return {}


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------
def create_app(cfg: dict) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.secret_key = os.urandom(32)
    app.config["DASHBOARDS_DIR"] = os.path.join(BASE_DIR, "dashboards")
    app.config["_RAW_CFG"] = cfg

    from editor.pi_client import PIProxy

    pi_cfg = cfg.get("pi") or {}
    app.config["PI_PROXY"] = PIProxy(cfg) if isinstance(pi_cfg, dict) and pi_cfg.get("base_url") else None

    # Ensure dashboards directory exists
    os.makedirs(app.config["DASHBOARDS_DIR"], exist_ok=True)

    # Blueprints
    from editor.routes_editor import bp as editor_bp
    from editor.routes_pi import bp as pi_bp
    from editor.routes_display import bp as display_bp

    app.register_blueprint(editor_bp, url_prefix="/api/editor")
    app.register_blueprint(pi_bp, url_prefix="/api/pi")
    app.register_blueprint(display_bp)

    # Serve /editor page
    @app.route("/")
    def index():
        return redirect("/editor")

    @app.route("/editor")
    def editor_page():
        return render_template("editor.html")

    @app.route("/static/<path:filename>")
    def static_files(filename):
        return send_from_directory(os.path.join(BASE_DIR, "editor", "static"), filename)

    return app


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------
def run_server(cfg: dict):
    from waitress import serve

    app = create_app(cfg)
    port = int((cfg.get("server") or {}).get("port", 5005))
    threads = int((cfg.get("server") or {}).get("web_threads", 8))

    log.info("Dashboard Editor starting (pid %d)", os.getpid())
    log.info("  Config:         %s", CONFIG_PATH)
    log.info("  Dashboards dir: %s", app.config["DASHBOARDS_DIR"])
    log.info("  PI proxy:       %s", "enabled" if app.config["PI_PROXY"] else "disabled")
    log.info("  Listening on:   http://0.0.0.0:%d  (threads=%d)", port, threads)
    log.info("  Editor UI:      http://localhost:%d/editor", port)

    serve(app, host="0.0.0.0", port=port, threads=threads)


# ---------------------------------------------------------------------------
# Auto-reloader (same pattern as Grind_ODS.py)
# ---------------------------------------------------------------------------
def _check_syntax() -> bool:
    try:
        py_compile.compile(os.path.abspath(__file__), doraise=True)
        return True
    except py_compile.PyCompileError as exc:
        log.warning("Syntax error in %s: %s — keeping old version running", __file__, exc)
        return False


def main():
    no_reload = "--no-reload" in sys.argv[1:]

    if no_reload:
        run_server(load_config())
        return

    # Auto-reload mode: restart when this file changes
    import __main__ as main_mod
    if not hasattr(main_mod, '__file__'):
        run_server(load_config())
        return

    mtime = os.path.getmtime(__file__)
    log.info("Auto-reload enabled (--no-reload to disable). Watching %s", __file__)

    while True:
        cfg = load_config()
        server = subprocess.Popen(
            [sys.executable, __file__, "--no-reload"] + [a for a in sys.argv[1:] if a != "--no-reload"],
            cwd=BASE_DIR,
        )
        try:
            while True:
                time.sleep(1)
                if server.poll() is not None:
                    log.warning("Server exited; restarting...")
                    break
                new_mtime = os.path.getmtime(__file__)
                if new_mtime != mtime:
                    log.info("Change detected in %s — checking syntax...", __file__)
                    mtime = new_mtime
                    if _check_syntax():
                        log.info("Syntax OK — restarting server")
                        server.terminate()
                        try:
                            server.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            server.kill()
                            server.wait()
                        break
                    else:
                        log.warning("Syntax error — keeping old version running")
                        mtime = new_mtime  # won't re-trigger until next save
        except KeyboardInterrupt:
            server.terminate()
            server.wait()
            break


if __name__ == "__main__":
    main()

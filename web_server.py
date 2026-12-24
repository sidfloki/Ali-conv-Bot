"""Lightweight Flask web server for Render health checks and protected /admin dashboard."""

from __future__ import annotations

import hmac
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from functools import wraps
from typing import Any, Callable, Deque, Dict, List, Optional

from flask import Flask, Response, jsonify, render_template_string, request

from config import Config
from database import Database
from elevenlabs_service import ElevenLabsService


class MemoryLogHandler(logging.Handler):
    """Thread-safe ring buffer logging handler for inspecting recent logs in /admin."""

    def __init__(self, maxlen: int = 200) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._records: Deque[Dict[str, str]] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            with self._lock:
                self._records.append(
                    {
                        "time": ts,
                        "level": record.levelname,
                        "name": record.name,
                        "message": msg,
                    }
                )
        except Exception:
            self.handleError(record)

    def get_logs(self, limit: int = 100) -> List[Dict[str, str]]:
        with self._lock:
            items = list(self._records)
        return list(reversed(items[-limit:]))


class RuntimeStatus:
    """Shared runtime telemetry between the Telegram polling thread and Flask server."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started_at: float = time.time()
        self.polling_running: bool = False
        self.last_poll_error: str = ""
        self.restart_count: int = 0
        self.bot_username: str = ""

    def update(
        self,
        *,
        polling_running: Optional[bool] = None,
        last_poll_error: Optional[str] = None,
        increment_restarts: bool = False,
        bot_username: Optional[str] = None,
    ) -> None:
        with self._lock:
            if polling_running is not None:
                self.polling_running = polling_running
            if last_poll_error is not None:
                self.last_poll_error = last_poll_error
            if increment_restarts:
                self.restart_count += 1
            if bot_username is not None:
                self.bot_username = bot_username

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            uptime = int(time.time() - self.started_at)
            return {
                "uptime_seconds": uptime,
                "polling_running": self.polling_running,
                "last_poll_error": self.last_poll_error,
                "restart_count": self.restart_count,
                "bot_username": self.bot_username,
            }


ADMIN_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Ali TTS Bot - Admin Dashboard</title>
  <style>
    :root {
      --bg: #0b1220;
      --card: #121c30;
      --border: #223252;
      --text: #e6edf7;
      --muted: #93a4c3;
      --accent: #38bdf8;
      --ok: #22c55e;
      --warn: #f59e0b;
      --bad: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 24px;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg); color: var(--text); line-height: 1.5;
    }
    .container { max-width: 1200px; margin: 0 auto; }
    header {
      display: flex; flex-wrap: wrap; gap: 12px;
      justify-content: space-between; align-items: center;
      margin-bottom: 24px; padding-bottom: 16px; border-bottom: 1px solid var(--border);
    }
    h1 { margin: 0; font-size: 1.45rem; }
    .sub { color: var(--muted); font-size: 0.9rem; }
    .actions { display: flex; gap: 10px; align-items: center; }
    .btn {
      display: inline-block; padding: 8px 14px; border-radius: 8px;
      background: #1e2d4a; color: var(--text); text-decoration: none;
      border: 1px solid var(--border); font-size: 0.85rem;
    }
    .btn:hover { border-color: var(--accent); }
    .badge {
      display: inline-block; padding: 2px 8px; border-radius: 999px;
      font-size: 0.78rem; font-weight: 600;
    }
    .badge-ok { background: rgba(34,197,94,0.16); color: var(--ok); }
    .badge-bad { background: rgba(239,68,68,0.16); color: var(--bad); }
    .badge-warn { background: rgba(245,158,11,0.16); color: var(--warn); }
    .grid {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 14px; margin-bottom: 20px;
    }
    .card {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 12px; padding: 16px; margin-bottom: 18px;
    }
    .stat-label { color: var(--muted); font-size: 0.82rem; }
    .stat-value { font-size: 1.6rem; font-weight: 700; margin-top: 4px; }
    .stat-sub { color: var(--muted); font-size: 0.8rem; margin-top: 4px; }
    h2 { margin: 0 0 12px 0; font-size: 1.05rem; color: var(--accent); }
    .progress-wrap {
      width: 100%; height: 10px; background: #0a101d;
      border-radius: 999px; overflow: hidden; margin: 10px 0;
      border: 1px solid var(--border);
    }
    .progress-bar { height: 100%; background: linear-gradient(90deg, #38bdf8, #818cf8); }
    table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
    th, td {
      text-align: left; padding: 9px 10px;
      border-bottom: 1px solid var(--border); vertical-align: top;
    }
    th { color: var(--muted); font-weight: 600; }
    .table-wrap { overflow-x: auto; }
    pre.logs {
      background: #070c16; border: 1px solid var(--border); border-radius: 8px;
      padding: 12px; max-height: 360px; overflow-y: auto;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.78rem; margin: 0; white-space: pre-wrap; word-break: break-word;
    }
    .kv { display: flex; flex-wrap: wrap; gap: 18px; font-size: 0.9rem; }
    .kv div strong { color: var(--muted); font-weight: 500; }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>Ali TTS Bot &mdash; Admin Dashboard</h1>
        <div class="sub">Bot: @{{ bot_username }} &bull; Uptime: {{ runtime.uptime_human }} &bull; Updated {{ now_utc }}</div>
      </div>
      <div class="actions">
        {% if runtime.polling_running %}
          <span class="badge badge-ok">Polling Active</span>
        {% else %}
          <span class="badge badge-bad">Polling Stopped</span>
        {% endif %}
        <a class="btn" href="?refresh=1{% if token_param %}&amp;token={{ token_param }}{% endif %}">Refresh Live Quota</a>
      </div>
    </header>

    <div class="grid">
      <div class="card">
        <div class="stat-label">Total Users</div>
        <div class="stat-value">{{ stats.total_users }}</div>
        <div class="stat-sub">Active 24h: {{ stats.active_24h }} &bull; 7d: {{ stats.active_7d }} &bull; Banned: {{ stats.banned_users }}</div>
      </div>
      <div class="card">
        <div class="stat-label">TTS Conversions</div>
        <div class="stat-value">{{ stats.total_conversions }}</div>
        <div class="stat-sub">Today: {{ stats.today_conversions }} &bull; Failed: {{ stats.failed_conversions }}</div>
      </div>
      <div class="card">
        <div class="stat-label">Characters Consumed</div>
        <div class="stat-value">{{ "{:,}".format(stats.total_characters) }}</div>
        <div class="stat-sub">Today: {{ "{:,}".format(stats.today_characters) }} chars</div>
      </div>
      <div class="card">
        <div class="stat-label">Forced Subscription</div>
        <div class="stat-value">
          {% if forced_sub_enabled %}
            <span class="badge badge-ok">ENABLED</span>
          {% else %}
            <span class="badge badge-warn">DISABLED</span>
          {% endif %}
        </div>
        <div class="stat-sub">Channel: {{ channel_label }} &bull; Admins: {{ admin_count }}</div>
      </div>
    </div>

    <div class="card">
      <h2>ElevenLabs API &amp; Quota Status</h2>
      {% if el_health.ok %}
        <div class="kv">
          <div><strong>API Status:</strong> <span class="badge badge-ok">Healthy ({{ el_health.latency_ms }} ms)</span></div>
          <div><strong>Tier:</strong> {{ el_health.tier }}</div>
          <div><strong>Subscription:</strong> {{ el_health.status }}</div>
          {% if el_health.character_limit %}
            <div><strong>Used:</strong> {{ "{:,}".format(el_health.character_count or 0) }} / {{ "{:,}".format(el_health.character_limit) }}</div>
            <div><strong>Remaining:</strong> {{ "{:,}".format(el_health.remaining or 0) }}</div>
          {% endif %}
        </div>
        {% if el_health.character_limit %}
          <div class="progress-wrap">
            <div class="progress-bar" style="width: {{ quota_pct }}%;"></div>
          </div>
          <div class="stat-sub">{{ quota_pct }}% quota used{% if el_reset_utc %} &bull; Resets: {{ el_reset_utc }}{% endif %}</div>
        {% endif %}
        {% if el_health.error %}
          <div class="stat-sub">{{ el_health.error }}</div>
        {% endif %}
      {% else %}
        <div><span class="badge badge-bad">Error ({{ el_health.latency_ms }} ms)</span> {{ el_health.error }}</div>
      {% endif %}
      {% if runtime.last_poll_error %}
        <div class="stat-sub" style="color: var(--bad); margin-top: 8px;">Last Polling Error: {{ runtime.last_poll_error }}</div>
      {% endif %}
    </div>

    <div class="card">
      <h2>Recent TTS Conversions</h2>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Time (UTC)</th>
              <th>User</th>
              <th>Voice</th>
              <th>Model</th>
              <th>Chars</th>
              <th>Status</th>
              <th>Text Preview</th>
            </tr>
          </thead>
          <tbody>
            {% for c in recent_conversions %}
              <tr>
                <td>{{ c.created_at }}</td>
                <td>{{ c.user_id }}{% if c.username %} (@{{ c.username }}){% endif %}</td>
                <td>{{ c.voice_name or c.voice_id }}</td>
                <td>{{ c.model_id }}</td>
                <td>{{ c.char_count }} ({{ c.chunks_count }}p)</td>
                <td>
                  {% if c.status == 'success' %}
                    <span class="badge badge-ok">ok</span>
                  {% else %}
                    <span class="badge badge-bad">error</span>
                  {% endif %}
                </td>
                <td>{{ c.text_preview }}</td>
              </tr>
            {% else %}
              <tr><td colspan="7" style="color: var(--muted);">No conversions recorded yet.</td></tr>
            {% endfor %}
          </tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <h2>Recent Users</h2>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>User ID</th>
              <th>Name / Username</th>
              <th>Conversions</th>
              <th>Characters</th>
              <th>Model</th>
              <th>Status</th>
              <th>Last Active</th>
            </tr>
          </thead>
          <tbody>
            {% for u in recent_users %}
              <tr>
                <td>{{ u.user_id }}</td>
                <td>{{ u.first_name }}{% if u.username %} (@{{ u.username }}){% endif %}</td>
                <td>{{ u.total_conversions }}</td>
                <td>{{ "{:,}".format(u.total_characters) }}</td>
                <td>{{ u.selected_model_id }}</td>
                <td>
                  {% if u.is_banned %}
                    <span class="badge badge-bad">Banned</span>
                  {% else %}
                    <span class="badge badge-ok">Active</span>
                  {% endif %}
                </td>
                <td>{{ u.last_active_at }}</td>
              </tr>
            {% else %}
              <tr><td colspan="7" style="color: var(--muted);">No users yet.</td></tr>
            {% endfor %}
          </tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <h2>Recent Logs (Latest {{ logs|length }})</h2>
      <pre class="logs">{% for entry in logs %}[{{ entry.time }}] [{{ entry.level }}] {{ entry.message }}
{% else %}No logs captured yet.{% endfor %}</pre>
    </div>
  </div>
</body>
</html>"""


def _format_duration(seconds: int) -> str:
    days, rem = divmod(max(0, seconds), 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if mins or hours or days:
        parts.append(f"{mins}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def create_flask_app(
    config: Config,
    db: Database,
    elevenlabs: ElevenLabsService,
    runtime: RuntimeStatus,
    log_handler: MemoryLogHandler,
) -> Flask:
    """Create and configure the Flask web server for /health and /admin."""
    app = Flask(__name__)
    quota_cache_lock = threading.Lock()
    quota_cache: Dict[str, Any] = {"ts": 0.0, "data": None}

    def _get_cached_el_health(force: bool = False) -> Dict[str, Any]:
        now = time.time()
        with quota_cache_lock:
            if not force and quota_cache["data"] is not None and (now - quota_cache["ts"]) < 60:
                return dict(quota_cache["data"])
        health = elevenlabs.health_check()
        with quota_cache_lock:
            quota_cache["ts"] = now
            quota_cache["data"] = dict(health)
        return health

    def _is_authorized() -> bool:
        # 1. Token via query string, X-Admin-Token header, or Bearer Authorization
        token_candidates = [
            request.args.get("token", ""),
            request.headers.get("X-Admin-Token", ""),
        ]
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token_candidates.append(auth_header[7:].strip())

        for candidate in token_candidates:
            if candidate and (
                hmac.compare_digest(candidate, config.admin_web_token)
                or hmac.compare_digest(candidate, config.admin_web_password)
            ):
                return True

        # 2. HTTP Basic Auth
        auth = request.authorization
        if auth and auth.username is not None and auth.password is not None:
            user_ok = hmac.compare_digest(auth.username, config.admin_web_user)
            pass_ok = hmac.compare_digest(auth.password, config.admin_web_password)
            if user_ok and pass_ok:
                return True

        return False

    def require_admin_auth(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not _is_authorized():
                return Response(
                    "Authentication required. Provide Basic Auth or ?token=<ADMIN_WEB_TOKEN>.",
                    status=401,
                    headers={"WWW-Authenticate": 'Basic realm="Ali TTS Admin"'},
                )
            return fn(*args, **kwargs)

        return wrapper

    @app.get("/")
    def index() -> tuple[Response, int]:
        rt = runtime.snapshot()
        return jsonify(
            {
                "service": "ali-telegram-tts-bot",
                "bot": f"@{rt['bot_username'] or config.bot_username}",
                "status": "running",
                "polling_running": rt["polling_running"],
                "uptime_seconds": rt["uptime_seconds"],
            }
        ), 200

    @app.get("/health")
    def health() -> tuple[Response, int]:
        db_ok = db.ping()
        rt = runtime.snapshot()
        status_code = 200 if db_ok else 503
        return jsonify(
            {
                "status": "ok" if db_ok else "degraded",
                "db_ok": db_ok,
                "polling_running": rt["polling_running"],
                "uptime_seconds": rt["uptime_seconds"],
                "restart_count": rt["restart_count"],
                "bot_username": rt["bot_username"] or config.bot_username,
            }
        ), status_code

    @app.get("/admin")
    @require_admin_auth
    def admin_page() -> str:
        force_refresh = request.args.get("refresh") == "1"
        rt = runtime.snapshot()
        rt["uptime_human"] = _format_duration(rt["uptime_seconds"])

        stats = db.get_stats()
        _, _, channel_label = db.get_required_channel_info()
        forced_sub_enabled = db.is_forced_sub_enabled()
        admin_count = len(db.get_all_admin_ids())
        el_health = _get_cached_el_health(force=force_refresh)

        limit = el_health.get("character_limit") or 0
        used = el_health.get("character_count") or 0
        quota_pct = min(100, round((used / limit) * 100, 1)) if limit > 0 else 0

        reset_unix = el_health.get("next_reset_unix")
        el_reset_utc = (
            datetime.fromtimestamp(int(reset_unix), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            if reset_unix
            else ""
        )

        return render_template_string(
            ADMIN_HTML_TEMPLATE,
            bot_username=rt["bot_username"] or config.bot_username,
            now_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            runtime=rt,
            stats=stats,
            channel_label=channel_label,
            forced_sub_enabled=forced_sub_enabled,
            admin_count=admin_count,
            el_health=el_health,
            quota_pct=quota_pct,
            el_reset_utc=el_reset_utc,
            recent_conversions=db.get_recent_conversions(15),
            recent_users=db.get_recent_users(15),
            logs=log_handler.get_logs(100),
            token_param=request.args.get("token", ""),
        )

    @app.get("/admin/api/stats")
    @require_admin_auth
    def admin_api_stats() -> tuple[Response, int]:
        force_refresh = request.args.get("refresh") == "1"
        rt = runtime.snapshot()
        _, channel_url, channel_label = db.get_required_channel_info()
        return jsonify(
            {
                "runtime": rt,
                "stats": db.get_stats(),
                "forced_sub": {
                    "enabled": db.is_forced_sub_enabled(),
                    "channel": channel_label,
                    "url": channel_url,
                },
                "admin_ids": db.get_all_admin_ids(),
                "elevenlabs": _get_cached_el_health(force=force_refresh),
                "recent_conversions": db.get_recent_conversions(15),
                "recent_logs": log_handler.get_logs(50),
            }
        ), 200

    return app

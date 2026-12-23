"""Built-in lightweight Flask web dashboard for monitoring and controlling any-to-any cloud migrations."""

from __future__ import annotations

import logging
import threading
from typing import Optional

from flask import Flask, Response, jsonify

from .config import Config
from .engine import TransferEngine
from .state import StateStore

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>CloudBridge — Universal Cloud Drive Migration</title>
<style>
  :root {
    --bg: #0b1020; --card: #141b2d; --card2: #1b243b; --border: #27324d;
    --text: #e6edf7; --muted: #93a3be; --accent: #4f8cff; --ok: #22c55e;
    --warn: #f59e0b; --err: #ef4444;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: var(--bg); color: var(--text); line-height: 1.45; }
  .wrap { max-width: 1120px; margin: 0 auto; padding: 24px 20px 60px; }
  header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 20px; }
  h1 { margin: 0; font-size: 1.45rem; letter-spacing: -0.02em; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .route { font-size: 0.92rem; color: #93c5fd; font-weight: 500; background: rgba(79,140,255,.12);
           border: 1px solid rgba(79,140,255,.3); padding: 3px 10px; border-radius: 999px; }
  .subtitle { color: var(--muted); font-size: 0.9rem; margin-top: 4px; }
  .badge { display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 0.76rem;
           font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; background: var(--card2); border: 1px solid var(--border); }
  .badge.running { color: var(--ok); border-color: rgba(34,197,94,.4); }
  .badge.paused, .badge.waiting_quota { color: var(--warn); border-color: rgba(245,158,11,.4); }
  .badge.completed { color: var(--ok); }
  .badge.completed_with_errors, .badge.failed { color: var(--err); border-color: rgba(239,68,68,.4); }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; }
  button { background: var(--card2); color: var(--text); border: 1px solid var(--border);
           padding: 8px 14px; border-radius: 8px; font-size: 0.86rem; cursor: pointer; font-weight: 500; }
  button:hover { border-color: var(--accent); }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 16px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; margin-bottom: 16px; }
  .stat { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
  .stat .label { color: var(--muted); font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em; }
  .stat .val { font-size: 1.35rem; font-weight: 700; margin-top: 4px; }
  .stat .sub { color: var(--muted); font-size: 0.8rem; margin-top: 2px; }
  .bar-bg { background: var(--card2); height: 14px; border-radius: 999px; overflow: hidden; border: 1px solid var(--border); }
  .bar-fill { background: linear-gradient(90deg, #3b82f6, #22c55e); height: 100%; width: 0%; transition: width .4s ease; }
  .bar-sm { height: 7px; margin-top: 6px; }
  .row-between { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; margin-bottom: 8px; }
  h2 { margin: 0 0 12px; font-size: 1rem; }
  table { width: 100%; border-collapse: collapse; font-size: 0.86rem; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.82rem; }
  .muted { color: var(--muted); }
  .err-text { color: #fca5a5; word-break: break-word; }
  .log-box { max-height: 240px; overflow-y: auto; font-family: ui-monospace, Consolas, monospace; font-size: 0.8rem; }
  .log-line { padding: 3px 0; border-bottom: 1px solid rgba(255,255,255,0.04); }
  .lvl-INFO { color: #93c5fd; } .lvl-WARN { color: #fcd34d; } .lvl-ERROR { color: #fca5a5; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>
        CloudBridge
        <span id="routeBadge" class="route">...</span>
        <span id="stateBadge" class="badge">loading</span>
      </h1>
      <div class="subtitle" id="statusMsg">Connecting to local transfer service...</div>
    </div>
    <div class="actions">
      <button id="pauseBtn" onclick="postAction('/api/pause')">Pause</button>
      <button id="resumeBtn" class="primary" onclick="postAction('/api/resume')" style="display:none">Resume</button>
      <button onclick="postAction('/api/rescan')">Rescan Source</button>
      <button onclick="postAction('/api/retry-failed')">Retry Failed</button>
    </div>
  </header>

  <div class="card">
    <div class="row-between">
      <strong>Overall Migration Progress</strong>
      <span id="pctLabel" class="mono">0.0%</span>
    </div>
    <div class="bar-bg"><div id="overallBar" class="bar-fill"></div></div>
    <div class="row-between" style="margin-top:8px; margin-bottom:0;">
      <span id="bytesLabel" class="muted">0 B / 0 B</span>
      <span id="etaLabel" class="muted">ETA: --</span>
    </div>
  </div>

  <div class="grid">
    <div class="stat"><div class="label">Speed (60s avg)</div><div class="val" id="speedVal">0 B/s</div><div class="sub">Direct RAM stream (0 disk)</div></div>
    <div class="stat"><div class="label">Files Completed</div><div class="val" id="completedVal">0</div><div class="sub" id="pendingSub">0 pending</div></div>
    <div class="stat"><div class="label">24h Uploaded</div><div class="val" id="quotaVal">0 B</div><div class="sub" id="quotaSub">Safety cap</div></div>
    <div class="stat"><div class="label">Failed / Skipped</div><div class="val" id="failedVal">0 / 0</div><div class="sub">Auto-retried on transient errors</div></div>
  </div>

  <div class="card">
    <h2>Active File Streams</h2>
    <div id="activeList" class="muted">No active streams right now.</div>
  </div>

  <div class="card" id="failedCard" style="display:none">
    <h2>Failed Files</h2>
    <table>
      <thead><tr><th>Path</th><th>Size</th><th>Retries</th><th>Error</th></tr></thead>
      <tbody id="failedBody"></tbody>
    </table>
  </div>

  <div class="card">
    <h2>Recent Activity</h2>
    <div id="eventsBox" class="log-box"></div>
  </div>
</div>

<script>
function fmtBytes(b) {
  if (!b || b <= 0) return '0 B';
  const u = ['B','KB','MB','GB','TB'];
  let i = 0, v = b;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return (i === 0 ? v.toFixed(0) : v.toFixed(2)) + ' ' + u[i];
}
function fmtDuration(sec) {
  if (sec === null || sec === undefined || !isFinite(sec)) return '--';
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  if (h > 24) return Math.floor(h / 24) + 'd ' + (h % 24) + 'h';
  if (h > 0) return h + 'h ' + m + 'm';
  if (m > 0) return m + 'm ' + s + 's';
  return s + 's';
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
async function postAction(url) {
  await fetch(url, { method: 'POST' });
  await refresh();
}
async function refresh() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();
    const s = d.summary;

    document.getElementById('routeBadge').textContent = (s.source_provider || d.source) + ' → ' + (s.dest_provider || d.destination);
    const badge = document.getElementById('stateBadge');
    badge.textContent = s.engine_state;
    badge.className = 'badge ' + s.engine_state;
    document.getElementById('statusMsg').textContent = s.status_message || '';

    const isPaused = d.paused;
    document.getElementById('pauseBtn').style.display = isPaused ? 'none' : 'inline-block';
    document.getElementById('resumeBtn').style.display = isPaused ? 'inline-block' : 'none';

    const pct = Math.min(100, s.percent_bytes || 0);
    document.getElementById('pctLabel').textContent = pct.toFixed(2) + '%';
    document.getElementById('overallBar').style.width = pct + '%';
    document.getElementById('bytesLabel').textContent = fmtBytes(s.transferred_bytes) + ' / ' + fmtBytes(s.total_bytes);
    document.getElementById('etaLabel').textContent = 'ETA: ' + fmtDuration(s.eta_seconds);

    document.getElementById('speedVal').textContent = fmtBytes(s.speed_bps) + '/s';
    document.getElementById('completedVal').textContent = s.counts.completed + ' / ' + s.total_files;
    document.getElementById('pendingSub').textContent = s.counts.pending + ' pending, ' + s.counts.in_progress + ' active';
    document.getElementById('quotaVal').textContent = fmtBytes(s.bytes_last_24h);
    document.getElementById('quotaSub').textContent = d.daily_limit_gb > 0 ? ('Safety cap: ' + d.daily_limit_gb + ' GB / 24h') : 'No 24h cap';
    document.getElementById('failedVal').textContent = s.counts.failed + ' / ' + s.counts.skipped;

    const activeEl = document.getElementById('activeList');
    if (!d.active.length) {
      activeEl.innerHTML = '<div class="muted">No files currently streaming.</div>';
    } else {
      activeEl.innerHTML = d.active.map(f => {
        const fp = f.size > 0 ? Math.min(100, (f.bytes_uploaded / f.size) * 100) : 100;
        return `<div style="margin-bottom:12px;">
          <div class="row-between" style="margin-bottom:2px;">
            <span class="mono">${esc(f.path)}</span>
            <span class="mono muted">${fmtBytes(f.bytes_uploaded)} / ${fmtBytes(f.size)} (${fp.toFixed(1)}%)</span>
          </div>
          <div class="bar-bg bar-sm"><div class="bar-fill" style="width:${fp}%"></div></div>
        </div>`;
      }).join('');
    }

    const failedCard = document.getElementById('failedCard');
    if (d.failed.length) {
      failedCard.style.display = 'block';
      document.getElementById('failedBody').innerHTML = d.failed.map(f =>
        `<tr><td class="mono">${esc(f.path)}</td><td>${fmtBytes(f.size)}</td><td>${f.retry_count}</td><td class="err-text">${esc(f.last_error)}</td></tr>`
      ).join('');
    } else {
      failedCard.style.display = 'none';
    }

    document.getElementById('eventsBox').innerHTML = d.events.map(e => {
      const t = new Date(e.ts * 1000).toLocaleTimeString();
      return `<div class="log-line"><span class="muted">${t}</span> <span class="lvl-${esc(e.level)}">[${esc(e.level)}]</span> ${esc(e.message)}</div>`;
    }).join('');
  } catch (e) {
    document.getElementById('statusMsg').textContent = 'Disconnected from server...';
  }
}
refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""


def create_dashboard_app(state: StateStore, config: Config, engine: Optional[TransferEngine] = None) -> Flask:
    app = Flask(__name__)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    @app.get("/")
    def index() -> Response:
        return Response(DASHBOARD_HTML, mimetype="text/html")

    @app.get("/api/status")
    def api_status():
        return jsonify(
            {
                "source": config.source.provider,
                "destination": config.destination.provider,
                "summary": state.get_summary(),
                "active": state.get_active_files(),
                "failed": state.get_failed_files(limit=50),
                "skipped": state.get_skipped_files(limit=50),
                "events": state.get_recent_events(limit=60),
                "paused": engine.is_paused if engine else False,
                "daily_limit_gb": config.daily_upload_limit_gb,
            }
        )

    @app.post("/api/pause")
    def api_pause():
        if engine:
            engine.pause()
        return jsonify({"ok": True, "paused": True})

    @app.post("/api/resume")
    def api_resume():
        if engine:
            engine.resume()
        return jsonify({"ok": True, "paused": False})

    @app.post("/api/rescan")
    def api_rescan():
        if engine:
            engine.request_rescan()
        return jsonify({"ok": True})

    @app.post("/api/retry-failed")
    def api_retry_failed():
        count = engine.retry_failed() if engine else state.requeue_failed()
        return jsonify({"ok": True, "requeued": count})

    return app


class DashboardServer:
    """Runs the Flask dashboard in a lightweight background daemon thread."""

    def __init__(self, state: StateStore, config: Config, engine: Optional[TransferEngine] = None) -> None:
        self.config = config
        self.app = create_dashboard_app(state, config, engine)
        self._server = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> str:
        from werkzeug.serving import make_server

        self._server = make_server(self.config.dashboard_host, self.config.dashboard_port, self.app, threaded=True)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://{self.config.dashboard_host}:{self.config.dashboard_port}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

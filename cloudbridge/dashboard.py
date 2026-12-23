"""Built-in Web Control Center for CloudBridge — full setup, OAuth, settings, Windows service & live monitoring."""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Optional

from flask import Flask, Response, jsonify, request

from .config import Config
from .engine import TransferEngine
from .service_manager import ServiceController
from .state import StateStore

WEB_UI_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>CloudBridge — Universal Cloud Drive Migration</title>
<style>
  :root {
    --bg: #0b1020; --card: #131a2c; --card2: #1a233a; --border: #273452;
    --text: #e6edf7; --muted: #93a3be; --accent: #4f8cff; --accent-hover: #3b7bff;
    --ok: #22c55e; --warn: #f59e0b; --err: #ef4444;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: var(--bg); color: var(--text); line-height: 1.48; }
  .wrap { max-width: 1140px; margin: 0 auto; padding: 22px 20px 70px; }
  header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 14px; margin-bottom: 18px; }
  h1 { margin: 0; font-size: 1.45rem; letter-spacing: -0.02em; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .route { font-size: 0.88rem; color: #93c5fd; font-weight: 600; background: rgba(79,140,255,.12);
           border: 1px solid rgba(79,140,255,.32); padding: 3px 11px; border-radius: 999px; }
  .subtitle { color: var(--muted); font-size: 0.9rem; margin-top: 4px; }
  .badge { display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 0.74rem;
           font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; background: var(--card2); border: 1px solid var(--border); }
  .badge.ok, .badge.running, .badge.completed { color: var(--ok); border-color: rgba(34,197,94,.45); }
  .badge.warn, .badge.paused, .badge.waiting_quota, .badge.scanning { color: var(--warn); border-color: rgba(245,158,11,.45); }
  .badge.err, .badge.failed, .badge.completed_with_errors { color: var(--err); border-color: rgba(239,68,68,.45); }

  .tabs { display: flex; gap: 6px; border-bottom: 1px solid var(--border); margin-bottom: 18px; }
  .tab { background: transparent; border: none; border-bottom: 2px solid transparent; color: var(--muted);
         padding: 10px 16px; font-size: 0.92rem; font-weight: 600; cursor: pointer; border-radius: 8px 8px 0 0; }
  .tab:hover { color: var(--text); }
  .tab.active { color: #fff; border-bottom-color: var(--accent); background: rgba(79,140,255,.08); }
  .tab-panel { display: none; }
  .tab-panel.active { display: block; }

  .actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  button { background: var(--card2); color: var(--text); border: 1px solid var(--border);
           padding: 8px 14px; border-radius: 8px; font-size: 0.86rem; cursor: pointer; font-weight: 500; transition: .15s; }
  button:hover { border-color: var(--accent); }
  button:disabled { opacity: .45; cursor: not-allowed; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }
  button.primary:hover { background: var(--accent-hover); }
  button.success { background: #16a34a; border-color: #16a34a; color: #fff; font-weight: 600; }
  button.danger { background: rgba(239,68,68,.15); border-color: rgba(239,68,68,.45); color: #fca5a5; }
  button.sm { padding: 5px 10px; font-size: 0.8rem; }

  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 16px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin-bottom: 16px; }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; }
  .stat { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
  .stat .label { color: var(--muted); font-size: 0.76rem; text-transform: uppercase; letter-spacing: 0.04em; }
  .stat .val { font-size: 1.35rem; font-weight: 700; margin-top: 4px; }
  .stat .sub { color: var(--muted); font-size: 0.8rem; margin-top: 2px; }

  .bar-bg { background: var(--card2); height: 14px; border-radius: 999px; overflow: hidden; border: 1px solid var(--border); }
  .bar-fill { background: linear-gradient(90deg, #3b82f6, #22c55e); height: 100%; width: 0%; transition: width .4s ease; }
  .bar-sm { height: 7px; margin-top: 6px; }
  .row-between { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
  h2 { margin: 0 0 12px; font-size: 1.02rem; }
  h3 { margin: 0 0 8px; font-size: 0.94rem; }

  label { display: block; font-size: 0.82rem; color: var(--muted); margin: 10px 0 4px; font-weight: 500; }
  input[type=text], input[type=password], input[type=number], select, textarea {
    width: 100%; padding: 9px 11px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--bg); color: var(--text); font-size: 0.88rem; font-family: inherit;
  }
  input:focus, select:focus, textarea:focus { outline: none; border-color: var(--accent); }
  textarea { min-height: 82px; font-family: ui-monospace, Consolas, monospace; font-size: 0.82rem; }
  .checkbox-row { display: flex; align-items: center; gap: 8px; margin-top: 12px; }
  .checkbox-row input { width: auto; }

  .auth-box { background: rgba(79,140,255,.08); border: 1px solid rgba(79,140,255,.35); border-radius: 10px; padding: 12px 14px; margin-top: 12px; }
  .code-pill { display: inline-block; font-family: ui-monospace, Consolas, monospace; font-size: 1.25rem; font-weight: 700;
               letter-spacing: 0.12em; background: var(--bg); border: 1px solid var(--accent); padding: 6px 14px;
               border-radius: 8px; color: #fff; margin: 6px 8px 6px 0; }
  .help-box { margin-top: 10px; background: var(--card2); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-size: 0.82rem; color: var(--muted); }
  .help-box summary { cursor: pointer; color: #93c5fd; font-weight: 600; }
  .help-box ol { margin: 8px 0 2px; padding-left: 18px; }
  .help-box li { margin-bottom: 4px; }
  .help-box a { color: #93c5fd; }
  .hint { font-size: 0.78rem; color: var(--muted); margin-top: 4px; }
  .toast { position: fixed; bottom: 20px; right: 20px; background: #1e293b; border: 1px solid var(--accent);
           color: #fff; padding: 11px 16px; border-radius: 10px; font-size: 0.88rem; display: none; z-index: 99; max-width: 420px; box-shadow: 0 10px 30px rgba(0,0,0,.45); }
  .toast.err { border-color: var(--err); background: #2c1418; }

  table { width: 100%; border-collapse: collapse; font-size: 0.86rem; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; font-size: 0.76rem; text-transform: uppercase; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.82rem; }
  .muted { color: var(--muted); }
  .err-text { color: #fca5a5; word-break: break-word; }
  .ok-text { color: #86efac; }
  .log-box { max-height: 230px; overflow-y: auto; font-family: ui-monospace, Consolas, monospace; font-size: 0.8rem; }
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
        <span id="stateBadge" class="badge">idle</span>
      </h1>
      <div class="subtitle" id="statusMsg">Ready — configure your drives in Setup &amp; Accounts, then start migrating.</div>
    </div>
    <div class="actions">
      <button id="scanBtn" onclick="doPost('/api/scan')">Scan Source</button>
      <button id="startBtn" class="success" onclick="doPost('/api/start')">Start Migration</button>
      <button id="pauseBtn" onclick="doPost('/api/pause')" style="display:none">Pause</button>
      <button id="resumeBtn" class="primary" onclick="doPost('/api/resume')" style="display:none">Resume</button>
      <button id="stopBtn" class="danger" onclick="doPost('/api/stop')" style="display:none">Stop</button>
      <button onclick="doPost('/api/retry-failed')">Retry Failed</button>
    </div>
  </header>

  <nav class="tabs">
    <button class="tab active" data-tab="dashboard" onclick="switchTab('dashboard')">Migration Dashboard</button>
    <button class="tab" data-tab="setup" onclick="switchTab('setup')">Setup &amp; Accounts</button>
    <button class="tab" data-tab="settings" onclick="switchTab('settings')">Settings &amp; Background Service</button>
  </nav>

  <!-- ==================== TAB 1: MIGRATION DASHBOARD ==================== -->
  <section id="tab-dashboard" class="tab-panel active">
    <div class="card">
      <div class="row-between">
        <strong>Overall Migration Progress</strong>
        <span id="pctLabel" class="mono">0.00%</span>
      </div>
      <div class="bar-bg"><div id="overallBar" class="bar-fill"></div></div>
      <div class="row-between" style="margin-top:8px; margin-bottom:0;">
        <span id="bytesLabel" class="muted">0 B / 0 B</span>
        <span id="etaLabel" class="muted">ETA: --</span>
      </div>
    </div>

    <div class="grid">
      <div class="stat"><div class="label">Speed (60s avg)</div><div class="val" id="speedVal">0 B/s</div><div class="sub">Direct RAM stream (0 temp disk)</div></div>
      <div class="stat"><div class="label">Files Completed</div><div class="val" id="completedVal">0</div><div class="sub" id="pendingSub">0 pending</div></div>
      <div class="stat"><div class="label">24h Uploaded</div><div class="val" id="quotaVal">0 B</div><div class="sub" id="quotaSub">Safety cap</div></div>
      <div class="stat"><div class="label">Failed / Skipped</div><div class="val" id="failedVal">0 / 0</div><div class="sub">Auto-retried on transient errors</div></div>
    </div>

    <div class="card">
      <h2>Active File Streams</h2>
      <div id="activeList" class="muted">No files currently streaming. Configure accounts in <strong>Setup &amp; Accounts</strong>, then click <strong>Start Migration</strong>.</div>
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
  </section>

  <!-- ==================== TAB 2: SETUP & ACCOUNTS ==================== -->
  <section id="tab-setup" class="tab-panel">
    <div class="card">
      <div class="row-between">
        <h2>1. Choose Source &amp; Destination Drives</h2>
        <div class="actions">
          <button class="primary" onclick="saveSetup()">Save Configuration</button>
          <button onclick="testConnections()">Test Both Connections</button>
        </div>
      </div>
      <div class="grid-2">
        <div>
          <label>Source Provider (Transfer FROM)</label>
          <select id="srcProvider" onchange="renderProviderCards()"></select>
          <label>Source Subfolder (optional — leave blank for entire drive)</label>
          <input type="text" id="srcPath" placeholder="e.g. Photos/2024 or leave empty for full drive" />
        </div>
        <div>
          <label>Destination Provider (Transfer TO)</label>
          <select id="dstProvider" onchange="renderProviderCards()"></select>
          <label>Destination Root Folder / Prefix (leave blank for root)</label>
          <input type="text" id="dstPath" placeholder="e.g. CloudBridge Migration" />
        </div>
      </div>
      <div id="connCheckResult" style="margin-top:12px;"></div>
    </div>

    <div class="grid-2" id="providerCards"></div>
  </section>

  <!-- ==================== TAB 3: SETTINGS & BACKGROUND SERVICE ==================== -->
  <section id="tab-settings" class="tab-panel">
    <div class="grid-2">
      <div class="card">
        <h2>Transfer Performance &amp; Safety</h2>
        <label>Chunk Size (MB) — auto-aligned to destination provider</label>
        <input type="number" id="cfgChunkMb" min="1" max="128" />
        <label>Parallel File Streams (RAM ≈ concurrency × chunk size)</label>
        <input type="number" id="cfgConcurrency" min="1" max="16" />
        <label>Max Bandwidth Cap (Mbps — 0 = unlimited)</label>
        <input type="number" id="cfgBandwidth" min="0" step="1" />
        <label>Rolling 24h Upload Safety Limit (GB — 700 recommended for Google Drive, 0 = off)</label>
        <input type="number" id="cfgDailyLimit" min="0" step="10" />
        <label>Max Retries per File</label>
        <input type="number" id="cfgMaxRetries" min="1" max="50" />
        <label>Skip Patterns (one glob per line)</label>
        <textarea id="cfgSkipPatterns"></textarea>
        <div class="checkbox-row">
          <input type="checkbox" id="cfgVerifyExisting" />
          <label for="cfgVerifyExisting" style="margin:0; color:var(--text);">Check destination for existing files (avoid duplicates)</label>
        </div>
        <div class="actions" style="margin-top:16px;">
          <button class="primary" onclick="saveSettings()">Save Performance Settings</button>
        </div>
      </div>

      <div class="card">
        <div class="row-between">
          <h2>Background Auto-Start Service</h2>
          <span id="svcBadge" class="badge">checking</span>
        </div>
        <p class="muted" id="svcMsg" style="margin-top:0;">Checking background service status...</p>
        <p class="hint">
          When enabled on Windows, CloudBridge registers a user-level Scheduled Task (no admin rights required)
          that launches quietly in the background at login, keeps this dashboard available at
          <span class="mono">http://127.0.0.1:8765</span>, and automatically resumes transfers across reboots.
        </p>
        <div class="actions" style="margin-top:16px;">
          <button class="primary" id="svcInstallBtn" onclick="svcAction('/api/service/install')">Install &amp; Enable Auto-Start</button>
          <button id="svcStartBtn" onclick="svcAction('/api/service/start')">Start Now</button>
          <button id="svcStopBtn" onclick="svcAction('/api/service/stop')">Stop</button>
          <button class="danger" id="svcUninstallBtn" onclick="svcAction('/api/service/uninstall')">Uninstall</button>
        </div>
      </div>
    </div>
  </section>
</div>

<div id="toast" class="toast"></div>

<script>
let CONFIG = null;
let LAST_STATUS = null;

function toast(msg, isErr=false) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = 'toast' + (isErr ? ' err' : '');
  el.style.display = 'block';
  clearTimeout(window._toastT);
  window._toastT = setTimeout(() => el.style.display = 'none', 4500);
}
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
function switchTab(name) {
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.toggle('active', p.id === 'tab-' + name));
}

async function doPost(url, body=null) {
  try {
    const opts = { method: 'POST', headers: {} };
    if (body !== null) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    const r = await fetch(url, opts);
    const d = await r.json();
    if (!r.ok || d.error) {
      toast(d.error || 'Action failed', true);
    } else if (d.message) {
      toast(d.message);
    }
    await refreshStatus();
    return d;
  } catch (e) {
    toast('Request failed: ' + e, true);
  }
}

async function loadConfig() {
  const r = await fetch('/api/config');
  if (!r.ok) return;
  CONFIG = await r.json();

  const srcSel = document.getElementById('srcProvider');
  const dstSel = document.getElementById('dstProvider');
  const optsHtml = CONFIG.provider_catalog.map(p => `<option value="${esc(p.key)}">${esc(p.name)} (${esc(p.key)})</option>`).join('');
  srcSel.innerHTML = optsHtml;
  dstSel.innerHTML = optsHtml;
  srcSel.value = CONFIG.source.provider;
  dstSel.value = CONFIG.destination.provider;
  document.getElementById('srcPath').value = CONFIG.source.path || '';
  document.getElementById('dstPath').value = CONFIG.destination.path || '';

  document.getElementById('cfgChunkMb').value = CONFIG.chunk_size_mb;
  document.getElementById('cfgConcurrency').value = CONFIG.concurrency;
  document.getElementById('cfgBandwidth').value = CONFIG.max_bandwidth_mbps;
  document.getElementById('cfgDailyLimit').value = CONFIG.daily_upload_limit_gb;
  document.getElementById('cfgMaxRetries').value = CONFIG.max_retries;
  document.getElementById('cfgSkipPatterns').value = (CONFIG.skip_patterns || []).join('\\n');
  document.getElementById('cfgVerifyExisting').checked = !!CONFIG.verify_existing_on_dest;

  renderProviderCards();
}

const PROVIDER_HELP = {
  onedrive: `<details class="help-box"><summary>How to get a free OneDrive Client ID (2 min)</summary><ol>
    <li>Open <a href="https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade" target="_blank">Azure App Registrations</a> and click <strong>New registration</strong>.</li>
    <li>Choose <strong>Accounts in any organizational directory and personal Microsoft accounts</strong> (<code>common</code>), leave Redirect URI blank, click Register.</li>
    <li>Copy <strong>Application (client) ID</strong> below.</li>
    <li>In <strong>Authentication → Advanced settings</strong>, enable <strong>Allow public client flows = Yes</strong> and Save.</li>
  </ol></details>`,
  gdrive: `<details class="help-box"><summary>How to get Google Drive credentials.json (3 min)</summary><ol>
    <li>Open <a href="https://console.cloud.google.com/" target="_blank">Google Cloud Console</a>, create a project, and enable <strong>Google Drive API</strong>.</li>
    <li>In <strong>OAuth consent screen</strong> choose External (Testing mode) and add your Gmail under <strong>Test users</strong>.</li>
    <li>Create <strong>OAuth client ID → Desktop app</strong>, download the JSON, and upload it directly below.</li>
  </ol></details>`,
  dropbox: `<details class="help-box"><summary>How to get a Dropbox App Key (2 min)</summary><ol>
    <li>Open <a href="https://www.dropbox.com/developers/apps" target="_blank">Dropbox App Console</a> → Create app → Scoped access → Full Dropbox.</li>
    <li>Under <strong>Permissions</strong> enable <code>files.metadata.read/write</code>, <code>files.content.read/write</code>, <code>account_info.read</code>.</li>
    <li>Under <strong>Settings → Redirect URIs</strong> add <code>http://127.0.0.1:53682/callback</code> and copy your <strong>App key</strong> below.</li>
  </ol></details>`,
  protondrive: `<details class="help-box"><summary>How Proton Drive (E2EE) works in CloudBridge</summary><ol>
    <li>Enter your Proton email and password (plus current 6-digit 2FA TOTP code if 2FA is enabled on your Proton account).</li>
    <li>CloudBridge runs a local zero-disk encrypted bridge (powered by rclone's OpenPGP/SRP implementation) so files stay end-to-end encrypted without downloading your drive to disk.</li>
    <li>Note: If your Proton account uses a separate two-password mailbox password, fill in the optional Mailbox Password box.</li>
  </ol></details>`,
  jottacloud: `<details class="help-box"><summary>How to get a Jottacloud Personal Login Token (1 min)</summary><ol>
    <li>Log in at <a href="https://www.jottacloud.com/web/secure" target="_blank">jottacloud.com/web/secure</a> (Account → Security).</li>
    <li>Scroll to <strong>Personal Login Token</strong>, click <strong>Generate</strong>, and paste the token below.</li>
    <li>CloudBridge exchanges the one-time token for a persistent OAuth refresh token automatically on first connection.</li>
  </ol></details>`,
  pcloud: `<details class="help-box"><summary>How to connect pCloud (US or EU)</summary><ol>
    <li>Open <a href="https://docs.pcloud.com/my_apps/" target="_blank">pCloud Developer Console</a> → Create App.</li>
    <li>Add Redirect URI <code>http://127.0.0.1:53682/callback</code>, select your data region (US or EU), paste Client ID &amp; Secret, and click <strong>Connect pCloud</strong>.</li>
  </ol></details>`,
  mega: `<details class="help-box"><summary>How MEGA (E2EE) works in CloudBridge</summary><ol>
    <li>Enter your MEGA account email and password. (Note: MEGA accounts with 2FA enabled are not supported by the rclone MEGA backend.)</li>
  </ol></details>`,
  icloud: `<details class="help-box"><summary>How Apple iCloud Drive works in CloudBridge</summary><ol>
    <li>Enter your Apple ID and password. If 2FA is active, provide your iCloud trust token or run rclone's interactive setup once and select the remote under <code>rclone</code>.</li>
  </ol></details>`,
  rclone: `<details class="help-box"><summary>Connect ANY of 70+ Cloud Hosters via rclone</summary><ol>
    <li>Supports Koofr, Yandex Disk, Filen, Storj, Seafile, Azure Blob, Google Cloud Storage, Oracle Cloud, HiDrive, 1fichier, Zoho WorkDrive, FTP/SFTP, and more.</li>
    <li>Either enter an existing rclone <strong>Remote Name</strong> (auto-detected if installed) OR enter a <strong>Backend Type</strong> (e.g. <code>koofr</code>, <code>yandex</code>, <code>sftp</code>) + <code>key=value</code> options.</li>
  </ol></details>`,
  box: `<details class="help-box"><summary>How to get Box OAuth credentials (2 min)</summary><ol>
    <li>Open <a href="https://app.box.com/developers/console" target="_blank">Box Developer Console</a> → Create New App → Custom App → User Authentication (OAuth 2.0).</li>
    <li>Set Redirect URI to <code>http://127.0.0.1:53682/callback</code> and copy Client ID &amp; Client Secret below.</li>
  </ol></details>`,
  s3: `<details class="help-box"><summary>Endpoint examples (AWS S3, B2, R2, Wasabi, MinIO)</summary><ol>
    <li><strong>AWS S3</strong>: Leave Endpoint URL blank, set Region &amp; Bucket.</li>
    <li><strong>Backblaze B2</strong>: <code>https://s3.us-west-004.backblazeb2.com</code></li>
    <li><strong>Cloudflare R2</strong>: <code>https://&lt;account-id&gt;.r2.cloudflarestorage.com</code> (region: <code>auto</code>)</li>
  </ol></details>`,
  webdav: `<details class="help-box"><summary>WebDAV URL examples (Nextcloud, Koofr, Hetzner)</summary><ol>
    <li><strong>Nextcloud / ownCloud</strong>: <code>https://your-host/remote.php/dav/files/&lt;user&gt;</code> + App Password.</li>
    <li><strong>Koofr</strong>: <code>https://app.koofr.net/dav/Koofr</code> + App Password.</li>
    <li><strong>Hetzner Storage Box</strong>: <code>https://&lt;user&gt;.your-storagebox.de</code></li>
  </ol></details>`,
  local: `<details class="help-box"><summary>Local / USB / NAS path examples</summary><ol>
    <li>Local or external USB drive: <code>D:\\CloudBackup</code></li>
    <li>Mapped NAS / SMB share: <code>\\\\NAS\\Backups</code></li>
  </ol></details>`
};

function renderProviderCard(roleLabel, pkey) {
  const p = CONFIG.providers[pkey] || {};
  const meta = CONFIG.provider_catalog.find(x => x.key === pkey) || { name: pkey, auth_mode: 'none' };
  const connected = LAST_STATUS ? !!LAST_STATUS.auth_connected?.[pkey] : !!CONFIG.auth_connected?.[pkey];
  const isOauth = meta.auth_mode.startsWith('oauth');

  let fieldsHtml = '';
  if (pkey === 'onedrive') {
    fieldsHtml = `
      <label>Application (client) ID</label>
      <input type="text" data-prov="onedrive" data-field="client_id" value="${esc(p.client_id || '')}" placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx" />
      <label>Tenant</label>
      <input type="text" data-prov="onedrive" data-field="tenant" value="${esc(p.tenant || 'common')}" placeholder="common" />`;
  } else if (pkey === 'gdrive') {
    fieldsHtml = `
      <label>Upload Google OAuth credentials.json (easiest)</label>
      <div class="actions" style="margin-bottom:6px;">
        <input type="file" id="gdriveCredFile" accept=".json" onchange="uploadGoogleJson(this)" style="width:auto;" />
      </div>
      <label>Client ID</label>
      <input type="text" data-prov="gdrive" data-field="client_id" value="${esc(p.client_id || '')}" placeholder="...apps.googleusercontent.com" />
      <label>Client Secret ${p.has_client_secret ? '<span class="ok-text">(saved — leave blank to keep)</span>' : ''}</label>
      <input type="password" data-prov="gdrive" data-field="client_secret" value="" placeholder="${p.has_client_secret ? '•••••••• (saved)' : 'GOCSPX-...'}" />`;
  } else if (pkey === 'dropbox') {
    fieldsHtml = `
      <label>App Key</label>
      <input type="text" data-prov="dropbox" data-field="app_key" value="${esc(p.app_key || '')}" placeholder="Dropbox App key" />
      <label>App Secret (optional with PKCE) ${p.has_app_secret ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-prov="dropbox" data-field="app_secret" value="" placeholder="${p.has_app_secret ? '•••••••• (saved)' : 'Optional'}" />`;
  } else if (pkey === 'protondrive') {
    fieldsHtml = `
      <label>Proton Email / Username</label>
      <input type="text" data-prov="protondrive" data-field="username" value="${esc(p.username || '')}" placeholder="you@proton.me" />
      <label>Proton Password ${p.has_password ? '<span class="ok-text">(saved — leave blank to keep)</span>' : ''}</label>
      <input type="password" data-prov="protondrive" data-field="password" value="" placeholder="${p.has_password ? '•••••••• (saved)' : 'Account password'}" />
      <label>2FA TOTP Code (optional — 6-digit code if 2FA enabled)</label>
      <input type="text" data-prov="protondrive" data-field="otp_2fa" value="${esc(p.otp_2fa || '')}" placeholder="123456 (optional)" />
      <label>Mailbox Password (only for two-password Proton accounts) ${p.has_mailbox_password ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-prov="protondrive" data-field="mailbox_password" value="" placeholder="Optional" />`;
  } else if (pkey === 'jottacloud') {
    fieldsHtml = `
      <label>Personal Login Token (from jottacloud.com/web/secure) ${p.has_login_token ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-prov="jottacloud" data-field="login_token" value="" placeholder="${p.has_login_token ? '•••••••• (saved)' : 'Paste Personal Login Token'}" />
      <label>Device Name (optional — leave blank for default Jotta device)</label>
      <input type="text" data-prov="jottacloud" data-field="device" value="${esc(p.device || '')}" placeholder="Jotta (default)" />
      <label>Mountpoint (optional — e.g. Archive or Sync)</label>
      <input type="text" data-prov="jottacloud" data-field="mountpoint" value="${esc(p.mountpoint || '')}" placeholder="Archive (default)" />`;
  } else if (pkey === 'pcloud') {
    fieldsHtml = `
      <label>Data Center Region</label>
      <select data-prov="pcloud" data-field="region">
        <option value="us" ${(p.region || 'us') === 'us' ? 'selected' : ''}>United States (api.pcloud.com)</option>
        <option value="eu" ${(p.region || '') === 'eu' ? 'selected' : ''}>Europe (eapi.pcloud.com)</option>
      </select>
      <label>Client ID</label>
      <input type="text" data-prov="pcloud" data-field="client_id" value="${esc(p.client_id || '')}" />
      <label>Client Secret ${p.has_client_secret ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-prov="pcloud" data-field="client_secret" value="" placeholder="${p.has_client_secret ? '•••••••• (saved)' : ''}" />`;
  } else if (pkey === 'mega') {
    fieldsHtml = `
      <label>MEGA Email</label>
      <input type="text" data-prov="mega" data-field="username" value="${esc(p.username || '')}" placeholder="you@example.com" />
      <label>MEGA Password ${p.has_password ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-prov="mega" data-field="password" value="" placeholder="${p.has_password ? '•••••••• (saved)' : ''}" />`;
  } else if (pkey === 'icloud') {
    fieldsHtml = `
      <label>Apple ID</label>
      <input type="text" data-prov="icloud" data-field="apple_id" value="${esc(p.apple_id || '')}" placeholder="you@icloud.com" />
      <label>Password ${p.has_password ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-prov="icloud" data-field="password" value="" placeholder="${p.has_password ? '•••••••• (saved)' : ''}" />
      <label>Trust Token (optional) ${p.has_trust_token ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-prov="icloud" data-field="trust_token" value="" placeholder="Optional" />`;
  } else if (pkey === 'rclone') {
    const remotes = (LAST_STATUS?.rclone?.user_remotes || CONFIG?.rclone?.user_remotes || []);
    const remHint = remotes.length ? `Detected remotes: ${remotes.join(', ')}` : 'Leave blank to configure by Backend Type + Options below';
    fieldsHtml = `
      <label>Existing rclone Remote Name (optional)</label>
      <input type="text" data-prov="rclone" data-field="remote_name" value="${esc(p.remote_name || '')}" placeholder="e.g. my_koofr" />
      <div class="hint">${esc(remHint)}</div>
      <label>OR Backend Type (70+ supported: koofr, yandex, filen, storj, sftp, seafile...)</label>
      <input type="text" data-prov="rclone" data-field="backend_type" value="${esc(p.backend_type || '')}" placeholder="e.g. koofr" />
      <label>Backend Options (key=value, one per line)</label>
      <textarea data-prov="rclone" data-field="options" placeholder="user=alice@example.com&#10;password=your-app-password">${esc(p.options || '')}</textarea>`;
  } else if (pkey === 'box') {
    fieldsHtml = `
      <label>Client ID</label>
      <input type="text" data-prov="box" data-field="client_id" value="${esc(p.client_id || '')}" />
      <label>Client Secret ${p.has_client_secret ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-prov="box" data-field="client_secret" value="" placeholder="${p.has_client_secret ? '•••••••• (saved)' : ''}" />`;
  } else if (pkey === 's3') {
    fieldsHtml = `
      <label>Endpoint URL (blank for AWS S3)</label>
      <input type="text" data-prov="s3" data-field="endpoint_url" value="${esc(p.endpoint_url || '')}" placeholder="https://s3.us-west-004.backblazeb2.com" />
      <label>Bucket Name</label>
      <input type="text" data-prov="s3" data-field="bucket" value="${esc(p.bucket || '')}" />
      <label>Region</label>
      <input type="text" data-prov="s3" data-field="region" value="${esc(p.region || 'us-east-1')}" />
      <label>Access Key ID</label>
      <input type="text" data-prov="s3" data-field="access_key_id" value="${esc(p.access_key_id || '')}" />
      <label>Secret Access Key ${p.has_secret_access_key ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-prov="s3" data-field="secret_access_key" value="" placeholder="${p.has_secret_access_key ? '•••••••• (saved)' : ''}" />`;
  } else if (pkey === 'webdav') {
    fieldsHtml = `
      <label>WebDAV Base URL</label>
      <input type="text" data-prov="webdav" data-field="base_url" value="${esc(p.base_url || '')}" placeholder="https://cloud.example.com/remote.php/dav/files/alice" />
      <label>Username</label>
      <input type="text" data-prov="webdav" data-field="username" value="${esc(p.username || '')}" />
      <label>Password / App Password ${p.has_password ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-prov="webdav" data-field="password" value="" placeholder="${p.has_password ? '•••••••• (saved)' : ''}" />`;
  } else if (pkey === 'local') {
    fieldsHtml = `
      <label>Local Folder / External Drive / NAS Path</label>
      <input type="text" data-prov="local" data-field="base_path" value="${esc(p.base_path || '')}" placeholder="D:\\CloudBackup" />`;
  }

  let oauthHtml = '';
  if (isOauth) {
    oauthHtml = `
      <div style="margin-top:14px; padding-top:12px; border-top:1px solid var(--border);">
        <div class="row-between" style="margin-bottom:6px;">
          <strong>Account Sign-In</strong>
          <span class="badge ${connected ? 'ok' : 'warn'}" id="authBadge-${pkey}">${connected ? 'Connected' : 'Not Connected'}</span>
        </div>
        <div class="actions">
          <button class="primary sm" onclick="connectOAuth('${pkey}')">${connected ? 'Reconnect Account' : 'Connect ' + esc(meta.name)}</button>
          ${connected ? `<button class="danger sm" onclick="disconnectOAuth('${pkey}')">Disconnect</button>` : ''}
        </div>
        <div id="oauthBox-${pkey}"></div>
      </div>`;
  }

  let rcloneBanner = '';
  if (meta.uses_rclone) {
    const rc = LAST_STATUS?.rclone || CONFIG?.rclone || { installed: false };
    rcloneBanner = rc.installed
      ? `<div class="hint ok-text" style="margin-top:10px;">✓ Bridge engine ready (${esc(rc.version || 'rclone')})</div>`
      : `<div class="auth-box" style="margin-top:10px;">
           <div><strong>One-time Bridge Engine Required</strong></div>
           <div class="hint" style="margin-bottom:8px;">${esc(meta.name)} uses the open-source rclone E2EE/protocol engine to stream without disk buffering.</div>
           <button class="primary sm" onclick="installRclone(this)">Download &amp; Install Engine Automatically</button>
         </div>`;
  }

  return `<div class="card">
    <div class="row-between">
      <div><h3>${esc(roleLabel)}: ${esc(meta.name)}</h3><div class="hint">${esc(meta.description)}</div></div>
    </div>
    ${rcloneBanner}
    ${fieldsHtml}
    ${PROVIDER_HELP[pkey] || ''}
    ${oauthHtml}
  </div>`;
}

function renderProviderCards() {
  if (!CONFIG) return;
  const src = document.getElementById('srcProvider').value;
  const dst = document.getElementById('dstProvider').value;
  const box = document.getElementById('providerCards');
  if (src === dst) {
    box.innerHTML = renderProviderCard('Source & Destination', src);
  } else {
    box.innerHTML = renderProviderCard('2. Source Account', src) + renderProviderCard('3. Destination Account', dst);
  }
  updateOAuthBoxes();
}

function collectProviderInputs() {
  const providers = {};
  document.querySelectorAll('[data-prov][data-field]').forEach(el => {
    const p = el.dataset.prov, f = el.dataset.field;
    if (!providers[p]) providers[p] = {};
    providers[p][f] = el.value;
  });
  return providers;
}

async function saveSetup(silent=false) {
  const payload = {
    source: { provider: document.getElementById('srcProvider').value, path: document.getElementById('srcPath').value },
    destination: { provider: document.getElementById('dstProvider').value, path: document.getElementById('dstPath').value },
    providers: collectProviderInputs(),
  };
  const r = await fetch('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const d = await r.json();
  if (!r.ok || d.error) {
    toast(d.error || 'Failed to save configuration', true);
    return false;
  }
  CONFIG = d;
  if (!silent) toast('Configuration saved to config.yaml!');
  renderProviderCards();
  await refreshStatus();
  return true;
}

async function saveSettings() {
  const patterns = document.getElementById('cfgSkipPatterns').value.split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
  const payload = {
    chunk_size_mb: Number(document.getElementById('cfgChunkMb').value),
    concurrency: Number(document.getElementById('cfgConcurrency').value),
    max_bandwidth_mbps: Number(document.getElementById('cfgBandwidth').value),
    daily_upload_limit_gb: Number(document.getElementById('cfgDailyLimit').value),
    max_retries: Number(document.getElementById('cfgMaxRetries').value),
    verify_existing_on_dest: document.getElementById('cfgVerifyExisting').checked,
    skip_patterns: patterns,
  };
  const r = await fetch('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const d = await r.json();
  if (!r.ok || d.error) {
    toast(d.error || 'Failed to save settings', true);
  } else {
    CONFIG = d;
    toast('Performance settings saved!');
    await refreshStatus();
  }
}

async function uploadGoogleJson(inputEl) {
  const file = inputEl.files && inputEl.files[0];
  if (!file) return;
  const text = await file.text();
  const r = await fetch('/api/config/google-credentials', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ json_text: text }),
  });
  const d = await r.json();
  if (!r.ok || d.error) {
    toast(d.error || 'Invalid Google credentials.json', true);
  } else {
    CONFIG = d;
    toast('Google credentials.json imported! Now click Connect Google Drive.');
    renderProviderCards();
  }
}

async function connectOAuth(provider) {
  // Always save typed client_id / app_key first!
  const ok = await saveSetup(true);
  if (!ok) return;
  const r = await fetch('/api/auth/' + provider + '/start', { method: 'POST' });
  const d = await r.json();
  if (!r.ok || d.error) {
    toast(d.error || 'Could not start OAuth login', true);
    return;
  }
  if (d.auth_url) {
    window.open(d.auth_url, '_blank');
  }
  await refreshStatus();
}

async function disconnectOAuth(provider) {
  await doPost('/api/auth/' + provider + '/disconnect');
  await loadConfig();
}

async function testConnections() {
  const ok = await saveSetup(true);
  if (!ok) return;
  const box = document.getElementById('connCheckResult');
  box.innerHTML = '<span class="muted">Testing source &amp; destination connections...</span>';
  const r = await fetch('/api/check', { method: 'POST' });
  const d = await r.json();
  if (!r.ok || d.error) {
    box.innerHTML = `<span class="err-text">${esc(d.error || 'Check failed')}</span>`;
    return;
  }
  const fmtOne = (label, info) => info.ok
    ? `<div class="ok-text">✓ <strong>${label}</strong>: ${esc(info.provider)} (${esc(info.account)}) — Used: ${fmtBytes(info.used_bytes)}${info.total_bytes ? ' / ' + fmtBytes(info.total_bytes) : ''}</div>`
    : `<div class="err-text">✗ <strong>${label}</strong>: ${esc(info.provider)} — ${esc(info.error)}</div>`;
  box.innerHTML = fmtOne('Source', d.source) + fmtOne('Destination', d.destination);
}

async function svcAction(url) {
  const d = await doPost(url);
  if (d && d.message) toast(d.message);
}

async function installRclone(btn) {
  if (btn) { btn.disabled = true; btn.textContent = 'Downloading official rclone (~20 MB)...'; }
  try {
    const r = await fetch('/api/rclone/install', { method: 'POST' });
    const d = await r.json();
    if (!r.ok || d.error) {
      toast(d.error || 'Failed to install rclone engine', true);
      if (btn) { btn.disabled = false; btn.textContent = 'Retry Install Engine'; }
    } else {
      toast('Bridge engine installed: ' + (d.version || 'ready') + '!');
      await loadConfig();
      await refreshStatus();
    }
  } catch (e) {
    toast('Install failed: ' + e, true);
    if (btn) { btn.disabled = false; btn.textContent = 'Retry Install Engine'; }
  }
}

function updateOAuthBoxes() {
  if (!LAST_STATUS || !LAST_STATUS.auth_sessions) return;
  for (const [prov, sess] of Object.entries(LAST_STATUS.auth_sessions)) {
    const el = document.getElementById('oauthBox-' + prov);
    if (!el) continue;
    if (sess.status === 'awaiting_user' && sess.user_code) {
      el.innerHTML = `<div class="auth-box">
        <div><strong>Step 1:</strong> Open <a href="${esc(sess.verification_uri)}" target="_blank" style="color:#93c5fd;font-weight:600;">${esc(sess.verification_uri)}</a></div>
        <div style="margin-top:6px;"><strong>Step 2:</strong> Enter this code:</div>
        <div><span class="code-pill">${esc(sess.user_code)}</span>
        <button class="sm" onclick="navigator.clipboard?.writeText('${esc(sess.user_code)}'); toast('Code copied!')">Copy Code</button></div>
        <div class="hint">Waiting for you to finish signing in...</div>
      </div>`;
    } else if (sess.status === 'awaiting_user' && sess.auth_url) {
      el.innerHTML = `<div class="auth-box">
        <div>Browser sign-in started. If the tab didn't open, <a href="${esc(sess.auth_url)}" target="_blank" style="color:#93c5fd;font-weight:600;">click here to authorize ${esc(prov)}</a>.</div>
        <div class="hint">Waiting for authorization callback...</div>
      </div>`;
    } else if (sess.status === 'connected') {
      el.innerHTML = `<div class="hint ok-text" style="margin-top:8px;">✓ ${esc(sess.message || 'Connected!')}</div>`;
    } else if (sess.status === 'error') {
      el.innerHTML = `<div class="hint err-text" style="margin-top:8px;">✗ ${esc(sess.error || sess.message)}</div>`;
    }
  }
  if (LAST_STATUS.auth_connected) {
    for (const [prov, isConn] of Object.entries(LAST_STATUS.auth_connected)) {
      const b = document.getElementById('authBadge-' + prov);
      if (b) {
        b.textContent = isConn ? 'Connected' : 'Not Connected';
        b.className = 'badge ' + (isConn ? 'ok' : 'warn');
      }
    }
  }
}

async function refreshStatus() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();
    LAST_STATUS = d;
    const s = d.summary;

    document.getElementById('routeBadge').textContent = (s.source_provider || d.source) + ' → ' + (s.dest_provider || d.destination);
    const badge = document.getElementById('stateBadge');
    badge.textContent = s.engine_state;
    badge.className = 'badge ' + s.engine_state;
    document.getElementById('statusMsg').textContent = s.status_message || 'Ready';

    const busy = !!d.busy;
    const paused = !!d.paused;
    document.getElementById('scanBtn').disabled = busy;
    document.getElementById('startBtn').style.display = (!busy) ? 'inline-block' : 'none';
    document.getElementById('pauseBtn').style.display = (busy && !paused && d.mode === 'run') ? 'inline-block' : 'none';
    document.getElementById('resumeBtn').style.display = (busy && paused) ? 'inline-block' : 'none';
    document.getElementById('stopBtn').style.display = busy ? 'inline-block' : 'none';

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

    if (d.autostart) {
      const as = d.autostart;
      const sb = document.getElementById('svcBadge');
      sb.textContent = as.installed ? as.state : 'Not Installed';
      sb.className = 'badge ' + (as.installed ? 'ok' : 'warn');
      document.getElementById('svcMsg').textContent = as.message || '';
      document.getElementById('svcInstallBtn').disabled = !as.supported;
      document.getElementById('svcStartBtn').disabled = !as.installed;
      document.getElementById('svcStopBtn').disabled = !as.installed;
      document.getElementById('svcUninstallBtn').disabled = !as.installed;
    }

    updateOAuthBoxes();
  } catch (e) {
    document.getElementById('statusMsg').textContent = 'Reconnecting to local CloudBridge service...';
  }
}

loadConfig().then(refreshStatus);
setInterval(refreshStatus, 2000);
</script>
</body>
</html>
"""


def create_service_app(controller: ServiceController) -> Flask:
    """Create the full interactive Web Control Center Flask app backed by ServiceController."""
    app = Flask(__name__)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    @app.get("/")
    def index() -> Response:
        return Response(WEB_UI_HTML, mimetype="text/html")

    @app.get("/api/status")
    def api_status():
        return jsonify(controller.get_full_status())

    @app.get("/api/config")
    def api_get_config():
        return jsonify(controller.get_public_config())

    @app.post("/api/config")
    def api_set_config():
        try:
            payload = request.get_json(force=True, silent=False) or {}
            return jsonify(controller.update_config(payload))
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/config/google-credentials")
    def api_google_creds():
        try:
            payload = request.get_json(force=True, silent=False) or {}
            raw = str(payload.get("json_text", ""))
            return jsonify(controller.import_google_credentials_json(raw))
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/auth/<provider>/start")
    def api_auth_start(provider: str):
        try:
            return jsonify(controller.start_oauth(provider))
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.get("/api/auth/<provider>/status")
    def api_auth_status(provider: str):
        return jsonify(controller.get_auth_status(provider))

    @app.post("/api/auth/<provider>/disconnect")
    def api_auth_disconnect(provider: str):
        return jsonify(controller.disconnect_oauth(provider))

    @app.post("/api/check")
    def api_check():
        try:
            return jsonify(controller.check_connections())
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/scan")
    def api_scan():
        try:
            payload = request.get_json(silent=True) or {}
            res = controller.start_scan(full_rescan=bool(payload.get("full")))
            return jsonify({**res, "message": "Source scan started!"})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/start")
    def api_start():
        try:
            payload = request.get_json(silent=True) or {}
            res = controller.start_transfer(skip_scan=bool(payload.get("skip_scan")))
            return jsonify({**res, "message": "Migration started!"})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/pause")
    def api_pause():
        controller.pause_transfer()
        return jsonify({"ok": True, "paused": True, "message": "Transfer paused."})

    @app.post("/api/resume")
    def api_resume():
        controller.resume_transfer()
        return jsonify({"ok": True, "paused": False, "message": "Transfer resumed."})

    @app.post("/api/stop")
    def api_stop():
        controller.stop_transfer()
        return jsonify({"ok": True, "message": "Stopping cleanly after current chunk..."})

    @app.post("/api/rescan")
    def api_rescan():
        try:
            res = controller.request_rescan()
            return jsonify({**res, "message": "Rescan requested."})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/retry-failed")
    def api_retry_failed():
        count = controller.retry_failed()
        return jsonify({"ok": True, "requeued": count, "message": f"Re-queued {count} failed file(s)."})

    @app.get("/api/service/status")
    def api_service_status():
        return jsonify(controller.autostart.status())

    @app.get("/api/rclone/status")
    def api_rclone_status():
        return jsonify(controller.get_rclone_status(force_refresh=True))

    @app.post("/api/rclone/install")
    def api_rclone_install():
        try:
            return jsonify(controller.install_rclone_engine())
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/service/install")
    def api_service_install():
        try:
            st = controller.autostart.install(auto_start_transfer=True)
            controller.state.add_event("INFO", "Installed Windows auto-start background service.")
            return jsonify(st)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/service/start")
    def api_service_start():
        try:
            return jsonify(controller.autostart.start())
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/service/stop")
    def api_service_stop():
        try:
            return jsonify(controller.autostart.stop())
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/service/uninstall")
    def api_service_uninstall():
        try:
            st = controller.autostart.uninstall()
            controller.state.add_event("INFO", "Uninstalled Windows auto-start background service.")
            return jsonify(st)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    return app


def create_dashboard_app(state: StateStore, config: Config, engine: Optional[TransferEngine] = None) -> Flask:
    """Lightweight monitoring-only Flask app (used by headless CLI `run` mode)."""
    app = Flask(__name__)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    @app.get("/")
    def index() -> Response:
        return Response(WEB_UI_HTML, mimetype="text/html")

    @app.get("/api/status")
    def api_status():
        return jsonify(
            {
                "source": config.source.provider,
                "destination": config.destination.provider,
                "busy": True,
                "mode": "run",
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

    def __init__(
        self,
        state: Optional[StateStore] = None,
        config: Optional[Config] = None,
        engine: Optional[TransferEngine] = None,
        *,
        controller: Optional[ServiceController] = None,
    ) -> None:
        if controller is not None:
            self.config = controller.config
            self.app = create_service_app(controller)
        else:
            assert state is not None and config is not None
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

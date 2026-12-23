"""Built-in Web Control Center for CloudBridge — sleek UI, guided onboarding, OAuth, settings & live monitoring."""

from __future__ import annotations

import logging
import threading
from typing import Optional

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
    --bg: #070b14;
    --card: rgba(16, 24, 42, 0.82);
    --card-solid: #10182a;
    --card2: rgba(26, 37, 63, 0.72);
    --border: rgba(148, 163, 184, 0.16);
    --border-strong: rgba(148, 163, 184, 0.28);
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #3b82f6;
    --accent-bright: #60a5fa;
    --accent-glow: rgba(59, 130, 246, 0.22);
    --ok: #22c55e;
    --ok-soft: rgba(34, 197, 94, 0.14);
    --warn: #f59e0b;
    --warn-soft: rgba(245, 158, 11, 0.14);
    --err: #ef4444;
    --err-soft: rgba(239, 68, 68, 0.14);
    --radius: 14px;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
    background:
      radial-gradient(900px 460px at 8% -10%, rgba(59, 130, 246, 0.16), transparent 60%),
      radial-gradient(760px 420px at 94% -8%, rgba(16, 185, 129, 0.11), transparent 60%),
      var(--bg);
    background-attachment: fixed;
    color: var(--text);
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }

  .wrap { max-width: 1180px; margin: 0 auto; padding: 24px 22px 80px; }

  /* Top Header */
  header {
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap;
    gap: 16px; margin-bottom: 22px;
    padding: 16px 20px;
    background: var(--card);
    backdrop-filter: blur(14px);
    border: 1px solid var(--border);
    border-radius: 16px;
    box-shadow: 0 12px 36px rgba(0, 0, 0, 0.28);
  }
  .brand-row { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
  .logo {
    width: 40px; height: 40px; border-radius: 11px; flex-shrink: 0;
    background: linear-gradient(135deg, #172554, #1e3a8a);
    border: 1px solid rgba(96, 165, 250, 0.45);
    display: grid; place-items: center;
    box-shadow: 0 6px 18px rgba(59, 130, 246, 0.25);
  }
  h1 { margin: 0; font-size: 1.28rem; font-weight: 700; letter-spacing: -0.02em; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .subtitle { color: var(--muted); font-size: 0.85rem; margin-top: 2px; }

  .route-pill {
    display: inline-flex; align-items: center; gap: 7px;
    font-size: 0.82rem; font-weight: 600; color: #bfdbfe;
    background: rgba(59, 130, 246, 0.12);
    border: 1px solid rgba(96, 165, 250, 0.3);
    padding: 4px 12px; border-radius: 999px; cursor: pointer; transition: .15s;
  }
  .route-pill:hover { background: rgba(59, 130, 246, 0.22); border-color: rgba(96, 165, 250, 0.55); }

  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px; font-size: 0.72rem;
    font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em;
    background: var(--card2); border: 1px solid var(--border); color: var(--muted);
  }
  .badge .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; }
  .badge.ok, .badge.running, .badge.completed { color: #4ade80; background: var(--ok-soft); border-color: rgba(34, 197, 94, 0.35); }
  .badge.warn, .badge.paused, .badge.waiting_quota, .badge.scanning, .badge.initializing {
    color: #fbbf24; background: var(--warn-soft); border-color: rgba(245, 158, 11, 0.35);
  }
  .badge.err, .badge.failed, .badge.completed_with_errors { color: #f87171; background: var(--err-soft); border-color: rgba(239, 68, 68, 0.35); }
  .badge.running .dot, .badge.scanning .dot { animation: pulse 1.4s infinite ease-in-out; }
  @keyframes pulse { 0%, 100% { opacity: 1; transform: scale(1); } 50% { opacity: .4; transform: scale(0.75); } }

  /* Tabs */
  .nav-bar { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 18px; }
  .tabs {
    display: inline-flex; gap: 4px; padding: 4px;
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
  }
  .tab {
    background: transparent; border: none; color: var(--muted);
    padding: 8px 16px; font-size: 0.88rem; font-weight: 600; cursor: pointer;
    border-radius: 9px; transition: .18s; display: inline-flex; align-items: center; gap: 7px;
  }
  .tab:hover { color: var(--text); }
  .tab.active {
    color: #fff; background: linear-gradient(135deg, rgba(59,130,246,0.9), rgba(37,99,235,0.9));
    box-shadow: 0 4px 14px rgba(59, 130, 246, 0.32);
  }
  .tab-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--warn); display: none; }
  .tab-dot.show { display: inline-block; }
  .tab-panel { display: none; animation: fadeIn .2s ease; }
  .tab-panel.active { display: block; }
  @keyframes fadeIn { from { opacity: 0; transform: translateY(3px); } to { opacity: 1; transform: translateY(0); } }

  /* Buttons */
  .actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  button {
    background: var(--card2); color: var(--text); border: 1px solid var(--border-strong);
    padding: 8px 14px; border-radius: 9px; font-size: 0.85rem; cursor: pointer; font-weight: 600;
    transition: .15s; display: inline-flex; align-items: center; gap: 6px;
  }
  button:hover:not(:disabled) { border-color: var(--accent-bright); background: rgba(59, 130, 246, 0.14); }
  button:disabled { opacity: .42; cursor: not-allowed; }
  button.primary {
    background: linear-gradient(135deg, #3b82f6, #2563eb); border-color: rgba(96, 165, 250, 0.5); color: #fff;
    box-shadow: 0 4px 14px rgba(59, 130, 246, 0.28);
  }
  button.primary:hover:not(:disabled) { filter: brightness(1.08); }
  button.success {
    background: linear-gradient(135deg, #22c55e, #16a34a); border-color: rgba(74, 222, 128, 0.45); color: #fff;
    box-shadow: 0 4px 14px rgba(34, 197, 94, 0.26);
  }
  button.success:hover:not(:disabled) { filter: brightness(1.07); }
  button.danger { background: rgba(239, 68, 68, 0.14); border-color: rgba(239, 68, 68, 0.42); color: #fca5a5; }
  button.danger:hover:not(:disabled) { background: rgba(239, 68, 68, 0.25); }
  button.ghost { background: transparent; border-color: transparent; color: var(--muted); }
  button.ghost:hover:not(:disabled) { color: var(--text); background: var(--card2); border-color: var(--border); }
  button.sm { padding: 6px 11px; font-size: 0.8rem; border-radius: 8px; }

  /* Cards & Grids */
  .card {
    background: var(--card); backdrop-filter: blur(12px);
    border: 1px solid var(--border); border-radius: var(--radius);
    padding: 20px; margin-bottom: 16px;
    box-shadow: 0 8px 28px rgba(0, 0, 0, 0.22);
  }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; margin-bottom: 16px; }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; }

  /* Guided Onboarding Hero */
  .guide-card {
    background: linear-gradient(145deg, rgba(23, 37, 84, 0.58), rgba(16, 24, 42, 0.88));
    border: 1px solid rgba(96, 165, 250, 0.34);
    border-radius: 16px; padding: 22px; margin-bottom: 18px;
    box-shadow: 0 14px 40px rgba(30, 58, 138, 0.22);
  }
  .guide-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; margin-bottom: 14px; }
  .guide-title { margin: 0; font-size: 1.12rem; font-weight: 700; color: #fff; }
  .guide-pills { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
  .micro-pill {
    font-size: 0.76rem; color: #cbd5e1; background: rgba(15, 23, 42, 0.65);
    border: 1px solid var(--border); padding: 3px 10px; border-radius: 999px;
  }
  .steps-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(225px, 1fr)); gap: 12px; margin-top: 14px; }
  .step-box {
    background: rgba(10, 16, 30, 0.66); border: 1px solid var(--border);
    border-radius: 12px; padding: 14px; display: flex; flex-direction: column; justify-content: space-between; gap: 10px;
    transition: .18s;
  }
  .step-box.active-step {
    border-color: rgba(96, 165, 250, 0.75);
    box-shadow: 0 0 0 1px rgba(59, 130, 246, 0.25), 0 8px 24px rgba(59, 130, 246, 0.16);
    background: rgba(23, 37, 84, 0.42);
  }
  .step-box.done-step { border-color: rgba(34, 197, 94, 0.35); background: rgba(20, 83, 45, 0.16); }
  .step-top { display: flex; align-items: center; gap: 9px; }
  .step-num {
    width: 24px; height: 24px; border-radius: 50%; flex-shrink: 0;
    display: grid; place-items: center; font-size: 0.78rem; font-weight: 700;
    background: var(--card2); border: 1px solid var(--border-strong); color: var(--muted);
  }
  .step-box.active-step .step-num { background: var(--accent); border-color: var(--accent-bright); color: #fff; }
  .step-box.done-step .step-num { background: var(--ok); border-color: #4ade80; color: #052e16; }
  .step-title { font-size: 0.9rem; font-weight: 700; color: #f8fafc; }
  .step-desc { font-size: 0.8rem; color: var(--muted); line-height: 1.4; }

  /* KPI Stat Cards */
  .stat {
    background: var(--card); backdrop-filter: blur(12px);
    border: 1px solid var(--border); border-radius: var(--radius);
    padding: 16px 18px; display: flex; flex-direction: column; gap: 4px;
  }
  .stat-head { display: flex; justify-content: space-between; align-items: center; }
  .stat .label { color: var(--muted); font-size: 0.74rem; text-transform: uppercase; letter-spacing: 0.06em; font-weight: 600; }
  .stat .icon { width: 30px; height: 30px; border-radius: 8px; background: var(--card2); display: grid; place-items: center; color: var(--accent-bright); }
  .stat .val { font-size: 1.45rem; font-weight: 750; letter-spacing: -0.02em; margin-top: 2px; }
  .stat .sub { color: var(--muted); font-size: 0.79rem; }

  /* Progress Bars */
  .progress-hero-pct { font-size: 1.65rem; font-weight: 800; letter-spacing: -0.03em; background: linear-gradient(90deg, #93c5fd, #4ade80); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
  .bar-bg { background: rgba(15, 23, 42, 0.9); height: 14px; border-radius: 999px; overflow: hidden; border: 1px solid var(--border); }
  .bar-fill {
    background: linear-gradient(90deg, #3b82f6, #06b6d4, #22c55e);
    background-size: 200% 100%;
    height: 100%; width: 0%; border-radius: 999px; transition: width .45s ease;
  }
  .bar-fill.active-shimmer { animation: shimmer 2.4s linear infinite; }
  @keyframes shimmer { 0% { background-position: 0% 50%; } 100% { background-position: 200% 50%; } }
  .bar-sm { height: 7px; margin-top: 6px; }

  .row-between { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
  h2 { margin: 0 0 12px; font-size: 1.02rem; font-weight: 700; display: flex; align-items: center; gap: 8px; }
  h3 { margin: 0 0 4px; font-size: 0.96rem; font-weight: 700; }

  /* Preset Chips */
  .presets { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; }
  .preset-chip {
    background: rgba(15, 23, 42, 0.7); border: 1px solid var(--border); color: #cbd5e1;
    padding: 6px 12px; border-radius: 999px; font-size: 0.8rem; font-weight: 600; cursor: pointer; transition: .15s;
  }
  .preset-chip:hover { border-color: var(--accent-bright); color: #fff; background: rgba(59, 130, 246, 0.16); }

  /* Forms */
  label { display: block; font-size: 0.81rem; color: var(--muted); margin: 11px 0 5px; font-weight: 600; }
  input[type=text], input[type=password], input[type=number], select, textarea {
    width: 100%; padding: 10px 12px; border-radius: 9px; border: 1px solid var(--border-strong);
    background: rgba(7, 11, 20, 0.8); color: var(--text); font-size: 0.88rem; font-family: inherit; transition: .15s;
  }
  input:focus, select:focus, textarea:focus { outline: none; border-color: var(--accent-bright); box-shadow: 0 0 0 3px var(--accent-glow); }
  textarea { min-height: 82px; font-family: ui-monospace, Consolas, monospace; font-size: 0.82rem; }
  .checkbox-row { display: flex; align-items: center; gap: 9px; margin-top: 14px; }
  .checkbox-row input { width: auto; accent-color: var(--accent); transform: scale(1.1); }

  .upload-drop {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    border: 1px dashed rgba(96, 165, 250, 0.45); background: rgba(59, 130, 246, 0.06);
    border-radius: 10px; padding: 10px 12px; margin-bottom: 6px;
  }
  .upload-drop input[type=file] { font-size: 0.8rem; color: var(--muted); max-width: 240px; }

  .auth-box {
    background: rgba(59, 130, 246, 0.09); border: 1px solid rgba(96, 165, 250, 0.36);
    border-radius: 11px; padding: 13px 15px; margin-top: 12px;
  }
  .code-pill {
    display: inline-block; font-family: ui-monospace, Consolas, monospace; font-size: 1.28rem; font-weight: 800;
    letter-spacing: 0.14em; background: var(--bg); border: 1px solid var(--accent-bright);
    padding: 6px 14px; border-radius: 9px; color: #fff; margin: 6px 8px 6px 0;
  }
  .help-box {
    margin-top: 12px; background: rgba(15, 23, 42, 0.65); border: 1px solid var(--border);
    border-radius: 10px; padding: 10px 13px; font-size: 0.82rem; color: var(--muted);
  }
  .help-box summary { cursor: pointer; color: #93c5fd; font-weight: 600; }
  .help-box ol { margin: 8px 0 2px; padding-left: 18px; }
  .help-box li { margin-bottom: 4px; }
  .help-box a { color: #93c5fd; }
  .hint { font-size: 0.78rem; color: var(--muted); margin-top: 4px; }

  .readiness-bar {
    display: flex; align-items: center; gap: 8px; font-size: 0.8rem; font-weight: 600;
    padding: 8px 11px; border-radius: 9px; margin: 10px 0 4px;
  }
  .readiness-bar.ready { background: var(--ok-soft); color: #86efac; border: 1px solid rgba(34, 197, 94, 0.3); }
  .readiness-bar.pending { background: var(--warn-soft); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.3); }

  .empty-state {
    text-align: center; padding: 26px 16px; color: var(--muted);
    background: rgba(7, 11, 20, 0.45); border: 1px dashed var(--border); border-radius: 11px;
  }
  .empty-state strong { color: var(--text); }

  .toast {
    position: fixed; bottom: 22px; right: 22px; background: #172554; border: 1px solid var(--accent-bright);
    color: #fff; padding: 12px 18px; border-radius: 11px; font-size: 0.87rem; font-weight: 500;
    display: none; z-index: 99; max-width: 440px; box-shadow: 0 14px 36px rgba(0, 0, 0, 0.5);
  }
  .toast.err { border-color: var(--err); background: #450a0a; }

  table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
  th, td { text-align: left; padding: 9px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; font-size: 0.74rem; text-transform: uppercase; letter-spacing: 0.04em; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.81rem; }
  .muted { color: var(--muted); }
  .err-text { color: #fca5a5; word-break: break-word; }
  .ok-text { color: #86efac; }
  .log-box { max-height: 240px; overflow-y: auto; font-family: ui-monospace, Consolas, monospace; font-size: 0.79rem; }
  .log-line { padding: 4px 0; border-bottom: 1px solid rgba(255, 255, 255, 0.04); }
  .lvl-INFO { color: #93c5fd; } .lvl-WARN { color: #fcd34d; } .lvl-ERROR { color: #fca5a5; }

  /* Guided Connection Setup Wizard Modal */
  .wiz-backdrop {
    position: fixed; inset: 0; z-index: 80; display: none; align-items: center; justify-content: center;
    background: rgba(3, 7, 18, 0.78); backdrop-filter: blur(8px); padding: 18px;
  }
  .wiz-backdrop.open { display: flex; animation: fadeIn .18s ease; }
  .wiz-modal {
    width: 100%; max-width: 820px; max-height: 92vh; overflow-y: auto;
    background: linear-gradient(160deg, #111b33, #0b1224);
    border: 1px solid rgba(96, 165, 250, 0.35); border-radius: 18px;
    box-shadow: 0 24px 70px rgba(0, 0, 0, 0.65); padding: 24px 26px;
  }
  .wiz-stepper { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin: 14px 0 20px; }
  .wiz-step-pill {
    display: flex; align-items: center; gap: 8px; padding: 8px 10px; border-radius: 10px;
    background: rgba(15, 23, 42, 0.7); border: 1px solid var(--border); font-size: 0.8rem;
    font-weight: 600; color: var(--muted); cursor: pointer; transition: .15s;
  }
  .wiz-step-pill.active { border-color: var(--accent-bright); color: #fff; background: rgba(59, 130, 246, 0.18); }
  .wiz-step-pill.done { border-color: rgba(34, 197, 94, 0.45); color: #86efac; background: rgba(20, 83, 45, 0.2); }
  .wiz-num {
    width: 22px; height: 22px; border-radius: 50%; flex-shrink: 0; display: grid; place-items: center;
    font-size: 0.74rem; background: var(--card2); border: 1px solid var(--border-strong);
  }
  .wiz-step-pill.active .wiz-num { background: var(--accent); border-color: var(--accent-bright); color: #fff; }
  .wiz-step-pill.done .wiz-num { background: var(--ok); border-color: #4ade80; color: #052e16; }

  .wiz-guide-list { display: flex; flex-direction: column; gap: 10px; margin: 12px 0 16px; }
  .wiz-instruction {
    display: flex; gap: 12px; align-items: flex-start;
    background: rgba(15, 23, 42, 0.68); border: 1px solid var(--border);
    border-radius: 11px; padding: 11px 14px; font-size: 0.85rem; color: #cbd5e1;
  }
  .wiz-instruction .inum {
    width: 24px; height: 24px; border-radius: 8px; flex-shrink: 0; display: grid; place-items: center;
    background: rgba(59, 130, 246, 0.18); color: #93c5fd; font-weight: 700; font-size: 0.78rem; margin-top: 1px;
  }
  .wiz-instruction a.deep-link {
    display: inline-flex; align-items: center; gap: 5px; margin-top: 6px;
    padding: 5px 11px; border-radius: 8px; font-size: 0.8rem; font-weight: 600; text-decoration: none;
    background: rgba(59, 130, 246, 0.16); border: 1px solid rgba(96, 165, 250, 0.45); color: #93c5fd;
  }
  .wiz-instruction a.deep-link:hover { background: rgba(59, 130, 246, 0.28); color: #fff; }
  .copy-chip {
    display: inline-flex; align-items: center; gap: 5px; cursor: pointer;
    font-family: ui-monospace, Consolas, monospace; font-size: 0.78rem;
    padding: 2px 8px; border-radius: 6px; margin: 0 2px;
    background: rgba(7, 11, 20, 0.9); border: 1px solid rgba(96, 165, 250, 0.45); color: #e2e8f0;
  }
  .copy-chip:hover { border-color: #93c5fd; color: #fff; }
  .wiz-form-box {
    background: rgba(7, 11, 20, 0.55); border: 1px solid var(--border-strong);
    border-radius: 12px; padding: 15px 16px; margin-top: 12px;
  }
  .wiz-footer {
    display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap;
    margin-top: 20px; padding-top: 14px; border-top: 1px solid var(--border);
  }
  .wiz-verify-box { margin-top: 12px; font-size: 0.84rem; }
  @media (max-width: 680px) { .wiz-stepper { grid-template-columns: repeat(2, 1fr); } }
</style>
</head>
<body>
<div class="wrap">
  <!-- ==================== HEADER ==================== -->
  <header>
    <div class="brand-row">
      <div class="logo" aria-hidden="true">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none">
          <path d="M6.5 15.5H17.5C19.43 15.5 21 13.93 21 12C21 10.22 19.67 8.75 17.95 8.53C17.34 5.93 15.01 4 12.22 4C9.12 4 6.57 6.38 6.32 9.42C4.43 9.75 3 11.4 3 13.38C3 14.55 3.95 15.5 5.12 15.5H6.5Z" fill="#60A5FA"/>
          <path d="M6 19H16.5M16.5 19L14 16.8M16.5 19L14 21.2" stroke="#4ADE80" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/>
        </svg>
      </div>
      <div>
        <h1>
          CloudBridge <span id="verTag" class="muted" style="font-size:0.75rem; font-weight:600;"></span>
          <span id="routeBadge" class="route-pill" onclick="switchTab('setup')" title="Click to change Source or Destination">...</span>
          <span id="stateBadge" class="badge"><span class="dot"></span><span id="stateText">idle</span></span>
        </h1>
        <div class="subtitle" id="statusMsg">Zero-disk streaming cloud drive migration</div>
      </div>
    </div>

    <div class="actions">
      <button class="primary sm" id="openWizardHeaderBtn" onclick="openWizard()" title="Step-by-step walkthrough to connect your cloud drives">✦ Setup Wizard</button>
      <button class="ghost sm" id="guideToggleBtn" onclick="toggleGuide()" title="Show or hide the first-time setup checklist">? Guide</button>
      <button id="scanBtn" onclick="doPost('/api/scan')">Scan Source</button>
      <button id="startBtn" class="success" onclick="doPost('/api/start')">Start Migration</button>
      <button id="pauseBtn" onclick="doPost('/api/pause')" style="display:none">Pause</button>
      <button id="resumeBtn" class="primary" onclick="doPost('/api/resume')" style="display:none">Resume</button>
      <button id="stopBtn" class="danger" onclick="doPost('/api/stop')" style="display:none">Stop</button>
    </div>
  </header>

  <!-- ==================== NAVIGATION TABS ==================== -->
  <div class="nav-bar">
    <nav class="tabs">
      <button class="tab active" data-tab="dashboard" onclick="switchTab('dashboard')">Migration Dashboard</button>
      <button class="tab" data-tab="setup" onclick="switchTab('setup')">Setup &amp; Accounts <span id="setupDot" class="tab-dot"></span></button>
      <button class="tab" data-tab="settings" onclick="switchTab('settings')">Settings &amp; Background Service</button>
    </nav>
    <div id="headerReadiness" class="muted" style="font-size:0.82rem;"></div>
  </div>

  <!-- ==================== TAB 1: MIGRATION DASHBOARD ==================== -->
  <section id="tab-dashboard" class="tab-panel active">
    <!-- Smart First-Time Guided Onboarding -->
    <div id="guideCard" class="guide-card" style="display:none;">
      <div class="guide-header">
        <div>
          <h2 class="guide-title">Getting Started — Migrate Your Cloud Drive in 4 Safe Steps</h2>
          <div class="guide-pills">
            <span class="micro-pill">⚡ 0 bytes temp disk used (streams in RAM)</span>
            <span class="micro-pill">♻️ Mid-file resume after pauses &amp; reboots</span>
            <span class="micro-pill">🔒 Credentials stay 100% on your PC</span>
          </div>
        </div>
        <div class="actions">
          <button class="primary sm" onclick="openWizard()">✦ Guided Setup Wizard</button>
          <button class="ghost sm" onclick="dismissGuide()">Hide Guide</button>
        </div>
      </div>
      <div class="steps-grid" id="onboardingSteps"></div>
    </div>

    <!-- Overall Progress Hero -->
    <div class="card">
      <div class="row-between" style="margin-bottom:6px;">
        <div>
          <strong style="font-size:0.96rem;">Overall Migration Progress</strong>
          <div id="bytesLabel" class="muted" style="font-size:0.84rem; margin-top:2px;">0 B / 0 B transferred</div>
        </div>
        <div style="text-align:right;">
          <div id="pctLabel" class="progress-hero-pct">0.00%</div>
          <div id="etaLabel" class="muted" style="font-size:0.8rem;">ETA: --</div>
        </div>
      </div>
      <div class="bar-bg"><div id="overallBar" class="bar-fill"></div></div>
    </div>

    <!-- 4 KPI Cards -->
    <div class="grid">
      <div class="stat">
        <div class="stat-head"><span class="label">Live Speed (60s)</span><span class="icon">⚡</span></div>
        <div class="val" id="speedVal">0 B/s</div>
        <div class="sub">Direct RAM chunk stream</div>
      </div>
      <div class="stat">
        <div class="stat-head"><span class="label">Files Completed</span><span class="icon" style="color:#4ade80;">✓</span></div>
        <div class="val" id="completedVal">0</div>
        <div class="sub" id="pendingSub">0 pending</div>
      </div>
      <div class="stat">
        <div class="stat-head"><span class="label">24h Upload Volume</span><span class="icon" style="color:#38bdf8;">◔</span></div>
        <div class="val" id="quotaVal">0 B</div>
        <div class="sub" id="quotaSub">Safety cap</div>
      </div>
      <div class="stat">
        <div class="stat-head"><span class="label">Failed / Skipped</span><span class="icon" style="color:#fbbf24;">⚑</span></div>
        <div class="val" id="failedVal">0 / 0</div>
        <div class="sub" id="failedSub">Auto-retried on transient errors</div>
      </div>
    </div>

    <!-- Active Streams -->
    <div class="card">
      <div class="row-between">
        <h2 style="margin:0;">Active File Streams</h2>
        <button id="retryInlineBtn" class="sm" onclick="doPost('/api/retry-failed')" style="display:none;">Retry Failed Files</button>
      </div>
      <div id="activeList"></div>
    </div>

    <!-- Failed Files Table -->
    <div class="card" id="failedCard" style="display:none">
      <div class="row-between">
        <h2 style="margin:0;">Failed Files</h2>
        <button class="sm primary" onclick="doPost('/api/retry-failed')">Retry All Failed</button>
      </div>
      <table>
        <thead><tr><th>Path</th><th>Size</th><th>Retries</th><th>Error</th></tr></thead>
        <tbody id="failedBody"></tbody>
      </table>
    </div>

    <!-- Recent Activity -->
    <div class="card">
      <h2>Recent Activity</h2>
      <div id="eventsBox" class="log-box"><div class="muted">Activity events will appear here once you configure or start a scan.</div></div>
    </div>
  </section>

  <!-- ==================== TAB 2: SETUP & ACCOUNTS ==================== -->
  <section id="tab-setup" class="tab-panel">
    <div class="card">
      <div class="row-between">
        <div>
          <h2 style="margin:0;">Step 1 — Pick Your Source &amp; Destination</h2>
          <div class="hint">Choose a quick preset or mix any of the 13 built-in cloud providers (plus 70+ extended CloudBridge hosters).</div>
        </div>
        <div class="actions">
          <button class="primary" onclick="openWizard()">✦ Guided Connection Wizard</button>
          <button onclick="saveSetup()">Save Configuration</button>
          <button onclick="testConnections()">Test Both Connections</button>
          <button class="success" id="goDashBtn" onclick="switchTab('dashboard')" style="display:none;">Ready — Go to Dashboard →</button>
        </div>
      </div>

      <div class="presets">
        <button class="preset-chip" onclick="applyPreset('onedrive','gdrive',700)">OneDrive → Google Drive</button>
        <button class="preset-chip" onclick="applyPreset('onedrive','protondrive',0)">OneDrive → Proton Drive</button>
        <button class="preset-chip" onclick="applyPreset('gdrive','jottacloud',0)">Google Drive → Jottacloud</button>
        <button class="preset-chip" onclick="applyPreset('dropbox','gdrive',700)">Dropbox → Google Drive</button>
        <button class="preset-chip" onclick="applyPreset('onedrive','pcloud',0)">OneDrive → pCloud</button>
        <button class="preset-chip" onclick="applyPreset('onedrive','local',0)">OneDrive → Local / NAS</button>
        <button class="preset-chip" onclick="applyPreset('dropbox','s3',0)">Dropbox → S3 / B2 / R2</button>
      </div>

      <div class="grid-2">
        <div>
          <label>Source Provider (Transfer FROM)</label>
          <select id="srcProvider" onchange="renderProviderCards()"></select>
          <label>Source Subfolder (optional — leave blank for entire drive)</label>
          <input type="text" id="srcPath" placeholder="Leave empty for full drive, or e.g. Photos/2024" />
        </div>
        <div>
          <label>Destination Provider (Transfer TO)</label>
          <select id="dstProvider" onchange="renderProviderCards()"></select>
          <label>Destination Root Folder / Prefix (leave blank for drive root)</label>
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
        <input type="number" id="cfgChunkMb" min="1" max="128" oninput="updateRamEstimate()" />
        <label>Parallel File Streams</label>
        <input type="number" id="cfgConcurrency" min="1" max="16" oninput="updateRamEstimate()" />
        <div id="ramEstimate" class="hint ok-text"></div>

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
          <label for="cfgVerifyExisting" style="margin:0; color:var(--text);">Check destination for existing files (avoid duplicates on re-runs)</label>
        </div>
        <div class="actions" style="margin-top:16px;">
          <button class="primary" onclick="saveSettings()">Save Performance Settings</button>
        </div>
      </div>

      <div>
        <div class="card">
          <div class="row-between">
            <h2 style="margin:0;">Windows Background Auto-Start</h2>
            <span id="svcBadge" class="badge"><span class="dot"></span><span id="svcText">checking</span></span>
          </div>
          <p class="muted" id="svcMsg" style="margin-top:0; font-size:0.86rem;">Checking background service status...</p>
          <p class="hint">
            Installs a user-level Windows Scheduled Task (no admin rights needed) that starts CloudBridge quietly
            in your system tray whenever you sign in and resumes transfers automatically across reboots.
          </p>
          <div class="actions" style="margin-top:14px;">
            <button class="primary" id="svcInstallBtn" onclick="svcAction('/api/service/install')">Install &amp; Enable Auto-Start</button>
            <button id="svcStartBtn" onclick="svcAction('/api/service/start')">Start Now</button>
            <button id="svcStopBtn" onclick="svcAction('/api/service/stop')">Stop</button>
            <button class="danger" id="svcUninstallBtn" onclick="svcAction('/api/service/uninstall')">Uninstall</button>
          </div>
        </div>

        <div class="card">
          <div class="row-between">
            <h2 style="margin:0;">CloudBridge Sync Engine</h2>
            <span id="rcBadge" class="badge"><span class="dot"></span><span id="rcText">checking</span></span>
          </div>
          <p class="muted" id="rcMsg" style="margin-top:0; font-size:0.86rem;">Used for 1-Click Sign-In, Proton Drive, Jottacloud, MEGA, iCloud &amp; 70+ extended hosters.</p>
          <div class="actions" style="margin-top:12px;">
            <button class="primary sm" id="rcInstallBtn" onclick="installRclone(this)">Install CloudBridge Sync Engine</button>
          </div>
        </div>
      </div>
    </div>
  </section>
</div>

<div id="toast" class="toast"></div>

<!-- ==================== GUIDED CONNECTION SETUP WIZARD MODAL ==================== -->
<div id="wizBackdrop" class="wiz-backdrop" onclick="if(event.target===this) closeWizard()">
  <div class="wiz-modal" role="dialog" aria-modal="true" aria-labelledby="wizTitle">
    <div class="row-between" style="margin-bottom:4px;">
      <div>
        <h2 id="wizTitle" style="margin:0; font-size:1.18rem;">Cloud Connection Setup Wizard</h2>
        <div class="hint" id="wizSubtitle">Step-by-step walkthrough to connect your Source and Destination drives safely.</div>
      </div>
      <button class="ghost sm" onclick="closeWizard()">✕ Close</button>
    </div>

    <div class="wiz-stepper" id="wizStepper"></div>
    <div id="wizBody"></div>
    <div class="wiz-footer" id="wizFooter"></div>
  </div>
</div>

<script>
let CONFIG = null;
let LAST_STATUS = null;
let GUIDE_DISMISSED = false;
let GUIDE_FORCED = false;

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
function toggleGuide() {
  const card = document.getElementById('guideCard');
  const visible = card.style.display !== 'none';
  if (visible) { GUIDE_DISMISSED = true; GUIDE_FORCED = false; card.style.display = 'none'; }
  else { GUIDE_DISMISSED = false; GUIDE_FORCED = true; switchTab('dashboard'); card.style.display = 'block'; }
}
function dismissGuide() {
  GUIDE_DISMISSED = true;
  GUIDE_FORCED = false;
  document.getElementById('guideCard').style.display = 'none';
}
function updateRamEstimate() {
  const mb = Number(document.getElementById('cfgChunkMb').value) || 8;
  const cc = Number(document.getElementById('cfgConcurrency').value) || 3;
  document.getElementById('ramEstimate').textContent = `Estimated streaming memory: ~${mb * cc} MB RAM · 0 bytes temp disk`;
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

async function applyPreset(src, dst, dailyLimitGb) {
  document.getElementById('srcProvider').value = src;
  document.getElementById('dstProvider').value = dst;
  document.getElementById('cfgDailyLimit').value = dailyLimitGb;
  renderProviderCards();
  await saveSetup(true);
  await fetch('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ daily_upload_limit_gb: dailyLimitGb }),
  });
  toast(`Route set: ${src} → ${dst}. Fill in the two cards below!`);
  await loadConfig();
  await refreshStatus();
}

async function loadConfig() {
  const r = await fetch('/api/config');
  if (!r.ok) return;
  CONFIG = await r.json();

  const srcSel = document.getElementById('srcProvider');
  const dstSel = document.getElementById('dstProvider');
  const optsHtml = CONFIG.provider_catalog.map(p => `<option value="${esc(p.key)}">${esc(p.name)}</option>`).join('');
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
  updateRamEstimate();

  renderProviderCards();
}

const PROVIDER_HELP = {
  onedrive: `<details class="help-box"><summary>How to get a free OneDrive Client ID (2 min)</summary><ol>
    <li>Open <a href="https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade" target="_blank">Azure App Registrations</a> and click <strong>New registration</strong>.</li>
    <li>Choose <strong>Accounts in any organizational directory and personal Microsoft accounts</strong> (<code>common</code>), leave Redirect URI blank, click Register.</li>
    <li>Copy <strong>Application (client) ID</strong> above.</li>
    <li>In <strong>Authentication → Advanced settings</strong>, enable <strong>Allow public client flows = Yes</strong> and Save.</li>
  </ol></details>`,
  gdrive: `<details class="help-box"><summary>How to get Google Drive credentials.json (3 min)</summary><ol>
    <li>Open <a href="https://console.cloud.google.com/" target="_blank">Google Cloud Console</a>, create a project, and enable <strong>Google Drive API</strong>.</li>
    <li>In <strong>OAuth consent screen</strong> choose External (Testing mode) and add your Gmail under <strong>Test users</strong>.</li>
    <li>Create <strong>OAuth client ID → Desktop app</strong>, download the JSON, and drop it in the box above.</li>
  </ol></details>`,
  dropbox: `<details class="help-box"><summary>How to get a Dropbox App Key (2 min)</summary><ol>
    <li>Open <a href="https://www.dropbox.com/developers/apps" target="_blank">Dropbox App Console</a> → Create app → Scoped access → Full Dropbox.</li>
    <li>Under <strong>Permissions</strong> enable <code>files.metadata.read/write</code>, <code>files.content.read/write</code>, <code>account_info.read</code>.</li>
    <li>Under <strong>Settings → Redirect URIs</strong> add <code>http://127.0.0.1:53682/callback</code> and copy your <strong>App key</strong>.</li>
  </ol></details>`,
  protondrive: `<details class="help-box"><summary>How Proton Drive (E2EE) works in CloudBridge</summary><ol>
    <li>Enter your Proton email and password (plus current 6-digit 2FA TOTP code if 2FA is enabled).</li>
    <li>CloudBridge runs a local zero-disk encrypted bridge (OpenPGP/SRP) so files stay end-to-end encrypted without downloading your drive to disk.</li>
  </ol></details>`,
  jottacloud: `<details class="help-box"><summary>How to get a Jottacloud Personal Login Token (1 min)</summary><ol>
    <li>Log in at <a href="https://www.jottacloud.com/web/secure" target="_blank">jottacloud.com/web/secure</a> (Account → Security).</li>
    <li>Scroll to <strong>Personal Login Token</strong>, click <strong>Generate</strong>, and paste it above.</li>
    <li>CloudBridge exchanges the one-time token for a persistent OAuth refresh token automatically.</li>
  </ol></details>`,
  pcloud: `<details class="help-box"><summary>How to connect pCloud (US or EU)</summary><ol>
    <li>Open <a href="https://docs.pcloud.com/my_apps/" target="_blank">pCloud Developer Console</a> → Create App.</li>
    <li>Add Redirect URI <code>http://127.0.0.1:53682/callback</code>, select US or EU region, paste Client ID &amp; Secret, and click <strong>Connect pCloud</strong>.</li>
  </ol></details>`,
  mega: `<details class="help-box"><summary>How MEGA (E2EE) works in CloudBridge</summary><ol>
    <li>Enter your MEGA account email and password. (Note: MEGA 2FA accounts are currently not supported.)</li>
  </ol></details>`,
  icloud: `<details class="help-box"><summary>How Apple iCloud Drive works in CloudBridge</summary><ol>
    <li>Enter your Apple ID and password (and trust token if 2FA is enabled).</li>
  </ol></details>`,
  rclone: `<details class="help-box"><summary>Connect ANY of 70+ Cloud Hosters in CloudBridge</summary><ol>
    <li>Supports Koofr, Yandex Disk, Filen, Storj, Seafile, Azure Blob, GCS, Oracle Cloud, HiDrive, 1fichier, FTP/SFTP, and more.</li>
    <li>Enter a saved <strong>Remote Name</strong> OR a <strong>Backend Type</strong> (e.g. <code>koofr</code>, <code>yandex</code>) + <code>key=value</code> options.</li>
  </ol></details>`,
  box: `<details class="help-box"><summary>How to get Box OAuth credentials (2 min)</summary><ol>
    <li>Open <a href="https://app.box.com/developers/console" target="_blank">Box Developer Console</a> → Create New App → Custom App → User Authentication (OAuth 2.0).</li>
    <li>Set Redirect URI to <code>http://127.0.0.1:53682/callback</code> and copy Client ID &amp; Secret.</li>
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

function renderProviderCard(roleLabel, roleKey, pkey) {
  const p = CONFIG.providers[pkey] || {};
  const meta = CONFIG.provider_catalog.find(x => x.key === pkey) || { name: pkey, auth_mode: 'none' };
  const connected = LAST_STATUS ? !!LAST_STATUS.auth_connected?.[pkey] : !!CONFIG.auth_connected?.[pkey];
  const isOauth = meta.auth_mode.startsWith('oauth');
  const rd = LAST_STATUS?.readiness?.[roleKey];

  let readinessHtml = '';
  if (rd && (roleKey === 'source' ? CONFIG.source.provider === pkey : CONFIG.destination.provider === pkey)) {
    readinessHtml = `<div class="readiness-bar ${rd.ready ? 'ready' : 'pending'}">
      <span>${rd.ready ? '✓' : '→'}</span><span>${esc(rd.reason)}</span>
    </div>`;
  }

  let fieldsHtml = '';
  if (pkey === 'onedrive') {
    fieldsHtml = `
      <details class="help-box"><summary>Advanced (optional): Use your own Azure Client ID instead of 1-Click Personal Login</summary>
        <label>Application (client) ID</label>
        <input type="text" data-prov="onedrive" data-field="client_id" value="${esc(p.client_id || '')}" placeholder="Leave blank for 1-Click Personal OneDrive login" />
        <label>Tenant</label>
        <input type="text" data-prov="onedrive" data-field="tenant" value="${esc(p.tenant || 'common')}" placeholder="common" />
      </details>`;
  } else if (pkey === 'gdrive') {
    const mounts = LAST_STATUS?.gdrive_desktop_mounts || CONFIG?.gdrive_desktop_mounts || [];
    const activeMount = (p.desktop_mount_path || '').trim();
    const mountButtons = mounts.map(m =>
      `<button class="success sm" data-mount="${esc(m.path)}" onclick="useGDriveDesktop(this.dataset.mount)">Use ${esc(m.label)} (No API Keys!)</button>`
    ).join(' ');
    const desktopSection = activeMount
      ? `<div class="auth-box" style="border-color:rgba(34,197,94,0.45); background:rgba(34,197,94,0.10);">
           <div class="row-between" style="margin-bottom:4px;">
             <strong>✓ Google Drive for Desktop Active</strong>
             <span class="badge ok"><span class="dot"></span>0 API Keys</span>
           </div>
           <div class="hint" style="margin:0 0 8px;">Mounted folder: <span class="mono">${esc(activeMount)}</span> · Built-in CloudBridge SSD Cache Guard protects your local disk on 400 GB+ transfers.</div>
           <div class="actions">
             <button class="sm" onclick="testConnections()">Test Connection</button>
             <button class="danger sm" onclick="disconnectOAuth('gdrive')">Disconnect</button>
           </div>
         </div>`
      : (mounts.length
          ? `<div class="auth-box" style="border-color:rgba(34,197,94,0.45); background:rgba(34,197,94,0.08);">
               <div class="row-between" style="margin-bottom:6px;">
                 <strong>✓ Google Drive for Desktop Detected — 0 API Keys Needed!</strong>
                 <span class="badge ok"><span class="dot"></span>Recommended</span>
               </div>
               <div class="hint" style="margin:0 0 10px;">No Google Cloud project, no API keys, and no 403 rate limits. Includes CloudBridge SSD Cache Guard (pauses automatically if upload cache exceeds ${esc(p.desktop_max_cache_gb || 12)} GB or free disk drops below ${esc(p.desktop_min_free_gb || 15)} GB).</div>
               <div class="actions">
                 ${mountButtons}
                 <button class="sm ghost" onclick="rescanGDriveMounts()">Re-scan</button>
               </div>
             </div>`
          : `<div class="auth-box">
               <div class="row-between" style="margin-bottom:6px;">
                 <strong>Recommended: Google Drive for Desktop (0 API Keys)</strong>
                 <span class="badge warn"><span class="dot"></span>Not Detected</span>
               </div>
               <div class="hint" style="margin:0 0 10px;">Install &amp; sign in to the free official Google Drive for Desktop app, then click Re-scan — zero Google Cloud project or API keys required!</div>
               <div class="actions">
                 <a class="deep-link" style="margin-top:0;" href="https://www.google.com/drive/download/" target="_blank">Download Google Drive for Desktop ↗</a>
                 <button class="primary sm" onclick="rescanGDriveMounts()">Re-scan for Google Drive</button>
               </div>
             </div>`);
    fieldsHtml = `
      ${desktopSection}
      <details class="help-box"><summary>SSD Cache Guard &amp; Custom Google Drive Desktop Folder</summary>
        <label>Google Drive Desktop Mount Path (e.g. G:\\\\My Drive)</label>
        <input type="text" data-prov="gdrive" data-field="desktop_mount_path" value="${esc(p.desktop_mount_path || '')}" placeholder="e.g. G:\\\\My Drive" />
        <div class="grid-2">
          <div><label>Max Upload Cache Before Pausing (GB)</label><input type="number" data-prov="gdrive" data-field="desktop_max_cache_gb" min="2" max="200" step="1" value="${esc(p.desktop_max_cache_gb ?? 12)}" /></div>
          <div><label>Minimum Free Local Disk Space (GB)</label><input type="number" data-prov="gdrive" data-field="desktop_min_free_gb" min="5" max="200" step="1" value="${esc(p.desktop_min_free_gb ?? 15)}" /></div>
        </div>
      </details>
      <details class="help-box"><summary>Advanced (optional): Direct API via Google Cloud credentials.json (headless servers)</summary>
        <label>Google OAuth credentials.json</label>
        <div class="upload-drop">
          <span class="hint" style="margin:0;">Select downloaded <code>credentials.json</code></span>
          <input type="file" id="gdriveCredFile" accept=".json" onchange="uploadGoogleJson(this)" />
        </div>
        <label>Client ID</label>
        <input type="text" data-prov="gdrive" data-field="client_id" value="${esc(p.client_id || '')}" placeholder="Optional — only for direct API mode" />
        <label>Client Secret ${p.has_client_secret ? '<span class="ok-text">(saved — leave blank to keep)</span>' : ''}</label>
        <input type="password" data-prov="gdrive" data-field="client_secret" value="" placeholder="${p.has_client_secret ? '•••••••• (saved)' : 'Optional'}" />
        <div class="actions" style="margin-top:10px;">
          <button class="primary sm" onclick="connectOAuth('gdrive')">Connect Google Drive (API)</button>
        </div>
        <div id="oauthBox-gdrive"></div>
      </details>`;
  } else if (pkey === 'dropbox') {
    fieldsHtml = `
      <details class="help-box"><summary>Advanced (optional): Use your own Dropbox App Key instead of 1-Click Login</summary>
        <label>App Key</label>
        <input type="text" data-prov="dropbox" data-field="app_key" value="${esc(p.app_key || '')}" placeholder="Leave blank for 1-Click Personal Login" />
        <label>App Secret ${p.has_app_secret ? '<span class="ok-text">(saved)</span>' : ''}</label>
        <input type="password" data-prov="dropbox" data-field="app_secret" value="" placeholder="${p.has_app_secret ? '•••••••• (saved)' : 'Optional'}" />
      </details>`;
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
    const remHint = remotes.length ? `Detected saved remotes: ${remotes.join(', ')}` : 'Leave blank to configure by Backend Type + Options below';
    fieldsHtml = `
      <label>Saved Remote Name (optional)</label>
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

  let rcloneBanner = '';
  if (meta.uses_rclone) {
    const rc = LAST_STATUS?.rclone || CONFIG?.rclone || { installed: false };
    rcloneBanner = rc.installed
      ? `<div class="hint ok-text" style="margin-top:8px;">✓ CloudBridge Sync Engine ready</div>`
      : `<div class="auth-box" style="margin-top:10px;">
           <div><strong>One-Time CloudBridge Sync Engine Setup</strong></div>
           <div class="hint" style="margin-bottom:8px;">${esc(meta.name)} uses the CloudBridge Sync Engine for zero-disk encrypted streaming.</div>
           <button class="primary sm" onclick="installRclone(this)">Install CloudBridge Sync Engine</button>
         </div>`;
  }

  let oauthHtml = '';
  if (isOauth && pkey !== 'gdrive') {
    oauthHtml = `
      <div style="margin-top:12px; padding-top:12px; border-top:1px solid var(--border);">
        <div class="row-between" style="margin-bottom:6px;">
          <strong>1-Click Personal Account Sign-In</strong>
          <span class="badge ${connected ? 'ok' : 'warn'}" id="authBadge-${pkey}"><span class="dot"></span>${connected ? 'Connected' : 'Not Connected'}</span>
        </div>
        <div class="hint" style="margin:0 0 8px;">Works directly with personal accounts — no Azure, Business, or developer portal required.</div>
        <div class="actions">
          <button class="success sm" onclick="connectOAuth('${pkey}')">${connected ? 'Reconnect Account' : '1-Click Sign In to ' + esc(meta.name)}</button>
          ${connected ? `<button class="danger sm" onclick="disconnectOAuth('${pkey}')">Disconnect</button>` : ''}
        </div>
        <div id="oauthBox-${pkey}"></div>
      </div>`;
  }

  return `<div class="card">
    <div class="row-between" style="margin-bottom:4px;">
      <div><h3>${esc(roleLabel)}: ${esc(meta.name)}</h3><div class="hint">${esc(meta.description)}</div></div>
    </div>
    ${readinessHtml}
    ${rcloneBanner}
    ${oauthHtml}
    ${fieldsHtml}
    ${isOauth ? '' : (PROVIDER_HELP[pkey] || '')}
  </div>`;
}

function renderProviderCards() {
  if (!CONFIG) return;
  const src = document.getElementById('srcProvider').value;
  const dst = document.getElementById('dstProvider').value;
  const box = document.getElementById('providerCards');
  if (src === dst) {
    box.innerHTML = renderProviderCard('Step 2 — Source & Destination', 'source', src);
  } else {
    box.innerHTML =
      renderProviderCard('Step 2 — Source Drive', 'source', src) +
      renderProviderCard('Step 3 — Destination Drive', 'destination', dst);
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
  if (!silent) toast('Configuration saved!');
  await refreshStatus();
  renderProviderCards();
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
    await refreshStatus();
    renderProviderCards();
  }
}

async function useGDriveDesktop(mountPath) {
  const r = await fetch('/api/gdrive/use-desktop', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mount_path: mountPath || '' }),
  });
  const d = await r.json();
  if (!r.ok || d.error) {
    toast(d.error || 'Could not enable Google Drive for Desktop', true);
    return false;
  }
  CONFIG = d;
  toast('Google Drive Desktop connected — 0 API keys needed!');
  await refreshStatus();
  renderProviderCards();
  return true;
}

async function rescanGDriveMounts() {
  const r = await fetch('/api/gdrive/mounts');
  const d = await r.json();
  const count = (d.mounts || []).length;
  await loadConfig();
  await refreshStatus();
  if (WIZ_OPEN) renderWizard();
  toast(count ? `Detected ${count} Google Drive Desktop mount(s)!` : 'No Google Drive Desktop mount detected yet. Make sure Google Drive for Desktop is running.');
}

async function connectOAuth(provider) {
  const ok = await saveSetup(true);
  if (!ok) return;
  toast('Opening ' + provider + ' sign-in in your browser (installing sign-in engine on first run if needed)...');
  const r = await fetch('/api/auth/' + provider + '/start', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mode: 'auto' }),
  });
  const d = await r.json();
  if (!r.ok || d.error) {
    toast(d.error || 'Could not start OAuth login', true);
    return;
  }
  if (d.auth_url && d.mode !== 'easy') window.open(d.auth_url, '_blank');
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
  if (d.source.ok && d.destination.ok) {
    toast('Both drives connected! You are ready to scan & migrate.');
  }
}

async function svcAction(url) {
  const d = await doPost(url);
  if (d && d.message) toast(d.message);
}

async function installRclone(btn) {
  if (btn) { btn.disabled = true; btn.textContent = 'Installing CloudBridge Sync Engine (~20 MB)...'; }
  try {
    const r = await fetch('/api/rclone/install', { method: 'POST' });
    const d = await r.json();
    if (!r.ok || d.error) {
      toast(d.error || 'Failed to install CloudBridge Sync Engine', true);
      if (btn) { btn.disabled = false; btn.textContent = 'Retry Install Engine'; }
    } else {
      toast('CloudBridge Sync Engine installed and ready!');
      await loadConfig();
      await refreshStatus();
    }
  } catch (e) {
    toast('Install failed: ' + e, true);
    if (btn) { btn.disabled = false; btn.textContent = 'Retry Install Engine'; }
  }
}

function renderOnboarding(d) {
  const s = d.summary;
  const rdSrc = d.readiness?.source || { ready: false, reason: 'Configure source drive' };
  const rdDst = d.readiness?.destination || { ready: false, reason: 'Configure destination drive' };
  const bothReady = rdSrc.ready && rdDst.ready;
  const scanned = !!s.last_scan_completed_at || s.total_files > 0;
  const started = s.counts.completed > 0 || s.counts.in_progress > 0 || (d.busy && d.mode === 'run');

  const card = document.getElementById('guideCard');
  const shouldAutoShow = !started;
  if (GUIDE_FORCED || (shouldAutoShow && !GUIDE_DISMISSED)) {
    card.style.display = 'block';
  } else if (!GUIDE_FORCED) {
    card.style.display = 'none';
  }

  document.getElementById('setupDot').classList.toggle('show', !bothReady);
  document.getElementById('goDashBtn').style.display = bothReady ? 'inline-flex' : 'none';

  const hdrRd = document.getElementById('headerReadiness');
  if (bothReady) {
    hdrRd.innerHTML = '<span class="ok-text">✓ Source &amp; Destination ready</span>';
  } else {
    const missing = !rdSrc.ready ? `Source: ${rdSrc.reason}` : `Destination: ${rdDst.reason}`;
    hdrRd.innerHTML = `<span style="color:#fcd34d;">Next step → ${esc(missing)}</span>`;
  }

  const activeIdx = !bothReady ? 2 : (!scanned ? 3 : (!started ? 4 : 5));
  const stepClass = (n, done) => done ? 'step-box done-step' : (activeIdx === n ? 'step-box active-step' : 'step-box');

  const srcName = CONFIG?.provider_catalog?.find(x => x.key === d.source)?.name || d.source;
  const dstName = CONFIG?.provider_catalog?.find(x => x.key === d.destination)?.name || d.destination;

  document.getElementById('onboardingSteps').innerHTML = `
    <div class="${stepClass(1, true)}">
      <div>
        <div class="step-top"><span class="step-num">✓</span><span class="step-title">Choose Your Route</span></div>
        <div class="step-desc" style="margin-top:6px;"><strong>${esc(srcName)}</strong> → <strong>${esc(dstName)}</strong></div>
      </div>
      <button class="sm" onclick="openWizard(1)">Change Drives</button>
    </div>

    <div class="${stepClass(2, bothReady)}">
      <div>
        <div class="step-top"><span class="step-num">${bothReady ? '✓' : '2'}</span><span class="step-title">Connect Accounts</span></div>
        <div class="step-desc" style="margin-top:6px;">
          ${bothReady
            ? 'Both source &amp; destination credentials are configured.'
            : `<div><strong>From:</strong> ${esc(rdSrc.reason)}</div><div><strong>To:</strong> ${esc(rdDst.reason)}</div>`}
        </div>
      </div>
      <button class="sm ${activeIdx === 2 ? 'primary' : ''}" onclick="openWizard(${!rdSrc.ready ? 2 : 3})">${bothReady ? 'Review Connections' : 'Guided Connection Setup →'}</button>
    </div>

    <div class="${stepClass(3, scanned)}">
      <div>
        <div class="step-top"><span class="step-num">${scanned ? '✓' : '3'}</span><span class="step-title">Dry-Run Scan</span></div>
        <div class="step-desc" style="margin-top:6px;">
          ${scanned
            ? `Indexed <strong>${s.total_files.toLocaleString()}</strong> files (${fmtBytes(s.total_bytes)}) — 0 bytes downloaded.`
            : 'Preview total files &amp; GB safely before uploading anything.'}
        </div>
      </div>
      <button class="sm ${activeIdx === 3 ? 'primary' : ''}" onclick="doPost('/api/scan')" ${(!bothReady || d.busy) ? 'disabled' : ''}>${scanned ? 'Rescan Source' : 'Run Safe Scan'}</button>
    </div>

    <div class="${stepClass(4, started)}">
      <div>
        <div class="step-top"><span class="step-num">${started ? '✓' : '4'}</span><span class="step-title">Stream Migration</span></div>
        <div class="step-desc" style="margin-top:6px;">
          ${started
            ? 'Transfer active/recorded. Safe to pause or close anytime.'
            : 'Streams chunks directly in RAM and resumes mid-file if interrupted.'}
        </div>
      </div>
      <button class="sm ${activeIdx === 4 ? 'success' : ''}" onclick="doPost('/api/start')" ${(!bothReady || d.busy) ? 'disabled' : ''}>${started ? 'Running / Resume' : 'Start Migration'}</button>
    </div>
  `;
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
        b.innerHTML = `<span class="dot"></span>${isConn ? 'Connected' : 'Not Connected'}`;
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
    if (d.version) document.getElementById('verTag').textContent = 'v' + d.version;

    const srcLabel = s.source_provider || CONFIG?.provider_catalog?.find(x => x.key === d.source)?.name || d.source;
    const dstLabel = s.dest_provider || CONFIG?.provider_catalog?.find(x => x.key === d.destination)?.name || d.destination;
    document.getElementById('routeBadge').textContent = srcLabel + '  ➔  ' + dstLabel;

    const badge = document.getElementById('stateBadge');
    badge.className = 'badge ' + s.engine_state;
    document.getElementById('stateText').textContent = s.engine_state.replace(/_/g, ' ');
    document.getElementById('statusMsg').textContent = s.status_message || 'Zero-disk streaming cloud drive migration';

    const busy = !!d.busy;
    const paused = !!d.paused;
    document.getElementById('scanBtn').disabled = busy;
    document.getElementById('startBtn').style.display = (!busy) ? 'inline-flex' : 'none';
    document.getElementById('pauseBtn').style.display = (busy && !paused && d.mode === 'run') ? 'inline-flex' : 'none';
    document.getElementById('resumeBtn').style.display = (busy && paused) ? 'inline-flex' : 'none';
    document.getElementById('stopBtn').style.display = busy ? 'inline-flex' : 'none';

    const pct = Math.min(100, s.percent_bytes || 0);
    document.getElementById('pctLabel').textContent = pct.toFixed(2) + '%';
    const bar = document.getElementById('overallBar');
    bar.style.width = pct + '%';
    bar.classList.toggle('active-shimmer', busy && !paused);
    document.getElementById('bytesLabel').textContent = fmtBytes(s.transferred_bytes) + ' / ' + fmtBytes(s.total_bytes) + ' transferred';
    document.getElementById('etaLabel').textContent = 'ETA: ' + fmtDuration(s.eta_seconds);

    document.getElementById('speedVal').textContent = fmtBytes(s.speed_bps) + '/s';
    document.getElementById('completedVal').textContent = s.counts.completed.toLocaleString() + ' / ' + s.total_files.toLocaleString();
    document.getElementById('pendingSub').textContent = s.counts.pending.toLocaleString() + ' pending · ' + s.counts.in_progress + ' streaming';
    document.getElementById('quotaVal').textContent = fmtBytes(s.bytes_last_24h);
    document.getElementById('quotaSub').textContent = d.daily_limit_gb > 0 ? ('Safety cap: ' + d.daily_limit_gb + ' GB / 24h') : 'No 24h cap';
    document.getElementById('failedVal').textContent = s.counts.failed + ' / ' + s.counts.skipped;
    document.getElementById('retryInlineBtn').style.display = s.counts.failed > 0 ? 'inline-flex' : 'none';

    const activeEl = document.getElementById('activeList');
    if (!d.active.length) {
      activeEl.innerHTML = `<div class="empty-state">
        <div><strong>No files currently streaming</strong></div>
        <div class="hint" style="margin-top:4px;">When active, each parallel RAM chunk stream appears here with live per-file progress.</div>
      </div>`;
    } else {
      activeEl.innerHTML = d.active.map(f => {
        const fp = f.size > 0 ? Math.min(100, (f.bytes_uploaded / f.size) * 100) : 100;
        return `<div style="margin-bottom:14px;">
          <div class="row-between" style="margin-bottom:2px;">
            <span class="mono">${esc(f.path)}</span>
            <span class="mono muted">${fmtBytes(f.bytes_uploaded)} / ${fmtBytes(f.size)} (${fp.toFixed(1)}%)</span>
          </div>
          <div class="bar-bg bar-sm"><div class="bar-fill active-shimmer" style="width:${fp}%"></div></div>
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

    if (d.events && d.events.length) {
      document.getElementById('eventsBox').innerHTML = d.events.map(e => {
        const t = new Date(e.ts * 1000).toLocaleTimeString();
        return `<div class="log-line"><span class="muted">${t}</span> <span class="lvl-${esc(e.level)}">[${esc(e.level)}]</span> ${esc(e.message)}</div>`;
      }).join('');
    }

    if (d.autostart) {
      const as = d.autostart;
      const sb = document.getElementById('svcBadge');
      sb.className = 'badge ' + (as.installed ? 'ok' : 'warn');
      document.getElementById('svcText').textContent = as.installed ? as.state : 'Not Installed';
      document.getElementById('svcMsg').textContent = as.message || '';
      document.getElementById('svcInstallBtn').disabled = !as.supported;
      document.getElementById('svcStartBtn').disabled = !as.installed;
      document.getElementById('svcStopBtn').disabled = !as.installed;
      document.getElementById('svcUninstallBtn').disabled = !as.installed;
    }

    if (d.rclone) {
      const rc = d.rclone;
      const rb = document.getElementById('rcBadge');
      rb.className = 'badge ' + (rc.installed ? 'ok' : 'warn');
      document.getElementById('rcText').textContent = rc.installed ? 'Installed' : 'Not Installed';
      document.getElementById('rcMsg').textContent = rc.message || '';
      document.getElementById('rcInstallBtn').textContent = rc.installed ? 'Reinstall / Update Engine' : 'Download & Install Engine';
    }

    renderOnboarding(d);
    updateOAuthBoxes();
    refreshWizardLive();
  } catch (e) {
    document.getElementById('statusMsg').textContent = 'Reconnecting to local CloudBridge service...';
  }
}

// ==================== INTERACTIVE 4-STEP GUIDED CONNECTION WIZARD ====================
let WIZ_OPEN = false;
let WIZ_STEP = 1;
let WIZ_VERIFY_STATE = { source: null, destination: null };

function copyText(txt, label='Copied!') {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(txt).then(() => toast(label));
  } else {
    toast(txt);
  }
}
function copyChip(val) {
  return `<span class="copy-chip" data-copy="${esc(val)}" onclick="copyText(this.dataset.copy, 'Copied to clipboard!')" title="Click to copy">${esc(val)} ⧉</span>`;
}

function getProviderWizardSteps(pkey, roleKey) {
  const isDest = roleKey === 'destination';
  const map = {
    onedrive: [
      `<strong>No Azure or Business account required!</strong> Works directly with any personal Outlook / Hotmail / Live / Microsoft account (and Work/School accounts too).`,
      `Click <strong>1-Click Sign In to Microsoft OneDrive</strong> below. Your browser will open Microsoft's official sign-in page — log in with your personal OneDrive account and click <strong>Accept</strong>.`,
      `CloudBridge saves your encrypted token locally and automatically detects your personal OneDrive library. ${isDest ? '' : 'Your source files are never deleted or modified.'}`
    ],
    gdrive: [
      `<strong>No Google Cloud project &amp; no API keys required!</strong> CloudBridge connects directly via the official <strong>Google Drive for Desktop</strong> app using your already-signed-in personal Google account (zero <code>403 rate_limit_exceeded</code> errors).`,
      `Click the green <strong>Use Google Drive Desktop (No API Keys!)</strong> button below. If Google Drive for Desktop isn't installed yet, download it free from Google, sign in once, and click <strong>Re-scan</strong>.`,
      `<strong>Built-in CloudBridge SSD Cache Guard:</strong> Automatically pauses briefly whenever Google Drive's local upload cache reaches 12 GB or your C: free space drops below 15 GB — so migrating 400 GB+ never fills your disk.`
    ],
    dropbox: [
      `<strong>No Dropbox Developer App required!</strong> Works with any personal or business Dropbox account.`,
      `Click <strong>1-Click Sign In to Dropbox</strong> below — log in in your browser and click <strong>Allow</strong>.`
    ],
    protondrive: [
      `If prompted below, click <strong>Install CloudBridge Sync Engine</strong> once — this installs the local encrypted streaming engine so Proton Drive stays end-to-end encrypted with zero temp disk.`,
      `Enter your <strong>Proton email</strong> and <strong>password</strong> below. If your Proton account uses 2FA, enter your current 6-digit authenticator code (and Mailbox Password only if you have a two-password account).`,
      `Click <strong>Save &amp; Verify Connection</strong> to confirm CloudBridge can access your encrypted Proton Drive.`
    ],
    jottacloud: [
      `If prompted below, click <strong>Download &amp; Install Engine</strong> once (one-time ~20 MB local download).`,
      `Open Jottacloud Security Settings, scroll to <strong>Personal Login Token</strong>, and click <strong>Generate</strong>.<br/><a class="deep-link" href="https://www.jottacloud.com/web/secure" target="_blank">Open Jottacloud Security Settings ↗</a>`,
      `Paste that one-time token below and click <strong>Save &amp; Verify Connection</strong> — CloudBridge automatically trades it for a long-lived refresh token.`
    ],
    pcloud: [
      `<strong>No developer app required!</strong> Select your pCloud data center region (<strong>United States</strong> or <strong>Europe</strong>) below.`,
      `Click <strong>1-Click Sign In to pCloud</strong> — log in with your personal pCloud account in the browser and click <strong>Allow</strong>.`
    ],
    box: [
      `<strong>No Box Developer App required!</strong> Click <strong>1-Click Sign In to Box</strong> below, log in with your Box account, and click <strong>Grant access</strong>.`
    ],
    mega: [
      `If prompted below, click <strong>Download &amp; Install Engine</strong> once.`,
      `Enter your <strong>MEGA email</strong> and <strong>password</strong> below, then click <strong>Save &amp; Verify Connection</strong>.`
    ],
    icloud: [
      `If prompted below, click <strong>Download &amp; Install Engine</strong> once.`,
      `Enter your <strong>Apple ID</strong>, <strong>password</strong>, and optional <strong>trust token</strong> below, then click <strong>Save &amp; Verify Connection</strong>.`
    ],
    s3: [
      `Create an S3 bucket and an API Access Key ID + Secret Access Key with read/write access on AWS S3, Backblaze B2, Cloudflare R2, Wasabi, or MinIO.`,
      `For AWS S3 leave <strong>Endpoint URL</strong> empty; for Backblaze B2 / Cloudflare R2 / Wasabi paste your regional S3 endpoint URL below.`,
      `Click <strong>Save &amp; Verify Connection</strong> to confirm bucket access.`
    ],
    webdav: [
      `Generate an <strong>App Password</strong> in your provider's security settings (Nextcloud, ownCloud, Koofr, Synology NAS, or Hetzner Storage Box).`,
      `Paste your WebDAV Base URL (e.g. <code>https://cloud.example.com/remote.php/dav/files/alice</code>), username, and app password below, then click <strong>Save &amp; Verify Connection</strong>.`
    ],
    local: [
      `Choose any local folder, external USB drive (e.g. ${copyChip('D:\\\\CloudBackup')}), or mapped NAS/SMB share (e.g. ${copyChip('\\\\\\\\NAS\\\\Backups')}).`,
      `Paste the folder path below and click <strong>Save &amp; Verify Connection</strong>.`
    ],
    rclone: [
      `If prompted below, click <strong>Install CloudBridge Sync Engine</strong> once.`,
      `Enter a saved <strong>Remote Name</strong> OR enter any of 70+ supported <strong>Backend Types</strong> (e.g. ${copyChip('koofr')}, ${copyChip('yandex')}, ${copyChip('filen')}, ${copyChip('storj')}, ${copyChip('sftp')}) plus <code>key=value</code> options, then click <strong>Save &amp; Verify Connection</strong>.`
    ]
  };
  return map[pkey] || ['Fill in the credentials below and click Save &amp; Verify Connection.'];
}

function openWizard(requestedStep=null) {
  if (!CONFIG) return;
  WIZ_OPEN = true;
  if (requestedStep !== null) {
    WIZ_STEP = requestedStep;
  } else {
    const rdSrc = LAST_STATUS?.readiness?.source?.ready;
    const rdDst = LAST_STATUS?.readiness?.destination?.ready;
    if (!rdSrc) WIZ_STEP = 1;
    else if (!rdDst) WIZ_STEP = 3;
    else WIZ_STEP = 4;
  }
  document.getElementById('wizBackdrop').classList.add('open');
  renderWizard();
}

function closeWizard() {
  WIZ_OPEN = false;
  document.getElementById('wizBackdrop').classList.remove('open');
}

function renderWizardStepper() {
  const rdSrc = !!LAST_STATUS?.readiness?.source?.ready;
  const rdDst = !!LAST_STATUS?.readiness?.destination?.ready;
  const steps = [
    { n: 1, label: 'Choose Clouds', done: true },
    { n: 2, label: 'Connect Source', done: rdSrc },
    { n: 3, label: 'Connect Dest', done: rdDst },
    { n: 4, label: 'Verify & Scan', done: rdSrc && rdDst && !!(LAST_STATUS?.summary?.last_scan_completed_at) }
  ];
  document.getElementById('wizStepper').innerHTML = steps.map(st => {
    const cls = WIZ_STEP === st.n ? 'wiz-step-pill active' : (st.done ? 'wiz-step-pill done' : 'wiz-step-pill');
    return `<div class="${cls}" onclick="goWizardStep(${st.n})"><span class="wiz-num">${st.done && WIZ_STEP !== st.n ? '✓' : st.n}</span><span>${st.label}</span></div>`;
  }).join('');
}

async function goWizardStep(step) {
  if (WIZ_STEP === 1) await saveWizardRoute();
  if (WIZ_STEP === 2) await saveWizardProvider('source', true);
  if (WIZ_STEP === 3) await saveWizardProvider('destination', true);
  WIZ_STEP = step;
  renderWizard();
}

function renderWizardProviderFields(pkey, roleKey='destination') {
  const p = CONFIG.providers[pkey] || {};
  if (pkey === 'onedrive') {
    return `
      <details class="help-box" style="margin-top:0;"><summary>Advanced (optional): Use your own Azure Client ID instead of 1-Click Login</summary>
        <label>Microsoft Application (client) ID</label>
        <input type="text" data-wiz-prov="onedrive" data-wiz-field="client_id" value="${esc(p.client_id || '')}" placeholder="Leave empty for 1-Click Personal Sign-In" />
        <label>Account Type / Tenant</label>
        <input type="text" data-wiz-prov="onedrive" data-wiz-field="tenant" value="${esc(p.tenant || 'common')}" />
      </details>`;
  }
  if (pkey === 'gdrive') {
    const mounts = LAST_STATUS?.gdrive_desktop_mounts || CONFIG?.gdrive_desktop_mounts || [];
    const activeMount = (p.desktop_mount_path || '').trim();
    const btns = mounts.map(m =>
      `<button class="success" data-mount="${esc(m.path)}" onclick="wizUseGDriveDesktop('${roleKey}', this.dataset.mount)">Use ${esc(m.label)} (No API Keys!)</button>`
    ).join(' ');
    const topBox = activeMount
      ? `<div class="readiness-bar ready" style="margin-top:0;">✓ Connected via Google Drive for Desktop (${esc(activeMount)}) — 0 API keys!</div>
         <div class="hint" style="margin-bottom:8px;">Includes CloudBridge SSD Cache Guard (auto-pauses if cache &gt; ${esc(p.desktop_max_cache_gb ?? 12)} GB or free disk &lt; ${esc(p.desktop_min_free_gb ?? 15)} GB).</div>`
      : (mounts.length
          ? `<div class="auth-box" style="margin-top:0; border-color:rgba(34,197,94,0.45); background:rgba(34,197,94,0.10);">
               <div style="font-weight:700; margin-bottom:4px;">✓ Google Drive for Desktop detected!</div>
               <div class="hint" style="margin:0 0 10px;">Click below to connect immediately — zero Google Cloud project, zero API keys, zero 403 errors.</div>
               <div class="actions">
                 ${btns}
                 <button class="sm ghost" onclick="rescanGDriveMounts()">Re-scan</button>
               </div>
             </div>`
          : `<div class="auth-box" style="margin-top:0;">
               <div style="font-weight:700; margin-bottom:4px;">Google Drive for Desktop not detected yet</div>
               <div class="hint" style="margin:0 0 10px;">Download &amp; sign in to Google Drive for Desktop (free, official Google app), then click Re-scan.</div>
               <div class="actions">
                 <a class="deep-link" style="margin-top:0;" href="https://www.google.com/drive/download/" target="_blank">Download Google Drive for Desktop ↗</a>
                 <button class="primary sm" onclick="rescanGDriveMounts()">Re-scan for Google Drive</button>
               </div>
             </div>`);
    return `
      ${topBox}
      <details class="help-box" style="margin-top:10px;"><summary>Custom Google Drive Desktop Folder &amp; SSD Cache Guard</summary>
        <label>Google Drive Desktop Mount Path</label>
        <input type="text" data-wiz-prov="gdrive" data-wiz-field="desktop_mount_path" value="${esc(p.desktop_mount_path || '')}" placeholder="e.g. G:\\\\My Drive" />
        <div class="grid-2">
          <div><label>Max Upload Cache (GB)</label><input type="number" data-wiz-prov="gdrive" data-wiz-field="desktop_max_cache_gb" min="2" max="200" value="${esc(p.desktop_max_cache_gb ?? 12)}" /></div>
          <div><label>Min Free Local Disk (GB)</label><input type="number" data-wiz-prov="gdrive" data-wiz-field="desktop_min_free_gb" min="5" max="200" value="${esc(p.desktop_min_free_gb ?? 15)}" /></div>
        </div>
      </details>
      <details class="help-box" style="margin-top:8px;"><summary>Advanced (optional): Direct API via Google Cloud credentials.json (for headless servers)</summary>
        <label>Upload Google <code>credentials.json</code></label>
        <div class="upload-drop">
          <span class="hint" style="margin:0;">${p.client_id ? '<span class="ok-text">✓ credentials.json loaded (' + esc(p.client_id.slice(0,22)) + '...)</span>' : 'Select downloaded <code>credentials.json</code>'}</span>
          <input type="file" accept=".json" onchange="uploadGoogleJsonFromWizard(this)" />
        </div>
        <label>Client ID</label>
        <input type="text" data-wiz-prov="gdrive" data-wiz-field="client_id" value="${esc(p.client_id || '')}" placeholder="...apps.googleusercontent.com" />
        <label>Client Secret ${p.has_client_secret ? '<span class="ok-text">(saved)</span>' : ''}</label>
        <input type="password" data-wiz-prov="gdrive" data-wiz-field="client_secret" value="" placeholder="${p.has_client_secret ? '•••••••• (saved)' : 'GOCSPX-...'}" />
        <div class="actions" style="margin-top:10px;">
          <button class="primary sm" onclick="wizConnectOAuth('${roleKey}', 'gdrive')">Connect Google Drive (API)</button>
        </div>
      </details>`;
  }
  if (pkey === 'dropbox') {
    return `
      <details class="help-box" style="margin-top:0;"><summary>Advanced (optional): Use your own Dropbox App Key instead of 1-Click Login</summary>
        <label>Dropbox App Key</label>
        <input type="text" data-wiz-prov="dropbox" data-wiz-field="app_key" value="${esc(p.app_key || '')}" placeholder="Leave empty for 1-Click Personal Sign-In" />
        <label>Dropbox App Secret ${p.has_app_secret ? '<span class="ok-text">(saved)</span>' : ''}</label>
        <input type="password" data-wiz-prov="dropbox" data-wiz-field="app_secret" value="" placeholder="${p.has_app_secret ? '•••••••• (saved)' : 'Optional'}" />
      </details>`;
  }
  if (pkey === 'protondrive') {
    return `
      <label>Proton Email</label>
      <input type="text" data-wiz-prov="protondrive" data-wiz-field="username" value="${esc(p.username || '')}" placeholder="you@proton.me" />
      <label>Proton Password ${p.has_password ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-wiz-prov="protondrive" data-wiz-field="password" value="" placeholder="${p.has_password ? '•••••••• (saved)' : 'Account password'}" />
      <div class="grid-2">
        <div><label>2FA TOTP Code (optional)</label><input type="text" data-wiz-prov="protondrive" data-wiz-field="otp_2fa" value="${esc(p.otp_2fa || '')}" placeholder="6-digit code" /></div>
        <div><label>Mailbox Password (optional)</label><input type="password" data-wiz-prov="protondrive" data-wiz-field="mailbox_password" value="" placeholder="Only for 2-password accounts" /></div>
      </div>`;
  }
  if (pkey === 'jottacloud') {
    return `
      <label>Jottacloud Personal Login Token ${p.has_login_token ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-wiz-prov="jottacloud" data-wiz-field="login_token" value="" placeholder="${p.has_login_token ? '•••••••• (saved)' : 'Paste token from jottacloud.com/web/secure'}" />
      <div class="grid-2">
        <div><label>Device (optional)</label><input type="text" data-wiz-prov="jottacloud" data-wiz-field="device" value="${esc(p.device || '')}" placeholder="Jotta (default)" /></div>
        <div><label>Mountpoint (optional)</label><input type="text" data-wiz-prov="jottacloud" data-wiz-field="mountpoint" value="${esc(p.mountpoint || '')}" placeholder="Archive (default)" /></div>
      </div>`;
  }
  if (pkey === 'pcloud') {
    return `
      <label>Data Center Region</label>
      <select data-wiz-prov="pcloud" data-wiz-field="region">
        <option value="us" ${(p.region || 'us') === 'us' ? 'selected' : ''}>United States (api.pcloud.com)</option>
        <option value="eu" ${(p.region || '') === 'eu' ? 'selected' : ''}>Europe (eapi.pcloud.com)</option>
      </select>
      <details class="help-box" style="margin-top:10px;"><summary>Advanced (optional): Use custom pCloud Client ID &amp; Secret</summary>
        <div class="grid-2">
          <div><label>Client ID</label><input type="text" data-wiz-prov="pcloud" data-wiz-field="client_id" value="${esc(p.client_id || '')}" /></div>
          <div><label>Client Secret ${p.has_client_secret ? '<span class="ok-text">(saved)</span>' : ''}</label><input type="password" data-wiz-prov="pcloud" data-wiz-field="client_secret" value="" placeholder="${p.has_client_secret ? '••••••••' : ''}" /></div>
        </div>
      </details>`;
  }
  if (pkey === 'box') {
    return `
      <details class="help-box" style="margin-top:0;"><summary>Advanced (optional): Use custom Box Client ID &amp; Secret</summary>
        <div class="grid-2">
          <div><label>Box Client ID</label><input type="text" data-wiz-prov="box" data-wiz-field="client_id" value="${esc(p.client_id || '')}" /></div>
          <div><label>Box Client Secret ${p.has_client_secret ? '<span class="ok-text">(saved)</span>' : ''}</label><input type="password" data-wiz-prov="box" data-wiz-field="client_secret" value="" placeholder="${p.has_client_secret ? '••••••••' : ''}" /></div>
        </div>
      </details>`;
  }
  if (pkey === 'mega') {
    return `
      <div class="grid-2">
        <div><label>MEGA Email</label><input type="text" data-wiz-prov="mega" data-wiz-field="username" value="${esc(p.username || '')}" /></div>
        <div><label>MEGA Password ${p.has_password ? '<span class="ok-text">(saved)</span>' : ''}</label><input type="password" data-wiz-prov="mega" data-wiz-field="password" value="" placeholder="${p.has_password ? '••••••••' : ''}" /></div>
      </div>`;
  }
  if (pkey === 'icloud') {
    return `
      <label>Apple ID</label><input type="text" data-wiz-prov="icloud" data-wiz-field="apple_id" value="${esc(p.apple_id || '')}" />
      <div class="grid-2">
        <div><label>Password ${p.has_password ? '<span class="ok-text">(saved)</span>' : ''}</label><input type="password" data-wiz-prov="icloud" data-wiz-field="password" value="" /></div>
        <div><label>Trust Token (optional)</label><input type="password" data-wiz-prov="icloud" data-wiz-field="trust_token" value="" /></div>
      </div>`;
  }
  if (pkey === 's3') {
    return `
      <div class="grid-2">
        <div><label>Endpoint URL (blank for AWS S3)</label><input type="text" data-wiz-prov="s3" data-wiz-field="endpoint_url" value="${esc(p.endpoint_url || '')}" placeholder="https://s3.us-west-004.backblazeb2.com" /></div>
        <div><label>Bucket Name</label><input type="text" data-wiz-prov="s3" data-wiz-field="bucket" value="${esc(p.bucket || '')}" /></div>
      </div>
      <div class="grid-2">
        <div><label>Region</label><input type="text" data-wiz-prov="s3" data-wiz-field="region" value="${esc(p.region || 'us-east-1')}" /></div>
        <div><label>Access Key ID</label><input type="text" data-wiz-prov="s3" data-wiz-field="access_key_id" value="${esc(p.access_key_id || '')}" /></div>
      </div>
      <label>Secret Access Key ${p.has_secret_access_key ? '<span class="ok-text">(saved)</span>' : ''}</label>
      <input type="password" data-wiz-prov="s3" data-wiz-field="secret_access_key" value="" placeholder="${p.has_secret_access_key ? '••••••••' : ''}" />`;
  }
  if (pkey === 'webdav') {
    return `
      <label>WebDAV Base URL</label><input type="text" data-wiz-prov="webdav" data-wiz-field="base_url" value="${esc(p.base_url || '')}" placeholder="https://cloud.example.com/remote.php/dav/files/alice" />
      <div class="grid-2">
        <div><label>Username</label><input type="text" data-wiz-prov="webdav" data-wiz-field="username" value="${esc(p.username || '')}" /></div>
        <div><label>App Password ${p.has_password ? '<span class="ok-text">(saved)</span>' : ''}</label><input type="password" data-wiz-prov="webdav" data-wiz-field="password" value="" /></div>
      </div>`;
  }
  if (pkey === 'local') {
    return `<label>Local / External Drive / NAS Path</label><input type="text" data-wiz-prov="local" data-wiz-field="base_path" value="${esc(p.base_path || '')}" placeholder="D:\\CloudBackup" />`;
  }
  return `
    <div class="grid-2">
      <div><label>Saved Remote Name</label><input type="text" data-wiz-prov="rclone" data-wiz-field="remote_name" value="${esc(p.remote_name || '')}" placeholder="e.g. my_koofr" /></div>
      <div><label>OR Backend Type</label><input type="text" data-wiz-prov="rclone" data-wiz-field="backend_type" value="${esc(p.backend_type || '')}" placeholder="e.g. koofr, yandex, sftp" /></div>
    </div>
    <label>Backend Options (key=value per line)</label>
    <textarea data-wiz-prov="rclone" data-wiz-field="options">${esc(p.options || '')}</textarea>`;
}

function renderWizard() {
  if (!WIZ_OPEN || !CONFIG) return;
  renderWizardStepper();

  const body = document.getElementById('wizBody');
  const footer = document.getElementById('wizFooter');
  const optsHtml = CONFIG.provider_catalog.map(p => `<option value="${esc(p.key)}">${esc(p.name)}</option>`).join('');

  if (WIZ_STEP === 1) {
    document.getElementById('wizSubtitle').textContent = 'Step 1 of 4 — Select which cloud drive you are leaving and where your files should go.';
    body.innerHTML = `
      <div class="presets">
        <button class="preset-chip" onclick="wizPreset('onedrive','gdrive',700)">OneDrive → Google Drive</button>
        <button class="preset-chip" onclick="wizPreset('onedrive','protondrive',0)">OneDrive → Proton Drive</button>
        <button class="preset-chip" onclick="wizPreset('gdrive','jottacloud',0)">Google Drive → Jottacloud</button>
        <button class="preset-chip" onclick="wizPreset('dropbox','gdrive',700)">Dropbox → Google Drive</button>
        <button class="preset-chip" onclick="wizPreset('onedrive','pcloud',0)">OneDrive → pCloud</button>
        <button class="preset-chip" onclick="wizPreset('onedrive','local',0)">OneDrive → External / NAS</button>
      </div>
      <div class="wiz-form-box">
        <div class="grid-2">
          <div>
            <label>Source Drive (Copy FROM)</label>
            <select id="wizSrcProv">${optsHtml}</select>
            <label>Source Subfolder (optional)</label>
            <input type="text" id="wizSrcPath" value="${esc(CONFIG.source.path || '')}" placeholder="Leave blank for entire drive" />
          </div>
          <div>
            <label>Destination Drive (Copy TO)</label>
            <select id="wizDstProv">${optsHtml}</select>
            <label>Destination Folder (optional)</label>
            <input type="text" id="wizDstPath" value="${esc(CONFIG.destination.path || '')}" placeholder="e.g. CloudBridge Migration" />
          </div>
        </div>
      </div>`;
    document.getElementById('wizSrcProv').value = CONFIG.source.provider;
    document.getElementById('wizDstProv').value = CONFIG.destination.provider;
    footer.innerHTML = `
      <button class="ghost" onclick="closeWizard()">Cancel</button>
      <button class="primary" onclick="goWizardStep(2)">Next: Connect Source Drive →</button>`;
    return;
  }

  if (WIZ_STEP === 2 || WIZ_STEP === 3) {
    const roleKey = WIZ_STEP === 2 ? 'source' : 'destination';
    const roleTitle = WIZ_STEP === 2 ? 'Source' : 'Destination';
    const pkey = roleKey === 'source' ? CONFIG.source.provider : CONFIG.destination.provider;
    const meta = CONFIG.provider_catalog.find(x => x.key === pkey) || { name: pkey, auth_mode: 'none', uses_rclone: false };
    const isOauth = meta.auth_mode.startsWith('oauth');
    const connected = !!LAST_STATUS?.auth_connected?.[pkey];
    const rc = LAST_STATUS?.rclone || CONFIG?.rclone || { installed: false };
    const steps = getProviderWizardSteps(pkey, roleKey);

    document.getElementById('wizSubtitle').textContent = `Step ${WIZ_STEP} of 4 — Follow these steps to connect your ${roleTitle} (${meta.name}).`;

    const rcHtml = meta.uses_rclone && !rc.installed
      ? `<div class="auth-box" style="margin-bottom:12px;">
           <div class="row-between" style="margin-bottom:4px;">
             <strong>One-Time CloudBridge Sync Engine Setup</strong>
             <button class="primary sm" onclick="wizInstallRclone(this)">Install CloudBridge Sync Engine (~20 MB)</button>
           </div>
           <div class="hint" style="margin:0;">Installs CloudBridge's local encrypted streaming engine so ${esc(meta.name)} streams with zero temp disk usage.</div>
         </div>`
      : (meta.uses_rclone ? `<div class="hint ok-text" style="margin-bottom:8px;">✓ CloudBridge Sync Engine ready</div>` : '');

    body.innerHTML = `
      <div class="wiz-guide-list">
        ${steps.map((html, idx) => `<div class="wiz-instruction"><span class="inum">${idx + 1}</span><div>${html}</div></div>`).join('')}
      </div>
      ${rcHtml}
      <div class="wiz-form-box">
        ${renderWizardProviderFields(pkey, roleKey)}
        <div class="actions" style="margin-top:14px;">
          ${pkey === 'gdrive'
            ? `<button onclick="wizSaveAndVerify('${roleKey}')">Test ${roleTitle} Connection</button>`
            : (isOauth
                ? `<button class="success" onclick="wizConnectOAuth('${roleKey}', '${pkey}')">${connected ? 'Reconnect ' + esc(meta.name) : '1-Click Sign In to ' + esc(meta.name)}</button>
                   <button onclick="wizSaveAndVerify('${roleKey}')">Test ${roleTitle} Connection</button>`
                : `<button class="primary" onclick="wizSaveAndVerify('${roleKey}')">Save &amp; Verify ${esc(meta.name)}</button>
                   <button onclick="wizSaveAndVerify('${roleKey}')">Test ${roleTitle} Connection</button>`)}
        </div>
        <div id="wizOAuthLive"></div>
        <div id="wizVerifyOut" class="wiz-verify-box"></div>
      </div>`;

    const nextLabel = WIZ_STEP === 2 ? 'Next: Connect Destination Drive →' : 'Next: Review & Launch →';
    footer.innerHTML = `
      <button onclick="goWizardStep(${WIZ_STEP - 1})">← Back</button>
      <button class="primary" onclick="goWizardStep(${WIZ_STEP + 1})">${nextLabel}</button>`;
    refreshWizardLive();
    return;
  }

  // Step 4: Review & Launch
  document.getElementById('wizSubtitle').textContent = 'Step 4 of 4 — Confirm both connections and run a safe dry-run scan.';
  const rdSrc = LAST_STATUS?.readiness?.source || { ready: false, reason: 'Not checked' };
  const rdDst = LAST_STATUS?.readiness?.destination || { ready: false, reason: 'Not checked' };
  const srcMeta = CONFIG.provider_catalog.find(x => x.key === CONFIG.source.provider) || { name: CONFIG.source.provider };
  const dstMeta = CONFIG.provider_catalog.find(x => x.key === CONFIG.destination.provider) || { name: CONFIG.destination.provider };
  const as = LAST_STATUS?.autostart || { supported: false, installed: false };

  body.innerHTML = `
    <div class="grid-2" style="margin-top:6px;">
      <div class="wiz-form-box" style="margin-top:0;">
        <div class="row-between"><strong>Source: ${esc(srcMeta.name)}</strong><span class="badge ${rdSrc.ready ? 'ok' : 'warn'}">${rdSrc.ready ? 'Ready' : 'Action needed'}</span></div>
        <div class="hint">${esc(rdSrc.reason)}</div>
        <div class="hint">Subfolder: <span class="mono">${esc(CONFIG.source.path || '/ (entire drive)')}</span></div>
        ${!rdSrc.ready ? `<button class="sm primary" style="margin-top:10px;" onclick="goWizardStep(2)">Fix Source Setup →</button>` : ''}
      </div>
      <div class="wiz-form-box" style="margin-top:0;">
        <div class="row-between"><strong>Destination: ${esc(dstMeta.name)}</strong><span class="badge ${rdDst.ready ? 'ok' : 'warn'}">${rdDst.ready ? 'Ready' : 'Action needed'}</span></div>
        <div class="hint">${esc(rdDst.reason)}</div>
        <div class="hint">Folder: <span class="mono">${esc(CONFIG.destination.path || '/ (drive root)')}</span></div>
        ${!rdDst.ready ? `<button class="sm primary" style="margin-top:10px;" onclick="goWizardStep(3)">Fix Destination Setup →</button>` : ''}
      </div>
    </div>

    <div class="wiz-form-box">
      <div class="row-between" style="margin-bottom:4px;">
        <strong>Transfer Safety Summary</strong>
        <span class="micro-pill">~${CONFIG.chunk_size_mb * CONFIG.concurrency} MB RAM · 0 bytes temp disk</span>
      </div>
      <div class="hint">First, CloudBridge runs a <strong>Dry-Run Scan</strong> to list every file &amp; total size without downloading file data. Then click <strong>Start Migration</strong> on the Dashboard whenever you're ready.</div>
      ${as.supported ? `<div class="row-between" style="margin-top:12px; padding-top:10px; border-top:1px solid var(--border);">
        <div><strong>Auto-resume after Windows restarts</strong><div class="hint" style="margin:0;">${as.installed ? 'Already enabled in Windows Task Scheduler.' : 'Optional: runs quietly in system tray at login.'}</div></div>
        <button class="sm" onclick="svcAction('/api/service/install')" ${as.installed ? 'disabled' : ''}>${as.installed ? 'Enabled ✓' : 'Enable Auto-Start'}</button>
      </div>` : ''}
    </div>`;

  const bothReady = rdSrc.ready && rdDst.ready;
  footer.innerHTML = `
    <button onclick="goWizardStep(3)">← Back</button>
    <div class="actions">
      <button onclick="closeWizard(); switchTab('dashboard');">Finish Later</button>
      <button class="success" onclick="wizFinishAndScan()" ${bothReady ? '' : 'disabled'}>Run Safe Dry-Run Scan →</button>
    </div>`;
}

function refreshWizardLive() {
  if (!WIZ_OPEN || !LAST_STATUS) return;
  renderWizardStepper();
  if (WIZ_STEP !== 2 && WIZ_STEP !== 3) return;
  const roleKey = WIZ_STEP === 2 ? 'source' : 'destination';
  const pkey = roleKey === 'source' ? CONFIG.source.provider : CONFIG.destination.provider;

  const oauthEl = document.getElementById('wizOAuthLive');
  if (oauthEl) {
    const sess = LAST_STATUS.auth_sessions?.[pkey];
    const isConn = !!LAST_STATUS.auth_connected?.[pkey];
    if (sess && sess.status === 'starting') {
      oauthEl.innerHTML = `<div class="auth-box"><div><strong>${esc(sess.message || 'Preparing sign-in...')}</strong></div><div class="hint">Your browser will open automatically in a moment.</div></div>`;
    } else if (sess && sess.status === 'awaiting_user' && sess.user_code) {
      oauthEl.innerHTML = `<div class="auth-box">
        <div><strong>Step A:</strong> Open <a href="${esc(sess.verification_uri)}" target="_blank" style="color:#93c5fd;font-weight:700;">${esc(sess.verification_uri)} ↗</a></div>
        <div style="margin-top:6px;"><strong>Step B:</strong> Paste this code:</div>
        <div><span class="code-pill">${esc(sess.user_code)}</span>
        <button class="sm primary" onclick="copyText('${esc(sess.user_code)}', 'Microsoft code copied!')">Copy Code</button></div>
        <div class="hint">Waiting for sign-in confirmation... this box will turn green automatically!</div>
      </div>`;
    } else if (sess && sess.status === 'awaiting_user' && sess.auth_url) {
      oauthEl.innerHTML = `<div class="auth-box">
        <div>Sign-in tab opened! If your browser blocked the popup, <a href="${esc(sess.auth_url)}" target="_blank" style="color:#93c5fd;font-weight:700;">click here to sign in to ${esc(pkey)} ↗</a>.</div>
        <div class="hint">Waiting for authorization callback...</div>
      </div>`;
    } else if (sess && sess.status === 'connected') {
      oauthEl.innerHTML = `<div class="readiness-bar ready" style="margin-top:10px;">✓ ${esc(sess.message || 'Account connected!')}</div>`;
    } else if (sess && sess.status === 'error') {
      oauthEl.innerHTML = `<div class="hint err-text" style="margin-top:8px;">✗ ${esc(sess.error || sess.message)}</div>`;
    } else if (isConn && !(pkey === 'gdrive' && CONFIG?.providers?.gdrive?.desktop_mount_path)) {
      oauthEl.innerHTML = `<div class="readiness-bar ready" style="margin-top:10px;">✓ Account connected</div>`;
    }
  }

  const verEl = document.getElementById('wizVerifyOut');
  const v = WIZ_VERIFY_STATE[roleKey];
  if (verEl && v) {
    verEl.innerHTML = v.ok
      ? `<div class="readiness-bar ready">✓ Connected: ${esc(v.provider)} (${esc(v.account)}) — Used: ${fmtBytes(v.used_bytes)}${v.total_bytes ? ' / ' + fmtBytes(v.total_bytes) : ''}</div>`
      : `<div class="hint err-text">✗ ${esc(v.error || 'Connection test failed')}</div>`;
  }
}

async function wizPreset(src, dst, dailyLimitGb) {
  document.getElementById('wizSrcProv').value = src;
  document.getElementById('wizDstProv').value = dst;
  await fetch('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      source: { provider: src, path: document.getElementById('wizSrcPath').value },
      destination: { provider: dst, path: document.getElementById('wizDstPath').value },
      daily_upload_limit_gb: dailyLimitGb,
    }),
  });
  await loadConfig();
  await refreshStatus();
  toast(`Selected ${src} → ${dst}!`);
}

async function saveWizardRoute() {
  const sp = document.getElementById('wizSrcProv');
  const dp = document.getElementById('wizDstProv');
  if (!sp || !dp) return;
  const r = await fetch('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      source: { provider: sp.value, path: document.getElementById('wizSrcPath').value },
      destination: { provider: dp.value, path: document.getElementById('wizDstPath').value },
    }),
  });
  if (r.ok) {
    CONFIG = await r.json();
    await loadConfig();
    await refreshStatus();
  }
}

async function saveWizardProvider(roleKey, silent=false) {
  const providers = {};
  document.querySelectorAll('[data-wiz-prov][data-wiz-field]').forEach(el => {
    const p = el.dataset.wizProv, f = el.dataset.wizField;
    if (!providers[p]) providers[p] = {};
    providers[p][f] = el.value;
  });
  if (!Object.keys(providers).length) return true;
  const r = await fetch('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ providers }),
  });
  const d = await r.json();
  if (!r.ok || d.error) {
    if (!silent) toast(d.error || 'Could not save credentials', true);
    return false;
  }
  CONFIG = d;
  await loadConfig();
  await refreshStatus();
  return true;
}

async function uploadGoogleJsonFromWizard(inputEl) {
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
    toast('credentials.json imported! Now click Save & Connect Google Drive.');
    await loadConfig();
    await refreshStatus();
    renderWizard();
  }
}

async function wizUseGDriveDesktop(roleKey, mountPath) {
  const ok = await useGDriveDesktop(mountPath);
  if (!ok) return;
  const r = await fetch('/api/check/' + roleKey, { method: 'POST' });
  const d = await r.json();
  WIZ_VERIFY_STATE[roleKey] = d;
  await refreshStatus();
  renderWizard();
}

async function wizConnectOAuth(roleKey, pkey) {
  const ok = await saveWizardProvider(roleKey, false);
  if (!ok) return;
  const liveEl = document.getElementById('wizOAuthLive');
  if (liveEl) {
    liveEl.innerHTML = `<div class="auth-box"><strong>Preparing 1-Click Sign-In...</strong><div class="hint">Opening ${esc(pkey)} sign-in in your browser (downloading sign-in engine automatically on first run if needed)...</div></div>`;
  }
  const r = await fetch('/api/auth/' + pkey + '/start', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mode: 'auto' }),
  });
  const d = await r.json();
  if (!r.ok || d.error) {
    toast(d.error || 'Could not start sign-in', true);
    return;
  }
  if (d.auth_url && d.mode !== 'easy') window.open(d.auth_url, '_blank');
  await refreshStatus();
}

async function wizSaveAndVerify(roleKey) {
  const ok = await saveWizardProvider(roleKey, false);
  if (!ok) return;
  const verEl = document.getElementById('wizVerifyOut');
  if (verEl) verEl.innerHTML = '<span class="muted">Testing connection...</span>';
  const r = await fetch('/api/check/' + roleKey, { method: 'POST' });
  const d = await r.json();
  WIZ_VERIFY_STATE[roleKey] = d;
  if (d.ok) toast(`Verified ${d.provider} (${d.account})!`);
  else toast(d.error || 'Connection check failed', true);
  await refreshStatus();
}

async function wizInstallRclone(btn) {
  await installRclone(btn);
  renderWizard();
}

async function wizFinishAndScan() {
  closeWizard();
  switchTab('dashboard');
  await doPost('/api/scan');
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

    @app.get("/api/gdrive/mounts")
    def api_gdrive_mounts():
        return jsonify({"mounts": controller.get_gdrive_desktop_mounts(force_refresh=True)})

    @app.post("/api/gdrive/use-desktop")
    def api_gdrive_use_desktop():
        try:
            payload = request.get_json(silent=True) or {}
            return jsonify(controller.enable_gdrive_desktop(str(payload.get("mount_path", ""))))
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/auth/<provider>/start")
    def api_auth_start(provider: str):
        try:
            payload = request.get_json(silent=True) or {}
            mode = str(payload.get("mode", "auto"))
            return jsonify(controller.start_oauth(provider, mode=mode))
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

    @app.post("/api/check/<role>")
    def api_check_role(role: str):
        try:
            return jsonify(controller.check_single_connection(role))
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
        return jsonify(controller.autostart.status(force_refresh=True))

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
                "readiness": {
                    "source": {"ready": True, "reason": "Ready"},
                    "destination": {"ready": True, "reason": "Ready"},
                },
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

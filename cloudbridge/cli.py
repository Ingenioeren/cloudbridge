"""Command-line interface and built-in Web App launcher for CloudBridge."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Optional

import click

from . import __version__
from .auth import AuthError, OAuthManager
from .autostart import AutoStartManager
from .config import Config, SUPPORTED_PROVIDERS, render_config_template
from .dashboard import DashboardServer
from .engine import TransferEngine, format_bytes
from .providers import OAUTH_PROVIDERS, create_provider, list_providers
from .providers.base import ProviderError
from .service_manager import ServiceController
from .state import StateStore
from .tray import TrayController


def _default_config_path() -> str:
    """When running as standalone CloudBridge.exe, store config.yaml beside the exe (or in %LOCALAPPDATA% if read-only)."""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        try:
            probe = exe_dir / ".cloudbridge_write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return str(exe_dir / "config.yaml")
        except OSError:
            local_app = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CloudBridge"
            local_app.mkdir(parents=True, exist_ok=True)
            return str(local_app / "config.yaml")
    return "config.yaml"


def _is_port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.6):
            return True
    except OSError:
        return False


def _setup_logging(verbose: bool, log_file: Optional[Path] = None) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    if not handlers:
        handlers.append(logging.NullHandler())
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _safe_echo(message: str, *, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    if stream is not None:
        click.echo(message, err=err)


def _load_config(config_path: str) -> Config:
    cfg = Config.load(config_path)
    cfg.ensure_dirs()
    return cfg


def _launch_ui(
    config_path: str,
    host: Optional[str],
    port: Optional[int],
    no_browser: bool,
    auto_start: bool,
    no_tray: bool = False,
) -> None:
    controller = ServiceController(config_path)
    if host:
        controller.config.dashboard_host = host
    if port:
        controller.config.dashboard_port = port

    # Attach persistent file log (essential for windowed CloudBridge.exe)
    log_path = Path(controller.config.data_dir) / "cloudbridge.log"
    _setup_logging(logging.getLogger().level == logging.DEBUG, log_file=log_path)

    bind_host = controller.config.dashboard_host
    bind_port = controller.config.dashboard_port
    url = f"http://{bind_host}:{bind_port}"

    # Single-instance UX: if CloudBridge is already running on this port, open its dashboard and exit cleanly!
    if _is_port_open(bind_host, bind_port):
        _safe_echo(f"CloudBridge is already running at {url} — opening dashboard.")
        if not no_browser:
            webbrowser.open(url)
        controller.shutdown()
        return

    server = DashboardServer(controller=controller)
    url = server.start()
    _safe_echo(f"CloudBridge Control Center running at: {url}")
    _safe_echo("Configure providers, connect accounts, manage background startup, and monitor transfers in your browser.")
    _safe_echo("Press Ctrl+C (or right-click the system tray icon -> Quit) to stop cleanly.\n")

    if auto_start:
        try:
            controller.start_transfer()
            _safe_echo("Auto-started resumable migration in background.")
        except Exception as exc:
            _safe_echo(f"Auto-start skipped: {exc}", err=True)

    stop_event = threading.Event()
    tray: Optional[TrayController] = None
    if not no_tray and (getattr(sys, "frozen", False) or os.name == "nt"):
        tray = TrayController(url=url, on_quit=stop_event.set)
        tray.start()

    if not no_browser:
        webbrowser.open(url)

    def _handle_sig(_signum: int, _frame: object) -> None:
        _safe_echo("\nShutting down CloudBridge cleanly (saving active chunk offsets)...")
        stop_event.set()

    try:
        signal.signal(signal.SIGINT, _handle_sig)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_sig)
    except ValueError:
        pass

    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=0.5)
    finally:
        if tray:
            tray.stop()
        server.stop()
        controller.shutdown()


@click.group(invoke_without_command=True)
@click.version_option(__version__)
@click.option("-c", "--config", "config_path", default=_default_config_path, help="Path to config.yaml")
@click.option("-v", "--verbose", is_flag=True, help="Enable debug logging")
@click.pass_context
def cli(ctx: click.Context, config_path: str, verbose: bool) -> None:
    """CloudBridge — Universal, resumable, zero-disk-footprint cloud drive migration service.

    Run with no subcommand (`python -m cloudbridge` or double-click `CloudBridge.exe`) to launch the full Web Control Center.
    """
    _setup_logging(verbose)
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path
    if ctx.invoked_subcommand is None:
        _launch_ui(config_path, host=None, port=None, no_browser=False, auto_start=False)


@cli.command()
@click.option("--host", default=None, help="Bind host (default from config: 127.0.0.1)")
@click.option("--port", type=int, default=None, help="Bind port (default from config: 8765)")
@click.option("--no-browser", is_flag=True, help="Do not open the browser automatically")
@click.option("--auto-start", is_flag=True, help="Automatically resume/start the migration on launch")
@click.option("--no-tray", is_flag=True, help="Disable the system tray icon")
@click.pass_context
def ui(
    ctx: click.Context,
    host: Optional[str],
    port: Optional[int],
    no_browser: bool,
    auto_start: bool,
    no_tray: bool,
) -> None:
    """Launch the built-in Web Control Center (setup, OAuth, settings, service & live monitor)."""
    _launch_ui(
        ctx.obj["config_path"],
        host=host,
        port=port,
        no_browser=no_browser,
        auto_start=auto_start,
        no_tray=no_tray,
    )


@cli.command()
@click.pass_context
def setup(ctx: click.Context) -> None:
    """Interactive terminal setup wizard (alternative to the Web UI Setup tab)."""
    cfg_path = Path(ctx.obj["config_path"])
    controller = ServiceController(cfg_path)
    try:
        click.echo("=== CloudBridge Interactive Setup ===\n")
        src_prov = click.prompt(
            "Source provider",
            type=click.Choice(SUPPORTED_PROVIDERS, case_sensitive=False),
            default=controller.config.source.provider,
        ).lower()
        src_path = click.prompt("Source subfolder (leave empty for entire drive)", default=controller.config.source.path)

        dst_prov = click.prompt(
            "Destination provider",
            type=click.Choice(SUPPORTED_PROVIDERS, case_sensitive=False),
            default=controller.config.destination.provider,
        ).lower()
        dst_path = click.prompt(
            "Destination root folder/prefix (leave empty for root)", default=controller.config.destination.path
        )

        prov_updates: dict[str, dict[str, str]] = {}
        for pkey in dict.fromkeys([src_prov, dst_prov]):
            click.echo(f"\n--- Configure {pkey} ---")
            cur = controller.config.provider_config(pkey)
            if pkey == "onedrive":
                cid = click.prompt("OneDrive Application (client) ID", default=cur.get("client_id", ""))
                tenant = click.prompt("OneDrive Tenant", default=cur.get("tenant", "common"))
                prov_updates[pkey] = {"client_id": cid, "tenant": tenant}
            elif pkey == "gdrive":
                cred_file = click.prompt(
                    "Path to Google credentials.json (or leave empty to enter ID/secret manually)",
                    default=cur.get("credentials_file", "credentials.json"),
                )
                p = Path(cred_file)
                if cred_file and p.exists():
                    controller.import_google_credentials_json(p.read_text(encoding="utf-8"))
                    click.echo("Imported Google credentials.json!")
                else:
                    cid = click.prompt("Google Client ID", default=cur.get("client_id", ""))
                    csec = click.prompt("Google Client Secret", default="", hide_input=True)
                    prov_updates[pkey] = {"client_id": cid, "client_secret": csec}
            elif pkey == "dropbox":
                key = click.prompt("Dropbox App Key", default=cur.get("app_key", ""))
                sec = click.prompt("Dropbox App Secret (optional)", default="", hide_input=True)
                prov_updates[pkey] = {"app_key": key, "app_secret": sec}
            elif pkey == "box":
                cid = click.prompt("Box Client ID", default=cur.get("client_id", ""))
                csec = click.prompt("Box Client Secret", default="", hide_input=True)
                prov_updates[pkey] = {"client_id": cid, "client_secret": csec}
            elif pkey == "s3":
                ep = click.prompt("S3 Endpoint URL (blank for AWS S3)", default=cur.get("endpoint_url", ""))
                reg = click.prompt("S3 Region", default=cur.get("region", "us-east-1"))
                bkt = click.prompt("S3 Bucket", default=cur.get("bucket", ""))
                ak = click.prompt("S3 Access Key ID", default=cur.get("access_key_id", ""))
                sk = click.prompt("S3 Secret Access Key", default="", hide_input=True)
                prov_updates[pkey] = {
                    "endpoint_url": ep,
                    "region": reg,
                    "bucket": bkt,
                    "access_key_id": ak,
                    "secret_access_key": sk,
                }
            elif pkey == "webdav":
                url = click.prompt("WebDAV Base URL", default=cur.get("base_url", ""))
                user = click.prompt("WebDAV Username", default=cur.get("username", ""))
                pw = click.prompt("WebDAV Password / App Password", default="", hide_input=True)
                prov_updates[pkey] = {"base_url": url, "username": user, "password": pw}
            elif pkey == "local":
                bp = click.prompt("Local / External / NAS Base Path", default=cur.get("base_path", ""))
                prov_updates[pkey] = {"base_path": bp}

        controller.update_config(
            {
                "source": {"provider": src_prov, "path": src_path},
                "destination": {"provider": dst_prov, "path": dst_path},
                "providers": prov_updates,
            }
        )
        click.echo(f"\nSaved configuration to {cfg_path.resolve()}!")
        click.echo("Next: launch the Web Control Center (`python -m cloudbridge`) or run `auth` + `run`.")
    finally:
        controller.shutdown()


@cli.group()
def service() -> None:
    """Install, start, stop, or remove the background auto-start service (Windows)."""


@service.command("status")
@click.pass_context
def service_status(ctx: click.Context) -> None:
    """Show whether the background auto-start service is installed and running."""
    mgr = AutoStartManager(ctx.obj["config_path"])
    st = mgr.status()
    click.echo(f"Platform:  {st['platform']}")
    click.echo(f"Task Name: {st['task_name']}")
    click.echo(f"Installed: {st['installed']} ({st['state']})")
    click.echo(st["message"])


@service.command("install")
@click.option("--no-auto-start", is_flag=True, help="Launch web UI at login without immediately starting transfers")
@click.pass_context
def service_install(ctx: click.Context, no_auto_start: bool) -> None:
    """Install CloudBridge as a background auto-start service at login (no admin required)."""
    mgr = AutoStartManager(ctx.obj["config_path"])
    try:
        st = mgr.install(auto_start_transfer=not no_auto_start)
        click.echo(st["message"])
    except Exception as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


@service.command("start")
@click.pass_context
def service_start(ctx: click.Context) -> None:
    """Start the installed background service now."""
    mgr = AutoStartManager(ctx.obj["config_path"])
    try:
        st = mgr.start()
        click.echo(st["message"])
    except Exception as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


@service.command("stop")
@click.pass_context
def service_stop(ctx: click.Context) -> None:
    """Stop the running background service."""
    mgr = AutoStartManager(ctx.obj["config_path"])
    try:
        st = mgr.stop()
        click.echo(st["message"])
    except Exception as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


@service.command("uninstall")
@click.pass_context
def service_uninstall(ctx: click.Context) -> None:
    """Remove the background auto-start service (preserves local database & settings)."""
    mgr = AutoStartManager(ctx.obj["config_path"])
    try:
        st = mgr.uninstall()
        click.echo(st["message"])
    except Exception as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


@cli.command("install-rclone")
@click.pass_context
def install_rclone_cmd(ctx: click.Context) -> None:
    """Download and install the official rclone bridge engine (for Proton Drive, Jottacloud, MEGA, iCloud & 70+ hosters)."""
    controller = ServiceController(ctx.obj["config_path"])
    try:
        click.echo("Downloading official rclone engine into local data/bin/...")
        st = controller.install_rclone_engine()
        click.echo(f"Ready: {st['version']} ({st['path']})")
    except Exception as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    finally:
        controller.shutdown()


@cli.command()
def providers() -> None:
    """List all supported cloud & local storage providers."""
    click.echo("Supported CloudBridge Storage Providers (any provider can be source OR destination):\n")
    for cls in list_providers():
        resumable = "Mid-file chunk resume" if cls.supports_resumable_chunks else "Zero-disk stream PUT"
        click.echo(f"  {cls.provider_type:<10}  {cls.display_name}")
        click.echo(f"              Auth: {cls.auth_mode:<14} | Upload: {resumable}")
        click.echo(f"              {cls.description}\n")


@cli.command()
@click.option(
    "--source",
    type=click.Choice(SUPPORTED_PROVIDERS, case_sensitive=False),
    default="onedrive",
    show_default=True,
    help="Source drive provider",
)
@click.option(
    "--dest",
    type=click.Choice(SUPPORTED_PROVIDERS, case_sensitive=False),
    default="gdrive",
    show_default=True,
    help="Destination drive provider",
)
@click.option("--force", is_flag=True, help="Overwrite existing config.yaml")
@click.pass_context
def init(ctx: click.Context, source: str, dest: str, force: bool) -> None:
    """Generate a starter config.yaml for any source -> destination provider pair."""
    cfg_path = Path(ctx.obj["config_path"])
    if cfg_path.exists() and not force:
        click.echo(f"Config already exists at {cfg_path.resolve()} (use --force to overwrite).")
    else:
        cfg_path.write_text(render_config_template(source.lower(), dest.lower()), encoding="utf-8")
        click.echo(f"Created {cfg_path.resolve()} ({source} -> {dest})")

    cfg = _load_config(str(cfg_path))
    click.echo(f"Data directory ready: {Path(cfg.data_dir).resolve()}")
    click.echo("\nTip: Run `python -m cloudbridge` to configure accounts, test connections, and start migrating visually!")


@cli.command()
@click.argument("provider", type=click.Choice(OAUTH_PROVIDERS, case_sensitive=False))
@click.option("--no-browser", is_flag=True, help="Print login URL instead of opening browser automatically")
@click.option("--read-write", is_flag=True, help="Request read/write scope for OneDrive (needed when OneDrive is destination)")
@click.pass_context
def auth(ctx: click.Context, provider: str, no_browser: bool, read_write: bool) -> None:
    """Authenticate an OAuth2 cloud provider (onedrive, gdrive, dropbox, box)."""
    prov_key = provider.lower()
    cfg = _load_config(ctx.obj["config_path"])
    mgr = OAuthManager(cfg)
    state = StateStore(cfg.state_db_path)

    def on_prompt(code: str, uri: str, message: str) -> None:
        click.echo("\n" + "=" * 60)
        click.echo(message)
        click.echo(f"  URL:  {uri}")
        click.echo(f"  Code: {code}")
        click.echo("=" * 60 + "\nWaiting for sign-in...")

    def on_url(url: str) -> None:
        click.echo(f"\nOpen this URL to authorize {prov_key}:")
        click.echo(f"  {url}\n")

    async def _run() -> None:
        p = None
        try:
            if prov_key == "onedrive":
                await mgr.login_onedrive(on_prompt, read_write=True if read_write else None)
            elif prov_key == "gdrive":
                await mgr.login_gdrive(on_url, open_browser=not no_browser)
            elif prov_key == "dropbox":
                await mgr.login_dropbox(on_url, open_browser=not no_browser)
            elif prov_key == "box":
                await mgr.login_box(on_url, open_browser=not no_browser)
            elif prov_key == "pcloud":
                await mgr.login_pcloud(on_url, open_browser=not no_browser)

            p = create_provider(prov_key, config=cfg, auth=mgr, state=state)
            info = await p.check_connection()
            used = format_bytes(info.get("used_bytes", 0))
            tot = format_bytes(info["total_bytes"]) if info.get("total_bytes") else "Unlimited/Unknown"
            click.echo(f"\nConnected to {info['provider']} ({info['account']})! Used: {used} / {tot}")
        finally:
            if p:
                await p.close()
            await mgr.close()
            state.close()

    try:
        asyncio.run(_run())
    except (AuthError, ProviderError) as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


@cli.command()
@click.pass_context
def check(ctx: click.Context) -> None:
    """Verify connectivity and credentials for both configured source and destination providers."""
    cfg = _load_config(ctx.obj["config_path"])
    state = StateStore(cfg.state_db_path)
    mgr = OAuthManager(cfg)
    src = create_provider(cfg.source.provider, config=cfg, auth=mgr, state=state)
    dst = create_provider(cfg.destination.provider, config=cfg, auth=mgr, state=state)

    async def _run() -> None:
        try:
            for role, prov in (("Source", src), ("Destination", dst)):
                try:
                    info = await prov.check_connection()
                    used = format_bytes(info.get("used_bytes", 0))
                    tot = format_bytes(info["total_bytes"]) if info.get("total_bytes") else "Unlimited/N/A"
                    click.echo(f"[OK]   {role:<11}: {info['provider']} ({info['account']}) — Used: {used} / {tot}")
                except Exception as exc:
                    click.echo(f"[FAIL] {role:<11}: {prov.display_name} — {exc}", err=True)
        finally:
            await src.close()
            await dst.close()
            await mgr.close()
            state.close()

    asyncio.run(_run())


@cli.command()
@click.option("--full", is_flag=True, help="Reset scan cursor and perform a full rescan of the source provider")
@click.pass_context
def scan(ctx: click.Context, full: bool) -> None:
    """Discover all source files and save inventory to local SQLite (downloads zero file content)."""
    cfg = _load_config(ctx.obj["config_path"])
    state = StateStore(cfg.state_db_path)
    mgr = OAuthManager(cfg)
    src = create_provider(cfg.source.provider, config=cfg, auth=mgr, state=state)
    dst = create_provider(cfg.destination.provider, config=cfg, auth=mgr, state=state)
    engine = TransferEngine(cfg, state, src, dst)

    async def _run() -> None:
        try:
            stats = await engine.scan_only(full_rescan=full)
            summary = state.get_summary()
            click.echo(
                f"\nScan finished on {src.display_name} ({stats.pages_fetched} pages, {stats.folders_seen} folders):\n"
                f"  New files queued:  {stats.files_added}\n"
                f"  Updated files:     {stats.files_updated}\n"
                f"  Unchanged:         {stats.files_unchanged}\n"
                f"  Skipped:           {stats.files_skipped}\n"
                f"  Total tracked:     {summary['total_files']} files ({format_bytes(summary['total_bytes'])})\n"
                f"  Already migrated:  {summary['counts']['completed']} files ({format_bytes(summary['transferred_bytes'])})\n"
                f"  Remaining:         {format_bytes(summary['remaining_bytes'])}"
            )
        finally:
            await src.close()
            await dst.close()
            await mgr.close()
            state.close()

    try:
        asyncio.run(_run())
    except (AuthError, ProviderError) as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


@cli.command()
@click.option("--skip-scan", is_flag=True, help="Skip initial incremental scan and resume transferring immediately")
@click.option("--watch", is_flag=True, help="Stay alive after finishing (useful for background service + dashboard)")
@click.option("--no-web", is_flag=True, help="Disable the local web dashboard")
@click.option("--open-dashboard", is_flag=True, help="Open the live dashboard in your default browser")
@click.option("--max-mbps", type=float, default=None, help="Override bandwidth cap in Mbps (e.g. 50)")
@click.option("--concurrency", type=int, default=None, help="Override number of parallel file streams")
@click.pass_context
def run(
    ctx: click.Context,
    skip_scan: bool,
    watch: bool,
    no_web: bool,
    open_dashboard: bool,
    max_mbps: Optional[float],
    concurrency: Optional[int],
) -> None:
    """Start (or resume) the zero-disk streaming transfer from source -> destination."""
    cfg = _load_config(ctx.obj["config_path"])
    if max_mbps is not None:
        cfg.max_bandwidth_mbps = max_mbps
    if concurrency is not None:
        cfg.concurrency = max(1, concurrency)

    state = StateStore(cfg.state_db_path)
    mgr = OAuthManager(cfg)
    src = create_provider(cfg.source.provider, config=cfg, auth=mgr, state=state)
    dst = create_provider(cfg.destination.provider, config=cfg, auth=mgr, state=state)
    engine = TransferEngine(cfg, state, src, dst)

    click.echo(f"Route: {src.display_name} -> {dst.display_name}")

    dashboard: Optional[DashboardServer] = None
    if cfg.dashboard_enabled and not no_web:
        dashboard = DashboardServer(state, cfg, engine)
        url = dashboard.start()
        click.echo(f"Live dashboard running at: {url}")
        if open_dashboard:
            webbrowser.open(url)

    def _handle_signal(signum: int, _frame: object) -> None:
        click.echo("\nStopping cleanly after checkpointing active chunks (Ctrl+C again to force)...")
        engine.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    async def _run() -> None:
        try:
            await engine.run(skip_initial_scan=skip_scan, watch_mode=watch)
        finally:
            if dashboard:
                dashboard.stop()
            await src.close()
            await dst.close()
            await mgr.close()
            state.close()

    try:
        asyncio.run(_run())
    except (AuthError, ProviderError) as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


@cli.command()
@click.pass_context
def status(ctx: click.Context) -> None:
    """Show current migration progress from the local SQLite database."""
    cfg = _load_config(ctx.obj["config_path"])
    state = StateStore(cfg.state_db_path)
    try:
        s = state.get_summary()
        active = state.get_active_files()
        failed = state.get_failed_files(limit=10)
        route = f"{s.get('source_provider') or cfg.source.provider} -> {s.get('dest_provider') or cfg.destination.provider}"
        click.echo(f"Route:       {route}")
        click.echo(f"State:       {s['engine_state']} — {s['status_message']}")
        click.echo(
            f"Progress:    {s['percent_bytes']:.2f}% "
            f"({format_bytes(s['transferred_bytes'])} / {format_bytes(s['total_bytes'])})"
        )
        click.echo(
            f"Files:       {s['counts']['completed']} completed, {s['counts']['in_progress']} active, "
            f"{s['counts']['pending']} pending, {s['counts']['failed']} failed, {s['counts']['skipped']} skipped"
        )
        click.echo(f"Speed (60s): {format_bytes(s['speed_bps'])}/s")
        cap = f"{cfg.daily_upload_limit_gb:.0f} GB safety cap" if cfg.daily_upload_limit_gb > 0 else "no cap"
        click.echo(f"24h Volume:  {format_bytes(s['bytes_last_24h'])} ({cap})")
        if active:
            click.echo("\nActive transfers:")
            for f in active:
                pct = (f["bytes_uploaded"] / f["size"] * 100.0) if f["size"] > 0 else 100.0
                click.echo(
                    f"  - {f['path']} ({format_bytes(f['bytes_uploaded'])} / {format_bytes(f['size'])}, {pct:.1f}%)"
                )
        if failed:
            click.echo("\nRecent failed files (run 'python -m cloudbridge retry-failed' to retry):")
            for f in failed:
                click.echo(f"  - {f['path']}: {f['last_error']}")
    finally:
        state.close()


@cli.command("retry-failed")
@click.pass_context
def retry_failed(ctx: click.Context) -> None:
    """Reset failed files back to pending so they will be retried on next run."""
    cfg = _load_config(ctx.obj["config_path"])
    state = StateStore(cfg.state_db_path)
    try:
        count = state.requeue_failed()
        click.echo(f"Re-queued {count} failed file(s).")
    finally:
        state.close()


@cli.command()
@click.pass_context
def verify(ctx: click.Context) -> None:
    """Print a final migration audit report (completed vs skipped vs failed)."""
    cfg = _load_config(ctx.obj["config_path"])
    state = StateStore(cfg.state_db_path)
    try:
        s = state.get_summary()
        skipped = state.get_skipped_files(limit=100)
        failed = state.get_failed_files(limit=100)
        click.echo("=== CloudBridge Migration Audit ===")
        click.echo(f"Route:               {s.get('source_provider') or cfg.source.provider} -> {s.get('dest_provider') or cfg.destination.provider}")
        click.echo(f"Total tracked files: {s['total_files']} ({format_bytes(s['total_bytes'])})")
        click.echo(f"Completed:           {s['counts']['completed']}")
        click.echo(f"Pending / Active:    {s['counts']['pending'] + s['counts']['in_progress']}")
        click.echo(f"Failed:              {s['counts']['failed']}")
        click.echo(f"Skipped:             {s['counts']['skipped']}")
        if skipped:
            click.echo("\nSkipped items (patterns or cloud-native packages):")
            for f in skipped[:30]:
                click.echo(f"  - {f['path']} ({f['last_error']})")
            if len(skipped) > 30:
                click.echo(f"  ... and {len(skipped) - 30} more")
        if failed:
            click.echo("\nFailed items:")
            for f in failed[:30]:
                click.echo(f"  - {f['path']}: {f['last_error']}")
    finally:
        state.close()


def main() -> None:
    cli()

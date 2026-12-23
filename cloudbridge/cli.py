"""Command-line interface for CloudBridge (Universal Any-to-Any Cloud Drive Migration)."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
import webbrowser
from pathlib import Path
from typing import Optional

import click

from . import __version__
from .auth import AuthError, OAuthManager
from .config import Config, SUPPORTED_PROVIDERS, render_config_template
from .dashboard import DashboardServer
from .engine import TransferEngine, format_bytes
from .providers import OAUTH_PROVIDERS, create_provider, list_providers
from .providers.base import ProviderError
from .state import StateStore


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _load_config(config_path: str) -> Config:
    cfg = Config.load(config_path)
    cfg.ensure_dirs()
    return cfg


@click.group()
@click.version_option(__version__)
@click.option("-c", "--config", "config_path", default="config.yaml", show_default=True, help="Path to config.yaml")
@click.option("-v", "--verbose", is_flag=True, help="Enable debug logging")
@click.pass_context
def cli(ctx: click.Context, config_path: str, verbose: bool) -> None:
    """CloudBridge — Universal, resumable, zero-disk-footprint cloud drive migration service."""
    _setup_logging(verbose)
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path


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
    click.echo("\nNext steps:")
    click.echo(f"  1. Fill in credentials for '{source}' and '{dest}' in config.yaml (see README.md).")
    if source in OAUTH_PROVIDERS:
        click.echo(f"  2. Run: python -m cloudbridge auth {source}")
    if dest in OAUTH_PROVIDERS and dest != source:
        click.echo(f"  3. Run: python -m cloudbridge auth {dest}")
    click.echo("  4. Run: python -m cloudbridge check     (verify both connections)")
    click.echo("  5. Run: python -m cloudbridge scan      (preview total files & GB)")
    click.echo("  6. Run: python -m cloudbridge run --open-dashboard")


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

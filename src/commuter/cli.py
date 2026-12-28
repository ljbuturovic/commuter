#!/usr/bin/env python3
from __future__ import annotations

import copy
import subprocess
import shlex
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import click
from rich.console import Console
from rich.table import Table
from rich import box

from . import bundle as bundle_mod
from . import config as config_mod
from . import git_utils
from . import lineage as lineage_mod
from . import pathmap
from .backends.claude_code import ClaudeCodeBackend
from .backends.codex import CodexBackend

console = Console()
err_console = Console(stderr=True)

BACKEND = ClaudeCodeBackend()


def _backend(agent: str | None):
    """Claude stays the default instance. Codex is only built when asked for."""
    if agent == "codex":
        return CodexBackend()
    return BACKEND


def _bundle_agent(bundle: dict) -> str:
    return "codex" if bundle.get("backend") == CodexBackend.name else "claude"


# ---------------------------------------------------------------------------
# Root group
# ---------------------------------------------------------------------------

@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(package_name="commuter")
def cli():
    """Portable AI coding session transfer between machines."""


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

@cli.command("list")
@click.option(
    "--agent",
    type=click.Choice(["claude", "codex"]),
    default="claude",
    show_default=True,
    help="Which tool's sessions to list.",
)
def cmd_list(agent):
    """List sessions on this machine. Claude Code unless --agent codex."""
    sessions = _backend(agent).discover()

    if not sessions:
        if agent == "codex":
            console.print("[yellow]No Codex sessions found.[/yellow]")
        else:
            console.print("[yellow]No sessions found.[/yellow]")
        return

    table = Table(box=box.SIMPLE_HEAD, show_edge=False)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("PROJECT", style="", max_width=40)
    table.add_column("LAST ACTIVE", style="green", no_wrap=True)
    table.add_column("MSGS", justify="right", style="dim")
    table.add_column("SUMMARY / FIRST PROMPT", style="dim")

    now = datetime.now(timezone.utc)

    for s in sessions:
        short_id = s.session_id[:7]
        proj = _shorten_path(s.project_dir)
        age = _relative_time(s.last_activity, now) if s.last_activity else "unknown"
        msgs = str(s.message_count)
        summary = s.summary or s.first_prompt or ""
        if len(summary) > 60:
            summary = summary[:57] + "..."
        table.add_row(short_id, proj, age, msgs, summary)

    console.print(table)


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

@cli.command("export")
@click.argument("session_id", required=False)
@click.option("-o", "--output", required=True, type=click.Path(), help="Output bundle file path")
@click.option("--latest", is_flag=True, help="Export the most recently active session")
@click.option(
    "--from-cwd",
    "from_cwd",
    is_flag=True,
    help="Export the session for the current directory (as `push`/`to` select it)",
)
@click.option("--compress", is_flag=True, help="Gzip compress the output bundle")
@click.option(
    "--agent",
    type=click.Choice(["claude", "codex"]),
    default="claude",
    show_default=True,
    help="Which tool's session to export.",
)
@click.option("-v", "--verbose", is_flag=True)
def cmd_export(session_id, output, latest, from_cwd, compress, agent, verbose):
    """Export a session to a portable bundle file."""
    backend = _backend(agent)
    if from_cwd:
        # Select the current directory's session the same way `push`/`to` do —
        # by physical project dir. This is what `commuter from <host>` runs on
        # the remote to pick the right session before copying it back.
        if session_id or latest:
            err_console.print("[red]✗ --from-cwd cannot be combined with SESSION_ID or --latest[/red]")
            sys.exit(1)
        cwd = str(Path.cwd())
        info = _select_session_for_cwd(cwd, backend)
        if not info:
            err_console.print(f"[red]✗ {_missing_session_text(cwd, agent)}[/red]")
            sys.exit(1)
        session_id = info.session_id
        if verbose:
            console.print(f"  Using session for {cwd}: {session_id[:7]}")
        bndl = _create_bundle_for_cwd(cwd, info, backend)
        git_snapshot = bndl.get("git_snapshot", {})
    else:
        if not session_id and not latest:
            # Default to latest
            latest = True

        if latest:
            info = backend.latest_session()
            if not info:
                err_console.print("[red]No sessions found.[/red]")
                sys.exit(1)
            session_id = info.session_id
            if verbose:
                console.print(f"  Using latest session: {session_id[:7]}")

        console.print(f"  Exporting session [cyan]{session_id[:7]}[/cyan]...")

        try:
            data = backend.export_session(session_id)
        except ValueError as e:
            err_console.print(f"[red]✗ {e}[/red]")
            sys.exit(1)

        conversation = data["conversation"]
        lineage_hash = lineage_mod.compute(conversation)
        git_snapshot = git_utils.get_snapshot(data["project_dir"])

        bndl = bundle_mod.create(
            backend=backend.name,
            session_id=data["session_id"],
            project_dir=data["project_dir"],
            conversation=conversation,
            config=data["config"],
            git_snapshot=git_snapshot,
            lineage_hash=lineage_hash,
            backend_version=data.get("backend_version"),
            message_count=data.get("message_count"),
        )

    output_path = Path(output)
    bundle_mod.write(bndl, output_path, compress=compress)

    msg_count = bndl["session"]["message_count"]
    size_kb = output_path.stat().st_size // 1024
    console.print(f"  [green]✓[/green] Exported session [cyan]{session_id[:7]}[/cyan] ({msg_count} messages, {size_kb}KB)")

    if git_snapshot.get("branch"):
        dirty = git_snapshot.get("dirty_files", [])
        dirty_note = f" ({len(dirty)} dirty files)" if dirty else ""
        console.print(
            f"  [green]✓[/green] Git snapshot: branch [bold]{git_snapshot['branch']}[/bold]"
            f" @ {git_snapshot['commit'][:7] if git_snapshot.get('commit') else 'unknown'}"
            + dirty_note
        )

    console.print(f"  [green]✓[/green] Saved to [bold]{output_path.resolve()}[/bold]")


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------

@cli.command("import")
@click.argument("bundle_file", type=click.Path(exists=True))
@click.option("--project-dir", type=click.Path(), help="Override local project directory")
@click.option("--replace", is_flag=True, help="Force replace existing session without prompting")
@click.option("--no-launch", is_flag=True, help="Import but do not launch Claude Code")
@click.option("--dry-run", is_flag=True, help="Show what would happen without making changes")
@click.option(
    "--agent",
    type=click.Choice(["claude", "codex"]),
    default=None,
    help="Require this tool. Omit to follow the bundle. An old commuter rejects --agent.",
)
@click.option("-v", "--verbose", is_flag=True)
def cmd_import(bundle_file, project_dir, replace, no_launch, dry_run, agent, verbose):
    """Import a session bundle and resume it in Claude Code."""
    if dry_run:
        console.print("  [yellow]Dry run — no changes will be made.[/yellow]")

    # Load and validate bundle
    try:
        bndl = bundle_mod.read(bundle_file)
    except Exception as e:
        err_console.print(f"[red]✗ Could not read bundle: {e}[/red]")
        sys.exit(1)

    errors = bundle_mod.validate(bndl)
    if errors:
        for e in errors:
            err_console.print(f"[red]✗ {e}[/red]")
        sys.exit(1)

    session = bndl["session"]
    bundle_agent = _bundle_agent(bndl)
    if agent and agent != bundle_agent:
        err_console.print(
            f"[red]✗ Bundle is a {bundle_agent} session, not {agent}.[/red]"
        )
        sys.exit(1)
    backend = _backend(bundle_agent)
    src_project_dir = session["project_dir"]

    # Resolve local project directory
    if not project_dir:
        project_dir = _resolve_project_dir(src_project_dir)

    if not project_dir:
        err_console.print(f"[red]✗ Project path {src_project_dir} not found[/red]")
        err_console.print("[red]✗ No path mapping matched[/red]")
        err_console.print(
            f"  Specify local project directory:\n"
            f"    commuter import {bundle_file} --project-dir /path/to/project"
        )
        sys.exit(1)

    if not Path(project_dir).exists():
        err_console.print(f"[red]✗ Project directory not found: {project_dir}[/red]")
        sys.exit(1)

    mapped = pathmap.translate(src_project_dir)
    if mapped != src_project_dir:
        console.print(f"  [green]✓[/green] Detected project: {src_project_dir}")
        console.print(f"  [green]✓[/green] Mapped to local path: {project_dir}")
    else:
        console.print(f"  [green]✓[/green] Detected project: {project_dir}")

    # Git state check
    git_snapshot = bndl.get("git_snapshot", {})
    if git_snapshot.get("branch"):
        current_git = git_utils.get_snapshot(project_dir)
        matches, warnings = git_utils.compare(current_git, git_snapshot)
        if matches:
            console.print(
                f"  [green]✓[/green] Git check: branch [bold]{git_snapshot['branch']}[/bold]"
                f" @ {git_snapshot['commit'][:7] if git_snapshot.get('commit') else 'unknown'} ✓ (matches export)"
            )
        else:
            console.print(f"  [yellow]⚠[/yellow] WARNING: Git state differs from export")
            for w in warnings:
                console.print(f"    {w}")
            if not replace and not dry_run:
                if not click.confirm("  Continue anyway? Claude will have context from a different state.", default=False):
                    sys.exit(0)

    # Check dirty files from export
    dirty = git_snapshot.get("dirty_files", [])
    if dirty:
        console.print(
            f"  [yellow]⚠[/yellow] {len(dirty)} dirty file(s) in export not present locally"
            " — did you commit before leaving?"
        )
        for f in dirty:
            console.print(f"    - {f}")

    # Check for existing local session
    imported_conv = session.get("conversation", [])
    session_id = session["id"]

    existing = None if bundle_agent == "codex" else _find_existing_session(project_dir, session_id)

    if existing and existing.session_id != session_id:
        # Different session exists for this project
        local_conv = _load_local_conversation(existing)
        if local_conv and lineage_mod.is_continuation(local_conv, imported_conv):
            console.print(
                f"  [green]✓[/green] Session continuity: imported session is a continuation of local session {existing.session_id[:7]}"
            )
            local_count = sum(1 for e in local_conv if e.get("type") in ("user", "assistant"))
            imp_count = session.get("message_count", len(imported_conv))
            console.print(f"    Local: {local_count} messages")
            console.print(f"    Imported: {imp_count} messages (last active {_relative_time(session.get('last_activity'))})")
            console.print(f"  [green]✓[/green] Replacing local session with imported version")
        else:
            # Diverged
            console.print(
                f"  [yellow]⚠[/yellow] A different session already exists for this project "
                f"(last active {_relative_time(existing.last_activity)})"
            )
            console.print("    Local session has divergent conversation history — this is not a continuation.")
            if not replace and not dry_run:
                if not click.confirm("  Overwrite local session with imported one?", default=False):
                    sys.exit(0)

    console.print(f"  [green]✓[/green] Restored conversation ({session.get('message_count', len(imported_conv))} messages)")

    cfg = session.get("config", {})
    if cfg:
        parts = []
        if "settings_json" in cfg:
            parts.append(".claude/settings.json")
        if "claude_md" in cfg:
            parts.append("CLAUDE.md")
        if "commands" in cfg:
            parts.append(".claude/commands/")
        if parts:
            console.print(f"  [green]✓[/green] Restored project config ({', '.join(parts)})")

    # Write session to disk
    try:
        written_id = backend.import_session(bndl, project_dir, dry_run=dry_run)
    except Exception as e:
        err_console.print(f"[red]✗ Import failed: {e}[/red]")
        sys.exit(1)

    if no_launch or dry_run:
        if dry_run:
            if backend.name == "codex":
                console.print(f"  [dim]Would launch: codex resume {written_id}[/dim]")
            else:
                console.print(f"  [dim]Would launch: claude --resume {written_id}[/dim]")
        return

    console.print()
    if backend.name == "codex":
        console.print("  Launching Codex with restored session...")
    else:
        console.print("  Launching Claude Code with restored session...")
    backend.launch(written_id, project_dir)


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

@cli.group("config")
def cmd_config():
    """Manage commuter configuration."""


@cmd_config.command("set")
@click.argument("key")
@click.argument("value", nargs=-1, required=True)
def config_set(key, value):
    """Set a configuration value.

    \b
    Keys:
      path-map <from> <to>    Add a path mapping between machines
      transfer-dir <path>     Set the shared transfer directory
    """
    if key == "path-map":
        if len(value) != 2:
            err_console.print("[red]✗ path-map requires exactly two arguments: <from> <to>[/red]")
            sys.exit(1)
        config_mod.add_path_map(value[0], value[1])
        console.print(f"  [green]✓[/green] Path map added: {value[0]} → {value[1]}")
    elif key == "transfer-dir":
        if len(value) != 1:
            err_console.print("[red]✗ transfer-dir requires exactly one argument[/red]")
            sys.exit(1)
        config_mod.set_transfer_dir(value[0])
        console.print(f"  [green]✓[/green] Transfer directory set: {value[0]}")
    else:
        err_console.print(f"[red]✗ Unknown config key: {key!r}[/red]")
        err_console.print("  Valid keys: path-map, transfer-dir")
        sys.exit(1)


@cmd_config.command("show")
def config_show():
    """Show current configuration."""
    maps = config_mod.get_path_maps()
    transfer_dir = config_mod.get_transfer_dir()

    if maps:
        console.print("[bold]Path maps:[/bold]")
        for from_path, to_path in maps:
            console.print(f"  {from_path} → {to_path}")
    else:
        console.print("[dim]No path maps configured.[/dim]")

    if transfer_dir:
        console.print(f"[bold]Transfer directory:[/bold] {transfer_dir}")
    else:
        console.print("[dim]No transfer directory configured.[/dim]")


# ---------------------------------------------------------------------------
# push / pull (stretch goal)
# ---------------------------------------------------------------------------

@cli.command("push")
@click.option(
    "--agent",
    type=click.Choice(["claude", "codex"]),
    default="claude",
    show_default=True,
    help="Which tool's session to push.",
)
@click.option("-v", "--verbose", is_flag=True)
def cmd_push(agent, verbose):
    """Export the current directory's session to the configured transfer directory."""
    transfer_dir = config_mod.get_transfer_dir()
    if not transfer_dir:
        err_console.print("[red]✗ No transfer directory configured.[/red]")
        err_console.print("  Run: commuter config set transfer-dir ~/Dropbox/.commuter/")
        sys.exit(1)

    cwd = str(Path.cwd())
    backend = _backend(agent)
    info = _select_session_for_cwd(cwd, backend)

    if not info:
        err_console.print(f"[red]✗ {_missing_session_text(cwd, agent)}[/red]")
        err_console.print("  Run [bold]commuter list[/bold] to see all sessions.")
        sys.exit(1)

    pending_dir = transfer_dir / "pending"
    pending_dir.mkdir(parents=True, exist_ok=True)

    output_path = pending_dir / f"{info.session_id}.json"

    bndl = _create_bundle_for_cwd(cwd, info, backend)
    bundle_mod.write(bndl, output_path)

    msg_count = bndl["session"]["message_count"]
    size_kb = output_path.stat().st_size // 1024
    console.print(
        f"  [green]✓[/green] Pushed session [cyan]{info.session_id[:7]}[/cyan]"
        f" ({msg_count} messages, {size_kb}KB) → {output_path}"
    )


@cli.command("pull")
@click.option("--dry-run", is_flag=True, help="Show what would happen without making changes")
@click.option(
    "--agent",
    type=click.Choice(["claude", "codex"]),
    default=None,
    help="Only import bundles for this tool. Omit to import every pending bundle.",
)
@click.option("-v", "--verbose", is_flag=True)
def cmd_pull(dry_run, agent, verbose):
    """Import all pending sessions from the configured transfer directory."""
    transfer_dir = config_mod.get_transfer_dir()
    if not transfer_dir:
        err_console.print("[red]✗ No transfer directory configured.[/red]")
        err_console.print("  Run: commuter config set transfer-dir ~/Dropbox/.commuter/")
        sys.exit(1)

    pending_dir = transfer_dir / "pending"
    if not pending_dir.exists() or not list(pending_dir.glob("*.json")):
        err_console.print(f"[yellow]No pending sessions in {pending_dir}[/yellow]")
        return

    bundles = sorted(pending_dir.glob("*.json"), key=lambda p: p.stat().st_mtime)
    ctx = click.get_current_context()
    history_dir = transfer_dir / "history"
    imported_dirs: list[str] = []

    for bundle_file in bundles:
        if verbose or len(bundles) > 1:
            console.rule(f"[dim]{bundle_file.stem[:7]}[/dim]")

        # Peek at the bundle to get the project dir for the final summary
        bndl = None
        try:
            bndl = bundle_mod.read(str(bundle_file))
            src_dir = bndl["session"]["project_dir"]
            local_dir = _resolve_project_dir(src_dir) or src_dir
        except Exception:
            local_dir = str(bundle_file.stem)

        if agent and bndl is not None and _bundle_agent(bndl) != agent:
            continue

        ctx.invoke(
            cmd_import,
            bundle_file=str(bundle_file),
            project_dir=None,
            replace=True,
            no_launch=True,
            dry_run=dry_run,
            agent=None,
            verbose=verbose,
        )

        if not dry_run:
            history_dir.mkdir(parents=True, exist_ok=True)
            bundle_file.rename(history_dir / bundle_file.name)

        if bndl is not None and _bundle_agent(bndl) == "codex":
            imported_dirs.append(
                f"cd {local_dir} && codex resume {bndl['session']['id']}"
            )
        else:
            imported_dirs.append(f"cd {local_dir} && claude --continue")

    if imported_dirs:
        console.print()
        n = len(imported_dirs)
        console.print(f"  [green]✓[/green] Imported {n} session(s). To resume:")
        for hint in imported_dirs:
            console.print(f"    {hint}")


# ---------------------------------------------------------------------------
# to / from — direct ssh/scp transport, no shared transfer directory
# ---------------------------------------------------------------------------

@cli.command("to")
@click.argument("hostname")
@click.option(
    "--project-dir",
    type=click.Path(),
    help="Remote project directory override",
)
@click.option(
    "--agent",
    type=click.Choice(["claude", "codex"]),
    default="claude",
    show_default=True,
    help="Which tool's session to send.",
)
@click.option("-v", "--verbose", is_flag=True)
def cmd_to(hostname, project_dir, agent, verbose):
    """Send the current directory's session TO HOSTNAME over ssh/scp.

    No shared transfer directory (Dropbox) is involved. HOSTNAME is anything ssh
    understands (an alias from ~/.ssh/config, user@host, etc.); passwordless ssh
    must already be set up, and commuter must be installed on HOSTNAME.

    Afterwards, on HOSTNAME:  cd <project> && claude --continue
    """
    cwd = str(Path.cwd())
    backend = _backend(agent)
    info = _select_session_for_cwd(cwd, backend)
    if not info:
        err_console.print(f"[red]✗ {_missing_session_text(cwd, agent)}[/red]")
        err_console.print("  Run [bold]commuter list[/bold] to see all sessions.")
        sys.exit(1)

    bndl = _create_bundle_for_cwd(cwd, info, backend)
    remote_path = f"/tmp/commuter-{info.session_id}.json"

    with tempfile.NamedTemporaryFile(
        suffix=".json",
        prefix="commuter-",
        delete=False,
    ) as tmp:
        local_bundle = Path(tmp.name)

    size_kb = 0
    try:
        bundle_mod.write(bndl, local_bundle)
        size_kb = local_bundle.stat().st_size // 1024

        if verbose:
            console.print(f"  Session: [cyan]{info.session_id[:7]}[/cyan]")
            console.print(f"  Local:   {local_bundle}")
            console.print(f"  Remote:  {hostname}:{remote_path}")

        copy = subprocess.run(
            ["scp", "-q", str(local_bundle), f"{hostname}:{remote_path}"],
            stdin=subprocess.DEVNULL,
        )
        if copy.returncode == 255:
            err_console.print(f"[red]✗ Could not connect to {hostname} over ssh.[/red]")
            err_console.print("  Check the hostname and that passwordless ssh is set up.")
            sys.exit(1)
        if copy.returncode != 0:
            err_console.print(
                f"[red]✗ Failed to copy bundle to {hostname} "
                f"(scp exit {copy.returncode}).[/red]"
            )
            sys.exit(1)

        remote_import_cmd = [
            "commuter",
            "import",
            remote_path,
            "--replace",
            "--no-launch",
        ]
        if project_dir:
            remote_import_cmd.extend(["--project-dir", project_dir])
        # Only the non-default agent is sent. An old remote then rejects the
        # flag instead of importing a Codex bundle into Claude's store.
        # The default command line stays exactly `commuter import ... --no-launch`.
        if agent != "claude":
            remote_import_cmd.extend(["--agent", agent])
        if verbose:
            remote_import_cmd.append("--verbose")

        remote_cmd = [
            "ssh",
            hostname,
            f'PATH="$HOME/.local/bin:$PATH" {shlex.join(remote_import_cmd)}',
        ]

        imported = subprocess.run(remote_cmd, stdin=subprocess.DEVNULL)
        if imported.returncode == 255:
            err_console.print(f"[red]✗ Could not connect to {hostname} over ssh.[/red]")
            err_console.print("  Check the hostname and that passwordless ssh is set up.")
            sys.exit(1)
        if imported.returncode != 0:
            err_console.print(
                f"[red]✗ Remote import failed on {hostname} (ssh exit {imported.returncode}).[/red]"
            )
            err_console.print(
                "  Ensure commuter is installed on the remote host, visible to "
                "non-interactive ssh, and the project path resolves there."
            )
            sys.exit(1)
    finally:
        local_bundle.unlink(missing_ok=True)

    msg_count = bndl["session"]["message_count"]
    console.print(
        f"  [green]✓[/green] Sent session [cyan]{info.session_id[:7]}[/cyan]"
        f" ({msg_count} messages, {size_kb}KB) → {hostname}"
    )
    console.print(f"  Resume on {hostname}:")
    resume_dir = project_dir or cwd
    if agent == "codex":
        console.print(f"    cd {resume_dir} && codex resume {info.session_id}")
    elif project_dir:
        console.print(f"    cd {project_dir} && claude --continue")
    else:
        console.print(f"    cd {cwd} && claude --continue")
        console.print("    Use the mapped path shown above if the remote project path differs.")


# Backward-compatible hidden alias: `commuter host` == `commuter to`.
_cmd_host = copy.copy(cmd_to)
_cmd_host.name = "host"
_cmd_host.hidden = True
cli.add_command(_cmd_host)


@cli.command("from")
@click.argument("hostname")
@click.option(
    "--project-dir",
    type=click.Path(),
    help="Remote project directory (defaults to the current directory's path)",
)
@click.option(
    "--agent",
    type=click.Choice(["claude", "codex"]),
    default="claude",
    show_default=True,
    help="Which tool's session to pull. Codex: codex resume <id> afterwards.",
)
@click.option("-v", "--verbose", is_flag=True)
def cmd_from(hostname, project_dir, agent, verbose):
    """Pull the current project's session FROM HOSTNAME over ssh/scp.

    The mirror of `commuter to`: it asks HOSTNAME to export the session for this
    project, copies the bundle back, and imports it here so `claude --continue`
    resumes it locally. HOSTNAME must have commuter installed and the project at
    the same path (or pass --project-dir with the remote path). Run this from the
    local project directory.

    Afterwards, here:  claude --continue
    """
    cwd = str(Path.cwd())
    remote_dir = project_dir or cwd
    token = uuid.uuid4().hex[:12]
    remote_bundle = f"/tmp/commuter-from-{token}.json"

    if verbose:
        console.print(f"  Remote:  {hostname}:{remote_dir}")

    # 1. Ask the remote to export the session for the project directory. The
    #    selection (most-recent session for that dir) runs THERE, so we cd into
    #    the project on the remote and let `export --from-cwd` pick it.
    export_cmd = ["commuter", "export", "--from-cwd", "-o", remote_bundle]
    # Absent for Claude, so the remote argv stays what older commuters expect.
    if agent != "claude":
        export_cmd.extend(["--agent", agent])
    if verbose:
        export_cmd.append("--verbose")
    remote_export = shlex.join(export_cmd)
    remote_shell = (
        'export PATH="$HOME/.local/bin:$PATH"; '
        f"cd {shlex.quote(remote_dir)} && {remote_export}"
    )
    exported = subprocess.run(
        ["ssh", hostname, remote_shell],
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    remote_err = (exported.stderr or b"").decode(errors="replace")
    if exported.returncode == 255:
        err_console.print(f"[red]✗ Could not connect to {hostname} over ssh.[/red]")
        err_console.print("  Check the hostname and that passwordless ssh is set up.")
        sys.exit(1)
    if exported.returncode != 0 and "No Codex session for " in remote_err:
        err_console.print(
            f"[red]✗ No Codex session for {remote_dir} on {hostname}.[/red]"
        )
        sys.exit(1)
    if exported.returncode != 0 and "No session found for current directory" in remote_err:
        err_console.print(
            f"[red]✗ No Claude Code project for {remote_dir} on {hostname}.[/red]"
        )
        sys.exit(1)
    if exported.returncode != 0:
        if remote_err.strip():
            err_console.print(remote_err.rstrip())
        err_console.print(
            f"[red]✗ Remote export failed on {hostname} (ssh exit {exported.returncode}).[/red]"
        )
        err_console.print(
            f"  Ensure commuter is installed on {hostname} and visible to non-interactive ssh."
        )
        sys.exit(1)

    # 2. Copy the bundle back to a local temp file.
    with tempfile.NamedTemporaryFile(suffix=".json", prefix="commuter-", delete=False) as tmp:
        local_bundle = Path(tmp.name)
    try:
        copy_down = subprocess.run(
            ["scp", "-q", f"{hostname}:{remote_bundle}", str(local_bundle)],
            stdin=subprocess.DEVNULL,
        )
        # Best-effort cleanup of the remote temp bundle regardless of scp result.
        subprocess.run(
            ["ssh", hostname, f"rm -f {shlex.quote(remote_bundle)}"],
            stdin=subprocess.DEVNULL,
        )
        if copy_down.returncode != 0:
            err_console.print(
                f"[red]✗ Failed to copy bundle from {hostname} (scp exit {copy_down.returncode}).[/red]"
            )
            sys.exit(1)

        # 3. Import locally — reuses path-map, git, and continuity handling.
        ctx = click.get_current_context()
        pulled = bundle_mod.read(str(local_bundle))
        ctx.invoke(
            cmd_import,
            bundle_file=str(local_bundle),
            project_dir=None,
            replace=True,
            no_launch=True,
            dry_run=False,
            agent=None,
            verbose=verbose,
        )
    finally:
        local_bundle.unlink(missing_ok=True)

    console.print(f"  [green]✓[/green] Pulled session from {hostname}")
    console.print("  Resume here:")
    if _bundle_agent(pulled) == "codex":
        console.print(f"    codex resume {pulled['session']['id']}")
    else:
        console.print("    claude --continue")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _missing_session_text(cwd: str, agent: str) -> str:
    if agent == "codex":
        return f"No Codex session for {cwd}"
    return f"No session found for current directory: {cwd}"


def _select_session_for_cwd(cwd: str, backend=None):
    """Return the most recent session that physically lives in cwd's project dir.

    Associates a Claude session with the current directory by where its transcript
    file physically lives (PROJECTS_DIR/<encoded-cwd>/), exactly how Claude Code
    maps sessions to projects — NOT by the `cwd` recorded inside the transcript.
    Those two diverge after a folder rename (e.g. krunic→cvic), which would
    otherwise select a different session than the one `claude --continue` resumes
    here. Codex threads are selected by their cwd column instead.
    Returns None if no session matches. discover() is sorted most-recent-first.
    """
    backend = BACKEND if backend is None else backend
    if backend.name == "codex":
        return backend.session_for_cwd(cwd)
    encoded_cwd = pathmap.encode_project_path(cwd)
    matching = [
        s for s in backend.discover()
        if s.jsonl_path and s.jsonl_path.parent.name == encoded_cwd
    ]
    return matching[0] if matching else None


def _create_bundle_for_cwd(cwd: str, info, backend=None) -> dict:
    backend = BACKEND if backend is None else backend
    data = backend.export_session(info.session_id)
    conversation = data["conversation"]
    lineage_hash = lineage_mod.compute(conversation)
    # Tag the bundle with the current directory (where the session lives now),
    # not the transcript's internal cwd, so it imports into the matching
    # project dir on the other machine and `claude --continue` finds it there.
    git_snapshot = git_utils.get_snapshot(cwd)

    return bundle_mod.create(
        backend=backend.name,
        session_id=data["session_id"],
        project_dir=cwd,
        conversation=conversation,
        config=data["config"],
        git_snapshot=git_snapshot,
        lineage_hash=lineage_hash,
        backend_version=data.get("backend_version"),
        message_count=data.get("message_count"),
    )


def _shorten_path(path: str) -> str:
    home = str(Path.home())
    if path.startswith(home):
        return "~" + path[len(home):]
    return path


def _relative_time(ts, now: datetime | None = None) -> str:
    if ts is None:
        return "unknown"
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return ts
    if now is None:
        now = datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    delta = now - ts
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def _resolve_project_dir(src_project_dir: str) -> str | None:
    """Try to find the local project directory for a bundle's source path."""
    # 1. Direct path exists
    if Path(src_project_dir).exists():
        return src_project_dir

    # 2. Apply configured path maps
    mapped = pathmap.translate(src_project_dir)
    if mapped != src_project_dir and Path(mapped).exists():
        return mapped

    return None


def _find_existing_session(project_dir: str, session_id: str):
    """Find a session for a given project dir, ignoring sessions with matching ID."""
    encoded = pathmap.encode_project_path(project_dir)
    project_storage = Path.home() / ".claude" / "projects" / encoded

    if not project_storage.exists():
        return None

    sessions = BACKEND.discover()
    for s in sessions:
        if pathmap.encode_project_path(s.project_dir) == encoded:
            if s.session_id != session_id:
                return s
    return None


def _load_local_conversation(session_info) -> list[dict] | None:
    if not session_info or not session_info.jsonl_path:
        return None
    try:
        from .backends.claude_code import _read_jsonl
        return _read_jsonl(session_info.jsonl_path)
    except OSError:
        return None

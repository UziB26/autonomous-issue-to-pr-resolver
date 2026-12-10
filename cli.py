"""Typer CLI for running the Autonomous Issue-to-PR Resolver locally or in CI."""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from app.config import Settings
from app.github_client import GitHubClient
from app.resolver import address_pr_review, resolve_issue
from app.schemas import IssueContext, ResolutionResult

cli = typer.Typer(
    name="issue-resolver",
    help=(
        "Local-first Autonomous Issue-to-PR Resolver & Maker-Checker Audit Responder "
        "with Spark by Elenjical support."
    ),
    no_args_is_help=True,
)
console = Console()

_REMOTE_RE = re.compile(
    r"(?:git@[^:]+:|https?://[^/]+/)(?P<owner>[^/]+)/(?P<repo>[^/.]+?)(?:\.git)?$"
)


def detect_github_remote(repo_root: Path) -> tuple[str, str]:
    """Parse (owner, repo) from `git remote get-url origin`."""
    proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise typer.BadParameter(
            "Could not detect GitHub owner/repo from `git remote get-url origin`. "
            "Pass --owner and --repo explicitly."
        )
    url = proc.stdout.strip()
    match = _REMOTE_RE.search(url)
    if not match:
        raise typer.BadParameter(
            f"Unsupported origin remote URL format: {url!r}. Pass --owner and --repo explicitly."
        )
    return match.group("owner"), match.group("repo")


def _render_result(result: ResolutionResult) -> None:
    status_style = "bold green" if result.success else "bold red"
    status_text = "PASSED" if result.success else "FAILED / BLOCKED"
    target_kind = "PR" if result.mode == "review_fix" else "Issue"

    summary_lines = [
        f"Mode: [magenta]{result.mode}[/magenta]",
        f"Status: [{status_style}]{status_text}[/{status_style}]",
        f"{target_kind}: #{result.target_number}",
        f"Branch: [cyan]{result.branch_name}[/cyan]",
        f"PR URL: {result.pr_url or '(none)'}",
    ]
    if result.reproduction:
        repro = result.reproduction
        summary_lines.append(f"Repro Test: `{repro.repro_test_file}::{repro.repro_test_name}`")
    if result.patch:
        summary_lines.append(f"Fix Summary: {result.patch.fix_summary}")

    console.print(Panel("\n".join(summary_lines), title="Resolution Summary", expand=False))

    if result.verification:
        v = result.verification
        gate_table = Table(title="Verification Gate")
        gate_table.add_column("Check", style="bold")
        gate_table.add_column("Result")

        def _fmt(ok: bool) -> str:
            return "[green]PASS[/green]" if ok else "[red]FAIL[/red]"

        if result.mode == "issue_solve":
            gate_table.add_row("Reproduction test passes", _fmt(v.repro_test_passed))
        gate_table.add_row("Full pytest suite passes", _fmt(v.full_suite_passed))
        gate_table.add_row("Ruff lint clean", _fmt(v.ruff_clean))
        gate_table.add_row("Protected files untouched", _fmt(v.protected_files_untouched))
        gate_table.add_row("Changed diff lines", str(v.diff_line_count))
        gate_table.add_row("Overall Gate", _fmt(v.passed))
        console.print(gate_table)

        if v.failure_reasons:
            console.print("[bold red]Gate Failure Reasons:[/bold red]")
            for reason in v.failure_reasons:
                console.print(f"  - {reason}")

    telemetry = Table(title="Telemetry")
    telemetry.add_column("Metric", style="bold")
    telemetry.add_column("Value")
    if result.trace_id:
        telemetry.add_row("Trace ID", result.trace_id)
    telemetry.add_row("Total Tokens", str(result.total_tokens))
    telemetry.add_row("Tool Calls", str(result.tool_calls_count))
    telemetry.add_row("Elapsed Time", f"{result.elapsed_seconds:.2f}s")
    console.print(telemetry)


@cli.command()
def solve(
    issue: int = typer.Option(..., "--issue", "-i", help="GitHub issue number to resolve."),
    owner: str | None = typer.Option(None, "--owner", help="GitHub repository owner."),
    repo: str | None = typer.Option(None, "--repo", help="GitHub repository name."),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Run full reproduce -> patch -> verify pipeline without pushing or opening a PR.",
    ),
) -> None:
    """Fetch a GitHub issue and run the autonomous 3-stage resolver."""
    settings = Settings()
    if not owner or not repo:
        detected_owner, detected_repo = detect_github_remote(settings.REPO_ROOT)
        owner = owner or detected_owner
        repo = repo or detected_repo

    console.print(
        f"[bold]Resolving {owner}/{repo}#{issue}[/bold] "
        f"(provider=[cyan]{settings.resolved_provider}[/cyan], "
        f"model=[cyan]{settings.LLM_MODEL}[/cyan], dry_run={dry_run})"
    )

    async def _run() -> ResolutionResult:
        gh = GitHubClient(settings.effective_github_token)
        with console.status(f"Fetching issue #{issue} from GitHub...") as status:
            issue_ctx = await gh.fetch_issue(owner, repo, issue)
            return await resolve_issue(
                issue_ctx,
                settings,
                dry_run=dry_run,
                github_client=gh,
                on_stage=lambda msg: status.update(msg),
            )

    result = asyncio.run(_run())
    _render_result(result)
    if not result.success:
        raise typer.Exit(code=1)


@cli.command("address-review")
def address_review(
    pr: int = typer.Option(..., "--pr", "-p", help="GitHub Pull Request number to fix."),
    review_id: int | None = typer.Option(
        None,
        "--review-id",
        help="Specific PR review ID to address (defaults to latest CHANGES_REQUESTED review).",
    ),
    owner: str | None = typer.Option(None, "--owner", help="GitHub repository owner."),
    repo: str | None = typer.Option(None, "--repo", help="GitHub repository name."),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Run review-fix & verification gate locally without pushing or replying.",
    ),
) -> None:
    """Address Autonomous_PR_Auditor changes_requested feedback on an existing PR branch."""
    settings = Settings()
    if not owner or not repo:
        detected_owner, detected_repo = detect_github_remote(settings.REPO_ROOT)
        owner = owner or detected_owner
        repo = repo or detected_repo

    console.print(
        f"[bold]Addressing review on {owner}/{repo} PR #{pr}[/bold] "
        f"(provider=[cyan]{settings.resolved_provider}[/cyan], "
        f"model=[cyan]{settings.LLM_MODEL}[/cyan], dry_run={dry_run})"
    )

    async def _run() -> ResolutionResult:
        gh = GitHubClient(settings.effective_github_token)
        with console.status(f"Fetching review context for PR #{pr}...") as status:
            review_ctx = await gh.fetch_pr_review_context(owner, repo, pr, review_id=review_id)
            return await address_pr_review(
                review_ctx,
                settings,
                dry_run=dry_run,
                github_client=gh,
                on_stage=lambda msg: status.update(msg),
            )

    result = asyncio.run(_run())
    _render_result(result)
    if not result.success:
        raise typer.Exit(code=1)


@cli.command("local-bug")
def local_bug(
    title: str = typer.Option(..., "--title", help="Short title describing the local bug."),
    description: str = typer.Option(
        ..., "--description", help="Detailed bug description or reproduction steps."
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--no-dry-run",
        help="Run verification locally without pushing or opening a PR (default: True).",
    ),
) -> None:
    """Test the full worktree reproduce -> patch -> verify loop on an ad-hoc bug description."""
    settings = Settings()
    repo_name = settings.REPO_ROOT.resolve().name or "local-repo"
    issue_ctx = IssueContext(
        owner="local",
        repo=repo_name,
        issue_number=0,
        title=title,
        body=description,
        labels=["local-bug"],
    )

    console.print(
        f"[bold]Local bug run:[/bold] {title} "
        f"(provider=[cyan]{settings.resolved_provider}[/cyan], "
        f"model=[cyan]{settings.LLM_MODEL}[/cyan], dry_run={dry_run})"
    )

    async def _run() -> ResolutionResult:
        with console.status("Starting worktree sandbox...") as status:
            return await resolve_issue(
                issue_ctx,
                settings,
                dry_run=dry_run,
                on_stage=lambda msg: status.update(msg),
            )

    result = asyncio.run(_run())
    _render_result(result)
    if not result.success:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    cli()

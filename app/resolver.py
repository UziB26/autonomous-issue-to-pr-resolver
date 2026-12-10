"""3-stage Test-Driven Resolver & Maker-Checker PR Review-Fix state machine."""

from __future__ import annotations

import ast
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from app.config import RepoResolverPolicy, Settings, load_repo_policy
from app.github_client import AGENT_REVIEW_FIX_MARKER, GitHubClient
from app.llm_client import AsyncLLMClient
from app.metrics import RunMetricRecord, append_run_metric
from app.sandbox import WorktreeSandbox
from app.schemas import (
    IssueContext,
    PatchOutcome,
    PRReviewContext,
    ReproductionResult,
    ResolutionResult,
    VerificationGateReport,
)
from app.tools import SandboxToolRegistry, is_protected_path

logger = logging.getLogger(__name__)

REPRO_TOOLS = {
    "search_symbol",
    "read_file_lines",
    "list_files",
    "create_test_file",
    "run_pytest",
}

PATCH_TOOLS = {
    "search_symbol",
    "read_file_lines",
    "list_files",
    "apply_search_replace",
    "run_pytest",
    "run_ruff",
    "get_git_diff",
}

REVIEW_FIX_TOOLS = {
    "search_symbol",
    "read_file_lines",
    "list_files",
    "apply_search_replace",
    "create_test_file",
    "run_pytest",
    "run_ruff",
    "get_git_diff",
}

MAX_PRESEED_FILES = 120

_TRACE_MARKER_RE = re.compile(
    r"<!--\s*elenjical-trace:([0-9a-fA-F-]+)\s*-->",
    re.IGNORECASE,
)


def extract_trace_id(text: str | None) -> str | None:
    """Extract a propagated X-Elenjical-Trace UUID from a PR body or comment."""
    if not text:
        return None
    match = _TRACE_MARKER_RE.search(text)
    return match.group(1).strip() if match else None


def _append_custom_instructions(prompt: str, policy: RepoResolverPolicy) -> str:
    if not policy.custom_instructions:
        return prompt
    bullets = "\n".join(f"- {rule}" for rule in policy.custom_instructions)
    return f"{prompt}\n\n### Repository Policy Instructions (`.issue-resolver.yml`)\n{bullets}"


def _file_contains_assert(file_path: Path) -> bool:
    """Return True if the Python file parses cleanly and contains at least one assert statement."""
    if not file_path.is_file():
        return False
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    except (SyntaxError, OSError):
        return False
    return any(isinstance(node, ast.Assert) for node in ast.walk(tree))


async def _build_repo_tree_snippet(
    tools: SandboxToolRegistry,
    max_files: int = MAX_PRESEED_FILES,
) -> str:
    """Return a bounded file tree listing to pre-seed prompts and save exploration turns."""
    raw = await tools.list_files(".")
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    if not lines or lines == ["(no files found)"]:
        return "(no files found)"
    if len(lines) <= max_files:
        return "\n".join(lines)
    omitted = len(lines) - max_files
    tail = f"... ({omitted} more files; use list_files/search_symbol)"
    return "\n".join([*lines[:max_files], tail])


def _format_issue_prompt(issue: IssueContext, repo_tree: str | None = None) -> str:
    parts = [
        f"Issue #{issue.issue_number}: {issue.title}",
        f"Repository: {issue.owner}/{issue.repo}",
    ]
    if issue.labels:
        parts.append(f"Labels: {', '.join(issue.labels)}")
    parts.append("\n### Description\n" + (issue.body or "(no description provided)"))
    if issue.comments:
        parts.append("\n### Comments\n" + "\n\n".join(issue.comments))
    if repo_tree:
        parts.append(f"\n### Repository File Tree\n```\n{repo_tree}\n```")
    return "\n".join(parts)


def _format_review_prompt(review: PRReviewContext, repo_tree: str | None = None) -> str:
    parts = [
        f"Pull Request #{review.pr_number}: {review.pr_title}",
        f"Repository: {review.owner}/{review.repo}",
        f"Branch: {review.head_branch} -> {review.base_branch}",
        f"Review ID: {review.review_id} (state: {review.review_state})",
        f"Prior automated review-fix rounds: {review.existing_agent_push_count}",
        "\n### PR Description\n" + (review.pr_body or "(empty)"),
        "\n### Auditor Review Summary\n" + (review.review_summary or "(no summary body)"),
    ]
    if review.inline_comments:
        parts.append("\n### Inline Audit Findings to Address")
        for comment in review.inline_comments:
            loc = f"{comment.path}:{comment.line}" if comment.line is not None else comment.path
            parts.append(
                f"\n#### Finding (comment_id={comment.comment_id}) at `{loc}` "
                f"by @{comment.author}\n{comment.body}"
            )
    if repo_tree:
        parts.append(f"\n### Repository File Tree\n```\n{repo_tree}\n```")
    return "\n".join(parts)


def _build_repro_system_prompt() -> str:
    return (
        "You are an autonomous software engineer executing Stage 1: Reproduce & Localize.\n"
        "The repository file tree is already provided in the user prompt—jump directly to "
        "`read_file_lines` or `search_symbol` without wasting a turn calling `list_files`.\n"
        "Your ONLY goal in this stage is to:\n"
        "1. Read the relevant source and test files to identify the root cause.\n"
        "2. Write a minimal pytest reproduction test under `tests/` via `create_test_file`.\n"
        "   The test MUST use explicit `assert` statements that expose the bug.\n"
        "3. Run `run_pytest` on the reproduction test and confirm it FAILS on base code.\n"
        "Do NOT modify production source files in this stage.\n\n"
        "Once you have confirmed the reproduction test fails (or cannot be reproduced), "
        "respond with ONLY a single ```json object populated with real values for these exact "
        "keys (do NOT return a JSON Schema with `properties` or `type`):\n"
        "```json\n"
        "{\n"
        '  "root_cause_summary": "<concise explanation of the bug>",\n'
        '  "target_files": ["<relative/path/to/file.py>"],\n'
        '  "repro_test_file": "tests/test_repro_example.py",\n'
        '  "repro_test_name": "test_repro_function_name",\n'
        '  "confirmed_failing_on_base": true,\n'
        '  "failure_output_excerpt": "<short pytest failure excerpt>"\n'
        "}\n"
        "```"
    )


def _build_patch_system_prompt(repro: ReproductionResult) -> str:
    return (
        "You are an autonomous software engineer executing Stage 2: Patch & Iterate.\n"
        f"A failing reproduction test already exists at `{repro.repro_test_file}` "
        f"(`{repro.repro_test_name}`).\n"
        "Rules:\n"
        "1. Use `apply_search_replace` to apply minimal fixes to production source files.\n"
        "2. You are STRICTLY FORBIDDEN from weakening or deleting the reproduction test.\n"
        "3. Never touch protected files (.env*, .git/**, .github/workflows/**, "
        "pyproject.toml, uv.lock).\n"
        "4. Run `run_pytest` on the reproduction test and full `tests/`, `run_ruff` on `.`, "
        "and use `get_git_diff` if you want to verify your cumulative diff is minimal.\n"
        "5. Keep the diff small, clean, and well-typed.\n\n"
        "When tests and ruff pass, respond with ONLY a single ```json object populated with "
        "real values for these exact keys (do NOT return a JSON Schema):\n"
        "```json\n"
        "{\n"
        '  "fix_summary": "<concise summary of the fix>",\n'
        '  "modified_files": ["<relative/path/to/file.py>"],\n'
        '  "root_cause_explanation": "<why the bug occurred>",\n'
        '  "verification_notes": "<pytest and ruff results>"\n'
        "}\n"
        "```"
    )


def _build_review_fix_system_prompt() -> str:
    return (
        "You are an autonomous software engineer addressing Pull Request audit feedback "
        "from Autonomous_PR_Auditor.\n"
        "Rules:\n"
        "1. Read each inline audit finding and the review summary carefully.\n"
        "2. Use `read_file_lines` before patching, then apply minimal, surgical fixes via "
        "`apply_search_replace`.\n"
        "3. If the auditor identified test gaps, add focused tests under `tests/` using "
        "`create_test_file` (with explicit `assert` statements).\n"
        "4. Never weaken or delete existing regression tests, and never touch protected files "
        "(.env*, .git/**, .github/workflows/**, pyproject.toml, uv.lock).\n"
        "5. Run `run_pytest` on `tests/` and `run_ruff` on `.` until both exit 0, and use "
        "`get_git_diff` to confirm your diff stays tight.\n\n"
        "When all tests and ruff pass, respond with ONLY a single ```json object populated with "
        "real values for these exact keys (do NOT return a JSON Schema):\n"
        "```json\n"
        "{\n"
        '  "fix_summary": "<concise summary of audit fixes applied>",\n'
        '  "modified_files": ["<relative/path/to/file.py>"],\n'
        '  "root_cause_explanation": "<explanation of each addressed finding>",\n'
        '  "verification_notes": "<pytest and ruff results>"\n'
        "}\n"
        "```"
    )


async def _run_agent_loop(
    *,
    llm_client: AsyncLLMClient,
    tools: SandboxToolRegistry,
    messages: list[dict[str, Any]],
    allowed_tools: set[str],
    max_iterations: int,
    stage: str,
    trace_id: str,
    response_model: type[BaseModel],
) -> tuple[BaseModel | None, int, int]:
    """Execute a bounded tool-calling loop and parse the final structured output."""
    total_tokens = 0
    tool_calls_count = 0
    tool_schemas = tools.openai_tool_schemas(allowed_tools=allowed_tools)
    final_content = ""

    for iteration in range(max_iterations + 1):
        allow_tools = iteration < max_iterations
        response = await llm_client.chat_completion(
            messages,
            stage=stage,
            trace_id=trace_id,
            tools=tool_schemas if allow_tools else None,
            response_format=None if allow_tools else {"type": "json_object"},
        )
        total_tokens += response.total_tokens
        messages.append(response.to_assistant_message())

        if response.tool_calls and allow_tools:
            for tc in response.tool_calls:
                tool_calls_count += 1
                try:
                    args = json.loads(tc.arguments) if tc.arguments.strip() else {}
                    if not isinstance(args, dict):
                        raise ValueError("Tool arguments must be a JSON object.")
                except (json.JSONDecodeError, ValueError) as exc:
                    result_text = f"ERROR (InvalidArguments): {exc}"
                else:
                    if tc.name not in allowed_tools:
                        result_text = f"ERROR: Tool {tc.name!r} is not allowed in stage {stage!r}."
                    else:
                        result_text = await tools.dispatch(tc.name, args)

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result_text,
                    }
                )
            if iteration == max_iterations - 1:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "You have reached the maximum number of tool calls. "
                            "Now return ONLY the final JSON object matching the schema."
                        ),
                    }
                )
            continue

        final_content = response.content
        break

    try:
        parsed, repair_tokens = await llm_client.parse_structured(
            final_content,
            response_model,
            messages=messages,
            stage=stage,
            trace_id=trace_id,
        )
        total_tokens += repair_tokens
        return parsed, total_tokens, tool_calls_count
    except Exception as exc:
        logger.warning("Failed to parse %s in stage %s: %s", response_model.__name__, stage, exc)
        return None, total_tokens, tool_calls_count


async def verify_worktree(
    worktree_path: Path,
    sandbox: WorktreeSandbox,
    tools: SandboxToolRegistry,
    repro_test_file: str | None,
    max_diff_lines: int,
    *,
    base_ref: str = "HEAD",
    extra_protected_paths: list[str] | None = None,
) -> VerificationGateReport:
    """Deterministic Stage 3 verification gate; never trusts LLM self-reports."""
    failure_reasons: list[str] = []

    # 1 & 2. Reproduction test AST check + execution (required for issue_solve mode)
    if repro_test_file is not None:
        try:
            repro_path = tools.resolve_jailed_path(repro_test_file)
        except PermissionError as exc:
            repro_has_asserts = False
            repro_test_passed = False
            failure_reasons.append(f"Invalid reproduction test path: {exc}")
        else:
            repro_has_asserts = _file_contains_assert(repro_path)
            if not repro_has_asserts:
                failure_reasons.append(
                    f"Reproduction test `{repro_test_file}` is missing, invalid Python, "
                    "or contains no `assert` statements."
                )
                repro_test_passed = False
            else:
                repro_rc, repro_out = await tools.run_pytest_raw(repro_test_file)
                repro_test_passed = repro_rc == 0
                if not repro_test_passed:
                    failure_reasons.append(
                        f"Reproduction test `{repro_test_file}` failed (exit_code={repro_rc}): "
                        f"{repro_out.splitlines()[-1] if repro_out.strip() else 'no output'}"
                    )
    else:
        repro_has_asserts = True
        repro_test_passed = True

    # 3. Run full pytest suite
    suite_rc, suite_out = await tools.run_pytest_raw("tests/")
    full_suite_passed = suite_rc == 0
    if not full_suite_passed:
        failure_reasons.append(
            f"Full pytest suite failed (exit_code={suite_rc}): "
            f"{suite_out.splitlines()[-1] if suite_out.strip() else 'no output'}"
        )

    # 4. Run ruff check
    ruff_rc, ruff_out = await tools.run_ruff_raw(".")
    ruff_clean = ruff_rc == 0
    if not ruff_clean:
        failure_reasons.append(
            f"Ruff lint check failed (exit_code={ruff_rc}): "
            f"{ruff_out.splitlines()[0] if ruff_out.strip() else 'lint errors'}"
        )

    # 5. Diff size & protected file checks
    diff_line_count, changed_files = await sandbox.get_diff_stats(base_ref=base_ref)
    if diff_line_count <= 0:
        failure_reasons.append("Diff is empty (0 modified lines).")
    elif diff_line_count > max_diff_lines:
        failure_reasons.append(
            f"Diff too large: {diff_line_count} changed lines exceeds limit of {max_diff_lines}."
        )

    touched_protected = [
        f for f in changed_files if is_protected_path(f, extra_protected_paths)
    ]
    protected_files_untouched = len(touched_protected) == 0
    if not protected_files_untouched:
        failure_reasons.append(
            f"Protected files were modified: {', '.join(touched_protected)}"
        )

    passed = (
        repro_has_asserts
        and repro_test_passed
        and full_suite_passed
        and ruff_clean
        and 0 < diff_line_count <= max_diff_lines
        and protected_files_untouched
    )

    return VerificationGateReport(
        passed=passed,
        repro_test_passed=repro_test_passed,
        full_suite_passed=full_suite_passed,
        ruff_clean=ruff_clean,
        diff_line_count=diff_line_count,
        protected_files_untouched=protected_files_untouched,
        failure_reasons=failure_reasons,
    )


async def _collect_self_heal_diagnostics(
    tools: SandboxToolRegistry,
    report: VerificationGateReport,
    repro_test_file: str | None,
) -> str:
    """Gather concise deterministic diagnostics for a bounded Stage 3 self-heal turn."""
    sections = [
        "The programmatic Stage 3 verification gate FAILED. Fix EVERY failure below without "
        "weakening tests or modifying protected files:\n",
        "### Failure Reasons\n" + "\n".join(f"- {r}" for r in report.failure_reasons),
    ]
    if not report.ruff_clean:
        _, ruff_out = await tools.run_ruff_raw(".")
        if ruff_out.strip():
            sections.append(f"### Ruff Diagnostics\n```\n{ruff_out[:1800]}\n```")
    if not report.full_suite_passed or (repro_test_file and not report.repro_test_passed):
        target = repro_test_file if (repro_test_file and not report.repro_test_passed) else "tests/"
        _, pytest_out = await tools.run_pytest_raw(target)
        if pytest_out.strip():
            sections.append(
                f"### Pytest Failure Output (`{target}`)\n```\n{pytest_out[:1800]}\n```"
            )
    if any("Diff too large" in r for r in report.failure_reasons):
        diff_out = await tools.get_git_diff()
        sections.append(f"### Current Cumulative Diff\n```\n{diff_out[:1500]}\n```")
    sections.append(
        "Use `apply_search_replace`, `get_git_diff`, `run_pytest`, and `run_ruff` until all "
        "checks pass, then return the updated `PatchOutcome` JSON object."
    )
    return "\n\n".join(sections)


async def _attempt_self_heal(
    *,
    worktree_path: Path,
    sandbox: WorktreeSandbox,
    tools: SandboxToolRegistry,
    llm_client: AsyncLLMClient,
    messages: list[dict[str, Any]],
    allowed_tools: set[str],
    base_stage: str,
    trace_id: str,
    repro_test_file: str | None,
    config: Settings,
    max_diff_lines: int,
    extra_protected_paths: list[str] | None,
    verification: VerificationGateReport,
    patch: PatchOutcome | None,
    notify: Callable[[str], None],
    base_ref: str = "HEAD",
) -> tuple[VerificationGateReport, PatchOutcome | None, int, int]:
    """Run up to MAX_SELF_HEAL_ATTEMPTS bounded recovery passes when Stage 3 fails."""
    extra_tokens = 0
    extra_calls = 0
    current_report = verification
    current_patch = patch

    for attempt in range(1, config.MAX_SELF_HEAL_ATTEMPTS + 1):
        if current_report.passed:
            break
        notify(
            f"Verification gate failed; running automatic self-heal "
            f"({attempt}/{config.MAX_SELF_HEAL_ATTEMPTS})..."
        )
        diag_prompt = await _collect_self_heal_diagnostics(tools, current_report, repro_test_file)
        messages.append({"role": "user", "content": diag_prompt})
        healed_model, tokens_h, calls_h = await _run_agent_loop(
            llm_client=llm_client,
            tools=tools,
            messages=messages,
            allowed_tools=allowed_tools,
            max_iterations=min(4, config.MAX_PATCH_ITERATIONS),
            stage=f"{base_stage}:self_heal",
            trace_id=trace_id,
            response_model=PatchOutcome,
        )
        extra_tokens += tokens_h
        extra_calls += calls_h
        if isinstance(healed_model, PatchOutcome):
            current_patch = healed_model

        current_report = await verify_worktree(
            worktree_path=worktree_path,
            sandbox=sandbox,
            tools=tools,
            repro_test_file=repro_test_file,
            max_diff_lines=max_diff_lines,
            base_ref=base_ref,
            extra_protected_paths=extra_protected_paths,
        )

    return current_report, current_patch, extra_tokens, extra_calls


def _format_pr_body(
    issue: IssueContext,
    repro: ReproductionResult,
    patch: PatchOutcome,
    verification: VerificationGateReport,
    *,
    total_tokens: int,
    tool_calls_count: int,
    elapsed_seconds: float,
    trace_id: str,
) -> str:
    def _mark(ok: bool) -> str:
        return "x" if ok else " "

    modified = "\n".join(f"- `{f}`" for f in patch.modified_files) or "- (see diff)"
    return (
        f"Closes #{issue.issue_number}\n\n"
        f"## Root Cause\n{patch.root_cause_explanation}\n\n"
        f"## Fix Summary\n{patch.fix_summary}\n\n"
        f"### Modified Files\n{modified}\n\n"
        f"### Reproduction Test\n- `{repro.repro_test_file}::{repro.repro_test_name}`\n\n"
        f"## Verification Gate\n"
        f"- [{_mark(verification.repro_test_passed)}] Reproduction test passes\n"
        f"- [{_mark(verification.full_suite_passed)}] Full `pytest` suite passes\n"
        f"- [{_mark(verification.ruff_clean)}] `ruff check .` clean\n"
        f"- [{_mark(verification.protected_files_untouched)}] Protected files untouched\n"
        f"- Diff size: **{verification.diff_line_count}** changed lines\n\n"
        f"## Telemetry\n"
        f"- Trace ID: `{trace_id}`\n"
        f"- Total Tokens: `{total_tokens}`\n"
        f"- Tool Calls: `{tool_calls_count}`\n"
        f"- Elapsed: `{elapsed_seconds:.2f}s`\n"
        f"<!-- elenjical-trace:{trace_id} -->\n"
    )


def _format_failure_comment(
    target_label: str,
    stage: str,
    reasons: list[str],
    trace_id: str,
) -> str:
    bullet_list = "\n".join(f"- {r}" for r in reasons) or "- Unknown error"
    return (
        f"### Autonomous Issue Resolver — Blocked\n\n"
        f"Automated resolution for {target_label} stopped during **{stage}** "
        f"and did not push changes.\n\n"
        f"**Reasons:**\n{bullet_list}\n\n"
        f"_Trace ID: `{trace_id}`_\n"
    )


def _format_review_fix_summary_comment(
    review: PRReviewContext,
    patch: PatchOutcome,
    verification: VerificationGateReport,
    *,
    round_number: int,
    max_rounds: int,
    total_tokens: int,
    tool_calls_count: int,
    elapsed_seconds: float,
    trace_id: str,
) -> str:
    modified = "\n".join(f"- `{f}`" for f in patch.modified_files) or "- (see diff)"
    return (
        f"### Automated Audit Follow-Up (Round {round_number}/{max_rounds})\n\n"
        f"Addressed review #{review.review_id} on `{review.head_branch}`.\n\n"
        f"**Summary:** {patch.fix_summary}\n\n"
        f"**Modified Files:**\n{modified}\n\n"
        f"**Verification Gate:**\n"
        f"- [x] Full `pytest` suite passes\n"
        f"- [x] `ruff check .` clean\n"
        f"- [x] Protected files untouched\n"
        f"- Diff size: **{verification.diff_line_count}** changed lines\n\n"
        f"_Trace ID: `{trace_id}` · Tokens: `{total_tokens}` · "
        f"Tool calls: `{tool_calls_count}` · Elapsed: `{elapsed_seconds:.2f}s`_\n"
        f"<!-- issue-resolver:review-round={round_number} -->\n"
        f"<!-- elenjical-trace:{trace_id} -->"
    )


async def resolve_issue(
    issue: IssueContext,
    config: Settings,
    dry_run: bool = False,
    *,
    llm_client: AsyncLLMClient | None = None,
    github_client: GitHubClient | None = None,
    on_stage: Callable[[str], None] | None = None,
) -> ResolutionResult:
    """Run the 3-stage Reproduce -> Patch -> Verify pipeline inside an isolated git worktree."""
    start_time = time.monotonic()
    trace_id = str(uuid.uuid4())
    branch_name = f"fix/issue-{issue.issue_number}"
    push_token = config.effective_github_token
    client = llm_client or AsyncLLMClient(config)
    gh = github_client or (GitHubClient(push_token) if push_token else None)

    total_tokens = 0
    tool_calls_count = 0
    reproduction: ReproductionResult | None = None
    patch: PatchOutcome | None = None
    verification: VerificationGateReport | None = None
    pr_url: str | None = None

    def _notify(msg: str) -> None:
        if on_stage is not None:
            on_stage(msg)

    def _record_and_return(res: ResolutionResult) -> ResolutionResult:
        append_run_metric(
            config.AUDIT_LOG_PATH,
            RunMetricRecord.from_result(f"{issue.owner}/{issue.repo}", res),
        )
        return res

    sandbox = WorktreeSandbox(
        repo_root=config.REPO_ROOT,
        worktree_base_dir=config.WORKTREE_BASE_DIR,
        repo_name=issue.repo,
        issue_number=issue.issue_number,
        branch_name=branch_name,
        checkout_existing_branch=False,
        auth_token=push_token,
    )
    async with sandbox as worktree_path:
        policy = load_repo_policy(worktree_path)
        effective_max_diff = policy.max_diff_lines or config.MAX_DIFF_LINES
        tools = SandboxToolRegistry(
            worktree_root=worktree_path,
            test_timeout_seconds=config.TEST_TIMEOUT_SECONDS,
            extra_protected_paths=policy.extra_protected_paths,
            test_command=policy.test_command,
            lint_command=policy.lint_command,
        )

        # --- Stage 1: Reproduce & Localize ---
        _notify("Stage 1/3: Reproducing issue & writing failing test...")
        repo_tree = await _build_repo_tree_snippet(tools)
        repro_messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": _append_custom_instructions(_build_repro_system_prompt(), policy),
            },
            {"role": "user", "content": _format_issue_prompt(issue, repo_tree=repo_tree)},
        ]
        repro_model, tokens_1, calls_1 = await _run_agent_loop(
            llm_client=client,
            tools=tools,
            messages=repro_messages,
            allowed_tools=REPRO_TOOLS,
            max_iterations=config.MAX_REPRO_ITERATIONS,
            stage="reproduce",
            trace_id=trace_id,
            response_model=ReproductionResult,
        )
        total_tokens += tokens_1
        tool_calls_count += calls_1

        if not isinstance(repro_model, ReproductionResult):
            elapsed = time.monotonic() - start_time
            if not dry_run and gh is not None:
                await gh.post_issue_comment(
                    issue.owner,
                    issue.repo,
                    issue.issue_number,
                    _format_failure_comment(
                        f"#{issue.issue_number}",
                        "Stage 1 (Reproduce)",
                        [
                            "Agent did not return a valid ReproductionResult within "
                            "iteration budget."
                        ],
                        trace_id,
                    ),
                )
            return _record_and_return(
                ResolutionResult(
                    mode="issue_solve",
                    target_number=issue.issue_number,
                    success=False,
                    branch_name=branch_name,
                    trace_id=trace_id,
                    total_tokens=total_tokens,
                    tool_calls_count=tool_calls_count,
                    elapsed_seconds=elapsed,
                )
            )

        reproduction = repro_model

        # Programmatically confirm the reproduction test exists, is jailed, asserts, and fails
        base_repro_rc = 0
        repro_abs: Path | None = None
        if reproduction.confirmed_failing_on_base:
            try:
                repro_abs = tools.resolve_jailed_path(reproduction.repro_test_file)
            except PermissionError:
                repro_abs = None
            if repro_abs is not None and _file_contains_assert(repro_abs):
                base_repro_rc, _ = await tools.run_pytest_raw(reproduction.repro_test_file)

        if not reproduction.confirmed_failing_on_base or repro_abs is None or base_repro_rc == 0:
            elapsed = time.monotonic() - start_time
            reason = (
                "Agent did not confirm a failing reproduction test on base."
                if not reproduction.confirmed_failing_on_base
                else (
                    f"Programmatic check saw `{reproduction.repro_test_file}` pass "
                    "(or missing asserts) on base."
                )
            )
            if not dry_run and gh is not None:
                await gh.post_issue_comment(
                    issue.owner,
                    issue.repo,
                    issue.issue_number,
                    _format_failure_comment(
                        f"#{issue.issue_number}", "Stage 1 (Reproduce)", [reason], trace_id
                    ),
                )
            return _record_and_return(
                ResolutionResult(
                    mode="issue_solve",
                    target_number=issue.issue_number,
                    success=False,
                    branch_name=branch_name,
                    trace_id=trace_id,
                    reproduction=reproduction,
                    total_tokens=total_tokens,
                    tool_calls_count=tool_calls_count,
                    elapsed_seconds=elapsed,
                )
            )

        # Lock reproduction test file against modification during Stage 2
        repro_rel_posix = repro_abs.relative_to(worktree_path.resolve()).as_posix()
        tools.read_only_paths.add(repro_rel_posix)

        # --- Stage 2: Patch & Iterate ---
        _notify("Stage 2/3: Patching source files & iterating with tests/ruff...")
        patch_messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": _append_custom_instructions(
                    _build_patch_system_prompt(reproduction), policy
                ),
            },
            {
                "role": "user",
                "content": (
                    f"{_format_issue_prompt(issue)}\n\n"
                    f"### Confirmed Reproduction\n"
                    f"- Root cause: {reproduction.root_cause_summary}\n"
                    f"- Target files: {', '.join(reproduction.target_files)}\n"
                    f"- Repro test: "
                    f"`{reproduction.repro_test_file}::{reproduction.repro_test_name}`\n"
                    f"- Failure excerpt:\n```\n{reproduction.failure_output_excerpt}\n```"
                ),
            },
        ]
        patch_model, tokens_2, calls_2 = await _run_agent_loop(
            llm_client=client,
            tools=tools,
            messages=patch_messages,
            allowed_tools=PATCH_TOOLS,
            max_iterations=config.MAX_PATCH_ITERATIONS,
            stage="patch",
            trace_id=trace_id,
            response_model=PatchOutcome,
        )
        total_tokens += tokens_2
        tool_calls_count += calls_2
        if isinstance(patch_model, PatchOutcome):
            patch = patch_model

        # --- Stage 3: Hard Programmatic Verification Gate (+ optional self-heal) ---
        _notify("Stage 3/3: Running deterministic verification gate...")
        verification = await verify_worktree(
            worktree_path=worktree_path,
            sandbox=sandbox,
            tools=tools,
            repro_test_file=reproduction.repro_test_file,
            max_diff_lines=effective_max_diff,
            extra_protected_paths=policy.extra_protected_paths,
        )
        if not verification.passed and config.MAX_SELF_HEAL_ATTEMPTS > 0:
            verification, patch, heal_tokens, heal_calls = await _attempt_self_heal(
                worktree_path=worktree_path,
                sandbox=sandbox,
                tools=tools,
                llm_client=client,
                messages=patch_messages,
                allowed_tools=PATCH_TOOLS,
                base_stage="patch",
                trace_id=trace_id,
                repro_test_file=reproduction.repro_test_file,
                config=config,
                max_diff_lines=effective_max_diff,
                extra_protected_paths=policy.extra_protected_paths,
                verification=verification,
                patch=patch,
                notify=_notify,
            )
            total_tokens += heal_tokens
            tool_calls_count += heal_calls

        elapsed = time.monotonic() - start_time

        # --- Stage 4: Push & Open PR ---
        if verification.passed:
            if not dry_run:
                _notify("Verification passed! Pushing branch and opening Pull Request...")
                commit_msg = f"fix: resolve issue #{issue.issue_number} ({issue.title[:60]})"
                await sandbox.commit_and_push(
                    commit_msg,
                    branch_name=branch_name,
                    push_token=push_token,
                    allow_force_push=True,
                )
                if gh is not None:
                    base_branch = await gh.get_default_branch(issue.owner, issue.repo)
                    effective_patch = patch or PatchOutcome(
                        fix_summary=f"Fix issue #{issue.issue_number}",
                        modified_files=reproduction.target_files,
                        root_cause_explanation=reproduction.root_cause_summary,
                        verification_notes="Passed programmatic verification gate.",
                    )
                    pr_body = _format_pr_body(
                        issue,
                        reproduction,
                        effective_patch,
                        verification,
                        total_tokens=total_tokens,
                        tool_calls_count=tool_calls_count,
                        elapsed_seconds=elapsed,
                        trace_id=trace_id,
                    )
                    pr_labels = [config.AUDITOR_PR_LABEL] if config.AUDITOR_PR_LABEL else None
                    pr_url = await gh.create_pull_request(
                        owner=issue.owner,
                        repo=issue.repo,
                        head_branch=branch_name,
                        base_branch=base_branch,
                        title=f"fix: {issue.title} (#{issue.issue_number})",
                        body=pr_body,
                        labels=pr_labels,
                    )
            return _record_and_return(
                ResolutionResult(
                    mode="issue_solve",
                    target_number=issue.issue_number,
                    success=True,
                    branch_name=branch_name,
                    trace_id=trace_id,
                    pr_url=pr_url,
                    reproduction=reproduction,
                    patch=patch,
                    verification=verification,
                    total_tokens=total_tokens,
                    tool_calls_count=tool_calls_count,
                    elapsed_seconds=elapsed,
                )
            )

        # Verification gate failed — do NOT push or open PR; comment transparently on issue
        if not dry_run and gh is not None:
            await gh.post_issue_comment(
                issue.owner,
                issue.repo,
                issue.issue_number,
                _format_failure_comment(
                    f"#{issue.issue_number}",
                    "Stage 3 (Verification Gate)",
                    verification.failure_reasons,
                    trace_id,
                ),
            )

        return _record_and_return(
            ResolutionResult(
                mode="issue_solve",
                target_number=issue.issue_number,
                success=False,
                branch_name=branch_name,
                trace_id=trace_id,
                pr_url=None,
                reproduction=reproduction,
                patch=patch,
                verification=verification,
                total_tokens=total_tokens,
                tool_calls_count=tool_calls_count,
                elapsed_seconds=elapsed,
            )
        )


async def address_pr_review(
    review: PRReviewContext,
    config: Settings,
    dry_run: bool = False,
    *,
    llm_client: AsyncLLMClient | None = None,
    github_client: GitHubClient | None = None,
    on_stage: Callable[[str], None] | None = None,
) -> ResolutionResult:
    """Maker-Checker loop: address Autonomous_PR_Auditor review findings on an existing PR."""
    start_time = time.monotonic()
    trace_id = (
        extract_trace_id(review.pr_body)
        or extract_trace_id(review.review_summary)
        or str(uuid.uuid4())
    )
    push_token = config.effective_github_token
    client = llm_client or AsyncLLMClient(config)
    gh = github_client or (GitHubClient(push_token) if push_token else None)
    pr_url = f"https://github.com/{review.owner}/{review.repo}/pull/{review.pr_number}"

    def _notify(msg: str) -> None:
        if on_stage is not None:
            on_stage(msg)

    def _record_and_return(res: ResolutionResult) -> ResolutionResult:
        append_run_metric(
            config.AUDIT_LOG_PATH,
            RunMetricRecord.from_result(f"{review.owner}/{review.repo}", res),
        )
        return res

    # Hard circuit breaker preventing infinite Resolver <-> Auditor ping-pong loops
    if review.existing_agent_push_count >= config.MAX_REVIEW_ROUNDS:
        reason = (
            f"Circuit breaker tripped: reached MAX_REVIEW_ROUNDS="
            f"{config.MAX_REVIEW_ROUNDS} ({review.existing_agent_push_count} automated "
            "review-fix rounds already pushed). Escalating to a human maintainer."
        )
        _notify(reason)
        if not dry_run and gh is not None:
            await gh.post_issue_comment(
                review.owner,
                review.repo,
                review.pr_number,
                _format_failure_comment(
                    f"PR #{review.pr_number}",
                    "Circuit Breaker (MAX_REVIEW_ROUNDS)",
                    [reason],
                    trace_id,
                ),
            )
        return _record_and_return(
            ResolutionResult(
                mode="review_fix",
                target_number=review.pr_number,
                success=False,
                branch_name=review.head_branch,
                trace_id=trace_id,
                pr_url=pr_url,
                verification=VerificationGateReport(
                    passed=False,
                    repro_test_passed=False,
                    full_suite_passed=False,
                    ruff_clean=False,
                    diff_line_count=0,
                    protected_files_untouched=True,
                    failure_reasons=[reason],
                ),
                elapsed_seconds=time.monotonic() - start_time,
            )
        )

    total_tokens = 0
    tool_calls_count = 0
    patch: PatchOutcome | None = None
    verification: VerificationGateReport | None = None

    sandbox = WorktreeSandbox(
        repo_root=config.REPO_ROOT,
        worktree_base_dir=config.WORKTREE_BASE_DIR,
        repo_name=review.repo,
        issue_number=review.pr_number,
        branch_name=review.head_branch,
        checkout_existing_branch=True,
        auth_token=push_token,
    )
    async with sandbox as worktree_path:
        policy = load_repo_policy(worktree_path)
        effective_max_diff = policy.max_diff_lines or config.MAX_DIFF_LINES
        tools = SandboxToolRegistry(
            worktree_root=worktree_path,
            test_timeout_seconds=config.TEST_TIMEOUT_SECONDS,
            extra_protected_paths=policy.extra_protected_paths,
            test_command=policy.test_command,
            lint_command=policy.lint_command,
        )

        # --- Review-Fix Stage ---
        _notify(
            f"Addressing {len(review.inline_comments)} audit finding(s) "
            f"on PR #{review.pr_number}..."
        )
        repo_tree = await _build_repo_tree_snippet(tools)
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": _append_custom_instructions(_build_review_fix_system_prompt(), policy),
            },
            {"role": "user", "content": _format_review_prompt(review, repo_tree=repo_tree)},
        ]
        patch_model, tokens_fix, calls_fix = await _run_agent_loop(
            llm_client=client,
            tools=tools,
            messages=messages,
            allowed_tools=REVIEW_FIX_TOOLS,
            max_iterations=config.MAX_PATCH_ITERATIONS,
            stage="review_fix",
            trace_id=trace_id,
            response_model=PatchOutcome,
        )
        total_tokens += tokens_fix
        tool_calls_count += calls_fix
        if isinstance(patch_model, PatchOutcome):
            patch = patch_model

        # --- Hard Programmatic Verification Gate (+ optional self-heal) ---
        _notify("Running deterministic verification gate on review-fix patch...")
        verification = await verify_worktree(
            worktree_path=worktree_path,
            sandbox=sandbox,
            tools=tools,
            repro_test_file=None,
            max_diff_lines=effective_max_diff,
            base_ref="HEAD",
            extra_protected_paths=policy.extra_protected_paths,
        )
        if not verification.passed and config.MAX_SELF_HEAL_ATTEMPTS > 0:
            verification, patch, heal_tokens, heal_calls = await _attempt_self_heal(
                worktree_path=worktree_path,
                sandbox=sandbox,
                tools=tools,
                llm_client=client,
                messages=messages,
                allowed_tools=REVIEW_FIX_TOOLS,
                base_stage="review_fix",
                trace_id=trace_id,
                repro_test_file=None,
                config=config,
                max_diff_lines=effective_max_diff,
                extra_protected_paths=policy.extra_protected_paths,
                verification=verification,
                patch=patch,
                notify=_notify,
                base_ref="HEAD",
            )
            total_tokens += heal_tokens
            tool_calls_count += heal_calls

        elapsed = time.monotonic() - start_time
        next_round = review.existing_agent_push_count + 1

        if verification.passed:
            if not dry_run:
                _notify(f"Verification passed! Pushing review-fix round {next_round}...")
                commit_msg = (
                    f"fix(review): address audit feedback on PR #{review.pr_number} "
                    f"{AGENT_REVIEW_FIX_MARKER}"
                )
                await sandbox.commit_and_push(
                    commit_msg,
                    branch_name=review.head_branch,
                    push_token=push_token,
                )
                if gh is not None:
                    effective_patch = patch or PatchOutcome(
                        fix_summary=f"Addressed review #{review.review_id} findings.",
                        modified_files=[],
                        root_cause_explanation="Applied requested audit fixes.",
                        verification_notes="Passed programmatic verification gate.",
                    )
                    for comment in review.inline_comments:
                        try:
                            await gh.reply_to_review_comment(
                                review.owner,
                                review.repo,
                                review.pr_number,
                                comment.comment_id,
                                (
                                    f"Addressed in automated review-fix round {next_round}: "
                                    f"{effective_patch.fix_summary} (`pytest` and `ruff` verified)."
                                ),
                            )
                        except Exception as exc:
                            logger.warning(
                                "Failed to reply to review comment %d on PR #%d: %s",
                                comment.comment_id,
                                review.pr_number,
                                exc,
                            )

                    await gh.post_issue_comment(
                        review.owner,
                        review.repo,
                        review.pr_number,
                        _format_review_fix_summary_comment(
                            review,
                            effective_patch,
                            verification,
                            round_number=next_round,
                            max_rounds=config.MAX_REVIEW_ROUNDS,
                            total_tokens=total_tokens,
                            tool_calls_count=tool_calls_count,
                            elapsed_seconds=elapsed,
                            trace_id=trace_id,
                        ),
                    )
            return _record_and_return(
                ResolutionResult(
                    mode="review_fix",
                    target_number=review.pr_number,
                    success=True,
                    branch_name=review.head_branch,
                    trace_id=trace_id,
                    pr_url=pr_url,
                    patch=patch,
                    verification=verification,
                    total_tokens=total_tokens,
                    tool_calls_count=tool_calls_count,
                    elapsed_seconds=elapsed,
                )
            )

        if not dry_run and gh is not None:
            await gh.post_issue_comment(
                review.owner,
                review.repo,
                review.pr_number,
                _format_failure_comment(
                    f"PR #{review.pr_number}",
                    "Review-Fix Verification Gate",
                    verification.failure_reasons,
                    trace_id,
                ),
            )

        return _record_and_return(
            ResolutionResult(
                mode="review_fix",
                target_number=review.pr_number,
                success=False,
                branch_name=review.head_branch,
                trace_id=trace_id,
                pr_url=pr_url,
                patch=patch,
                verification=verification,
                total_tokens=total_tokens,
                tool_calls_count=tool_calls_count,
                elapsed_seconds=elapsed,
            )
        )

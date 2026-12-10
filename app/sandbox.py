"""Async git worktree sandbox lifecycle and branch management (new or existing PR branch)."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import shutil
import uuid
from pathlib import Path
from types import TracebackType

logger = logging.getLogger(__name__)

_TRANSIENT_ARTIFACT_PARTS = frozenset({".venv", ".pytest_cache", ".ruff_cache", "__pycache__"})


def _is_transient_artifact(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    if any(part in _TRANSIENT_ARTIFACT_PARTS for part in parts):
        return True
    return rel_path.endswith((".pyc", ".pyo"))


class SandboxError(RuntimeError):
    """Raised when a git worktree operation fails."""


async def run_git(cwd: Path, *args: str) -> tuple[int, str, str]:
    """Execute a git command asynchronously without interactive prompts."""
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stdout_bytes, stderr_bytes = await proc.communicate()
    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")
    return proc.returncode or 0, stdout, stderr


async def _build_auth_git_args(cwd: Path, token: str) -> list[str]:
    """Build ephemeral git `-c` auth header args for HTTPS GitHub remotes without writing disk."""
    if not token:
        return []
    rc, remote_url, _ = await run_git(cwd, "remote", "get-url", "origin")
    if rc != 0 or not remote_url.strip().startswith("https://github.com/"):
        return []
    raw_creds = f"x-access-token:{token}".encode()
    encoded = base64.b64encode(raw_creds).decode("ascii")
    # Reset any existing extraheader (e.g. from actions/checkout) before setting ours
    return [
        "-c",
        "http.https://github.com/.extraheader=",
        "-c",
        f"http.https://github.com/.extraheader=AUTHORIZATION: basic {encoded}",
    ]


class WorktreeSandbox:
    """Async context manager that isolates issue or PR review work inside a temporary worktree."""

    def __init__(
        self,
        repo_root: Path,
        worktree_base_dir: Path,
        repo_name: str,
        issue_number: int,
        branch_name: str | None = None,
        *,
        checkout_existing_branch: bool = False,
        auth_token: str = "",
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.worktree_base_dir = Path(worktree_base_dir).resolve()
        self.repo_name = repo_name
        self.issue_number = issue_number
        self.checkout_existing_branch = checkout_existing_branch
        self.auth_token = auth_token
        self.branch_name = branch_name or f"fix/issue-{issue_number}"
        self.worktree_path: Path | None = None
        self._venv_symlinked = False

    async def __aenter__(self) -> Path:
        self.worktree_base_dir.mkdir(parents=True, exist_ok=True)
        short_uuid = uuid.uuid4().hex[:8]
        safe_repo = "".join(c if c.isalnum() or c in "-_" else "-" for c in self.repo_name)
        prefix = "pr" if self.checkout_existing_branch else "issue"
        candidate_path = (
            self.worktree_base_dir / f"{safe_repo}-{prefix}-{self.issue_number}-{short_uuid}"
        )

        if self.checkout_existing_branch:
            auth_args = await _build_auth_git_args(self.repo_root, self.auth_token)
            rc_fetch, fetch_out, fetch_err = await run_git(
                self.repo_root,
                *auth_args,
                "fetch",
                "origin",
                self.branch_name,
            )
            if rc_fetch != 0:
                raise SandboxError(
                    f"Failed to fetch origin/{self.branch_name}: {fetch_err or fetch_out}"
                )

            rc, stdout, stderr = await run_git(
                self.repo_root,
                "worktree",
                "add",
                "-B",
                self.branch_name,
                str(candidate_path),
                f"origin/{self.branch_name}",
            )
            if rc != 0 and "already used by worktree" in (stderr or stdout).lower():
                # Fallback to detached HEAD if branch_name is currently checked out in repo_root
                rc, stdout, stderr = await run_git(
                    self.repo_root,
                    "worktree",
                    "add",
                    "--detach",
                    str(candidate_path),
                    f"origin/{self.branch_name}",
                )
            elif rc == 0:
                await run_git(
                    candidate_path,
                    "branch",
                    "--set-upstream-to",
                    f"origin/{self.branch_name}",
                    self.branch_name,
                )
            if rc != 0:
                raise SandboxError(
                    f"Failed to checkout existing PR branch {self.branch_name} "
                    f"at {candidate_path}: {stderr or stdout}"
                )
        else:
            rc, stdout, stderr = await run_git(
                self.repo_root,
                "worktree",
                "add",
                "-B",
                self.branch_name,
                str(candidate_path),
                "HEAD",
            )
            if rc != 0 and "already used by worktree" in (stderr or stdout).lower():
                rc, stdout, stderr = await run_git(
                    self.repo_root,
                    "worktree",
                    "add",
                    "--detach",
                    str(candidate_path),
                    "HEAD",
                )
            if rc != 0:
                raise SandboxError(
                    f"Failed to create git worktree at {candidate_path}: {stderr or stdout}"
                )

        self.worktree_path = candidate_path.resolve()

        source_venv = self.repo_root / ".venv"
        target_venv = self.worktree_path / ".venv"
        if source_venv.exists() and not target_venv.exists():
            os.symlink(source_venv, target_venv)
            self._venv_symlinked = True

        return self.worktree_path

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self.worktree_path is None:
            return

        worktree = self.worktree_path
        try:
            target_venv = worktree / ".venv"
            if self._venv_symlinked and target_venv.is_symlink():
                target_venv.unlink(missing_ok=True)

            rc, stdout, stderr = await run_git(
                self.repo_root,
                "worktree",
                "remove",
                "--force",
                str(worktree),
            )
            if rc != 0:
                logger.warning(
                    "git worktree remove failed for %s: %s",
                    worktree,
                    stderr or stdout,
                )
        finally:
            if worktree.exists():
                shutil.rmtree(worktree, ignore_errors=True)
            await run_git(self.repo_root, "worktree", "prune")
            self.worktree_path = None
            self._venv_symlinked = False

    def _require_active_path(self) -> Path:
        if self.worktree_path is None:
            raise SandboxError("WorktreeSandbox is not active; enter the context manager first.")
        return self.worktree_path

    async def get_diff_stats(self, base_ref: str = "HEAD") -> tuple[int, list[str]]:
        """Return (total_added_plus_deleted_lines, changed_file_paths) against base_ref."""
        worktree = self._require_active_path()
        rc, stdout, stderr = await run_git(worktree, "diff", "--numstat", base_ref)
        if rc != 0:
            raise SandboxError(f"git diff --numstat {base_ref} failed: {stderr or stdout}")

        total_lines = 0
        changed_files: list[str] = []
        seen: set[str] = set()

        for line in stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            added_str, deleted_str, rel_path = parts[0], parts[1], parts[2]
            if _is_transient_artifact(rel_path):
                continue
            if added_str.isdigit():
                total_lines += int(added_str)
            if deleted_str.isdigit():
                total_lines += int(deleted_str)
            if rel_path not in seen:
                seen.add(rel_path)
                changed_files.append(rel_path)

        # Also account for untracked files created in the worktree (excluding .venv)
        rc_u, untracked_out, _ = await run_git(
            worktree, "ls-files", "--others", "--exclude-standard"
        )
        if rc_u == 0:
            for rel_path in untracked_out.splitlines():
                rel_path = rel_path.strip()
                if not rel_path or _is_transient_artifact(rel_path):
                    continue
                if rel_path not in seen:
                    seen.add(rel_path)
                    changed_files.append(rel_path)
                file_path = worktree / rel_path
                if file_path.is_file() and not file_path.is_symlink():
                    try:
                        content = file_path.read_text(encoding="utf-8", errors="replace")
                        total_lines += len(content.splitlines())
                    except OSError:
                        pass

        return total_lines, changed_files

    async def commit_and_push(
        self,
        commit_message: str,
        branch_name: str | None = None,
        push_token: str = "",
        *,
        allow_force_push: bool = False,
    ) -> None:
        """Stage all non-.venv changes, commit, and push the branch to origin."""
        worktree = self._require_active_path()
        target_branch = branch_name or self.branch_name

        rc, stdout, stderr = await run_git(worktree, "add", "-A")
        if rc != 0:
            raise SandboxError(f"git add failed: {stderr or stdout}")

        # Ensure symlinked .venv and transient tool caches are never committed
        await run_git(
            worktree,
            "reset",
            "-q",
            "HEAD",
            "--",
            ".venv",
            ".pytest_cache",
            ".ruff_cache",
        )
        # Also unstage any nested __pycache__ or *.pyc files if repo lacks .gitignore
        rc_s, staged_out, _ = await run_git(worktree, "diff", "--cached", "--name-only")
        if rc_s == 0:
            bad_staged = [
                p.strip()
                for p in staged_out.splitlines()
                if p.strip() and _is_transient_artifact(p.strip())
            ]
            if bad_staged:
                await run_git(worktree, "reset", "-q", "HEAD", "--", *bad_staged)

        rc, stdout, stderr = await run_git(worktree, "commit", "-m", commit_message)
        if rc != 0:
            raise SandboxError(f"git commit failed: {stderr or stdout}")

        effective_token = push_token or self.auth_token
        auth_args = await _build_auth_git_args(worktree, effective_token)
        rc, stdout, stderr = await run_git(
            worktree,
            *auth_args,
            "push",
            "-u",
            "origin",
            f"HEAD:refs/heads/{target_branch}",
        )
        if (
            rc != 0
            and allow_force_push
            and target_branch.startswith("fix/issue-")
            and any(
                hint in (stderr or stdout).lower()
                for hint in ("non-fast-forward", "fetch first", "rejected")
            )
        ):
            logger.info(
                "Remote branch %s diverged from fresh fix branch; force-updating fix branch.",
                target_branch,
            )
            rc, stdout, stderr = await run_git(
                worktree,
                *auth_args,
                "push",
                "--force",
                "-u",
                "origin",
                f"HEAD:refs/heads/{target_branch}",
            )
        if rc != 0:
            raise SandboxError(f"git push failed: {stderr or stdout}")

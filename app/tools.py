"""Path-jailed filesystem, search, patch, test, and lint tools for the agent sandbox."""

from __future__ import annotations

import ast
import asyncio
import fnmatch
import os
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

MAX_READ_LINES = 180
MAX_SEARCH_MATCHES = 40
MAX_CMD_OUTPUT_CHARS = 4000


def _normalize_rel_posix(rel_path: str | Path) -> str:
    posix = Path(rel_path).as_posix()
    while posix.startswith("./"):
        posix = posix[2:]
    return posix.lstrip("/")


def is_protected_path(
    rel_path: str | Path,
    extra_protected_paths: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """Return True if the relative path matches a built-in or repo-policy protected path."""
    normalized = _normalize_rel_posix(rel_path)
    if not normalized:
        return False

    parts = Path(normalized).parts
    basename = parts[-1] if parts else ""

    if basename.startswith(".env"):
        return True

    if parts[0] == ".git":
        return True

    if len(parts) >= 2 and parts[0] == ".github" and parts[1] == "workflows":
        return True

    if normalized in {
        "pyproject.toml",
        "uv.lock",
        ".issue-resolver.yml",
        ".issue-resolver.yaml",
    }:
        return True

    for pattern in extra_protected_paths or ():
        clean_pat = _normalize_rel_posix(pattern)
        if not clean_pat:
            continue
        if clean_pat.endswith("/**"):
            prefix = clean_pat[:-3].rstrip("/")
            if normalized == prefix or normalized.startswith(f"{prefix}/"):
                return True
        elif fnmatch.fnmatch(normalized, clean_pat) or normalized == clean_pat:
            return True

    return False


def _truncate_output(text: str, limit: int = MAX_CMD_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2 - 40
    return f"{text[:half]}\n\n... [truncated {len(text) - limit} chars] ...\n\n{text[-half:]}"


class SandboxToolRegistry:
    """Path-jailed tool surface exposed to the LLM during issue resolution."""

    def __init__(
        self,
        worktree_root: Path,
        test_timeout_seconds: int = 45,
        read_only_paths: set[str] | None = None,
        extra_protected_paths: list[str] | None = None,
        test_command: list[str] | None = None,
        lint_command: list[str] | None = None,
    ) -> None:
        self.worktree_root = Path(worktree_root).resolve()
        self.test_timeout_seconds = test_timeout_seconds
        self.read_only_paths: set[str] = {
            _normalize_rel_posix(p) for p in (read_only_paths or set())
        }
        self.extra_protected_paths: list[str] = list(extra_protected_paths or [])
        self.test_command: list[str] | None = list(test_command) if test_command else None
        self.lint_command: list[str] | None = list(lint_command) if lint_command else None

    def resolve_jailed_path(self, rel_path: str) -> Path:
        """Resolve a path strictly inside worktree_root or raise PermissionError."""
        if not rel_path or "\x00" in rel_path:
            raise PermissionError(f"Invalid path: {rel_path!r}")

        candidate = Path(rel_path)
        if candidate.is_absolute():
            target = candidate.resolve()
        else:
            target = (self.worktree_root / candidate).resolve()

        if self.worktree_root not in target.parents and target != self.worktree_root:
            raise PermissionError(
                f"Path escape denied: {rel_path!r} resolves outside {self.worktree_root}"
            )
        return target

    def _assert_writable(self, rel_path: str) -> Path:
        target = self.resolve_jailed_path(rel_path)
        rel_posix = target.relative_to(self.worktree_root).as_posix()
        if is_protected_path(rel_posix, self.extra_protected_paths):
            raise PermissionError(f"Write blocked for protected path: {rel_posix}")
        if rel_posix in self.read_only_paths:
            raise PermissionError(
                f"Write blocked: {rel_posix} is locked during this stage "
                "(do not modify or weaken the reproduction test)."
            )
        return target

    def _atomic_write_text(self, target: Path, content: str) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp_patch_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    async def _run_subprocess(
        self,
        cmd: list[str],
        timeout: int | None = None,
    ) -> tuple[int, str]:
        env = os.environ.copy()
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        venv_dir = self.worktree_root / ".venv"
        if venv_dir.exists():
            env["VIRTUAL_ENV"] = str(venv_dir)
            venv_bin = str(venv_dir / "bin")
            env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(self.worktree_root),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        effective_timeout = timeout or self.test_timeout_seconds
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=effective_timeout,
            )
        except TimeoutError:
            proc.kill()
            await proc.communicate()
            return 124, f"Command timed out after {effective_timeout}s: {' '.join(cmd)}"

        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace")
        combined = stdout
        if stderr:
            combined = f"{stdout}\n{stderr}".strip() if stdout else stderr
        return proc.returncode or 0, combined

    async def search_symbol(self, query: str, file_glob: str | None = None) -> str:
        """Search for a symbol or text pattern inside the worktree (max 40 matches)."""
        if not query.strip():
            raise ValueError("query must not be empty")

        if shutil.which("rg"):
            cmd = ["rg", "-n", "--max-count", str(MAX_SEARCH_MATCHES)]
            if file_glob:
                cmd.extend(["-g", file_glob])
            cmd.extend(["--", query, "."])
            rc, output = await self._run_subprocess(cmd, timeout=15)
            if rc == 1 and not output:
                return f"No matches found for {query!r}."
            lines = output.splitlines()[:MAX_SEARCH_MATCHES]
            if not lines:
                return f"No matches found for {query!r}."
            return _truncate_output("\n".join(lines))

        # Portable fallback when ripgrep is not installed (supports regex or literal queries)
        try:
            pattern = re.compile(query)
        except re.error:
            pattern = re.compile(re.escape(query))

        files_text = await self.list_files(".")
        matches: list[str] = []
        for rel in files_text.splitlines():
            rel = rel.strip()
            if not rel:
                continue
            if file_glob and not fnmatch.fnmatch(rel, file_glob) and not fnmatch.fnmatch(
                Path(rel).name, file_glob
            ):
                continue
            try:
                target = self.resolve_jailed_path(rel)
                if not target.is_file():
                    continue
                content = target.read_text(encoding="utf-8", errors="replace")
            except (PermissionError, OSError):
                continue
            for idx, line in enumerate(content.splitlines(), start=1):
                if pattern.search(line):
                    matches.append(f"{rel}:{idx}:{line}")
                    if len(matches) >= MAX_SEARCH_MATCHES:
                        return _truncate_output("\n".join(matches))

        if not matches:
            return f"No matches found for {query!r}."
        return _truncate_output("\n".join(matches))

    async def read_file_lines(self, file_path: str, start_line: int, end_line: int) -> str:
        """Read up to 180 lines from a jailed file with 1-based line numbers."""
        target = self.resolve_jailed_path(file_path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {file_path}")
        if start_line < 1:
            raise ValueError("start_line must be >= 1")
        if end_line < start_line:
            raise ValueError("end_line must be >= start_line")

        capped_end = min(end_line, start_line + MAX_READ_LINES - 1)
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        if start_line > total:
            return f"File {file_path} has only {total} lines (requested start_line={start_line})."

        actual_end = min(capped_end, total)
        rendered = [
            f"{line_no:>4} | {lines[line_no - 1]}" for line_no in range(start_line, actual_end + 1)
        ]
        header = f"--- {file_path} (lines {start_line}-{actual_end} of {total}) ---"
        if capped_end < end_line and capped_end < total:
            header += f" [capped to {MAX_READ_LINES} lines]"
        return "\n".join([header, *rendered])

    async def list_files(self, sub_dir: str = ".") -> str:
        """List tracked and non-ignored files under sub_dir via git ls-files."""
        target = self.resolve_jailed_path(sub_dir)
        rel_sub = target.relative_to(self.worktree_root).as_posix()
        pathspec = ["."] if rel_sub in {"", "."} else [rel_sub]

        rc_tracked, tracked_out = await self._run_subprocess(
            ["git", "ls-files", "--", *pathspec], timeout=15
        )
        rc_others, others_out = await self._run_subprocess(
            ["git", "ls-files", "--others", "--exclude-standard", "--", *pathspec], timeout=15
        )
        files: set[str] = set()
        if rc_tracked == 0:
            files.update(line.strip() for line in tracked_out.splitlines() if line.strip())
        if rc_others == 0:
            files.update(line.strip() for line in others_out.splitlines() if line.strip())

        ignored_parts = {".venv", ".pytest_cache", ".ruff_cache", "__pycache__"}
        filtered = sorted(
            f
            for f in files
            if not any(part in ignored_parts for part in Path(f).parts)
            and not f.endswith((".pyc", ".pyo"))
        )
        return "\n".join(filtered) if filtered else "(no files found)"

    async def apply_search_replace(self, file_path: str, old_str: str, new_str: str) -> str:
        """Replace a single exact match of old_str with new_str atomically."""
        target = self._assert_writable(file_path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {file_path}")
        if not old_str:
            raise ValueError("old_str must not be empty")

        content = target.read_text(encoding="utf-8")
        occurrences = content.count(old_str)
        if occurrences == 0:
            raise ValueError(
                f"Target snippet not found in {file_path} — read the file lines first "
                "and provide an exact match."
            )
        if occurrences > 1:
            raise ValueError(
                f"Ambiguous match ({occurrences} occurrences) in {file_path} — "
                "include more surrounding context lines."
            )

        updated = content.replace(old_str, new_str, 1)
        self._atomic_write_text(target, updated)
        return f"Successfully updated {file_path}."

    async def create_test_file(self, file_path: str, content: str) -> str:
        """Create a Python test file under tests/ after verifying AST syntax."""
        target = self._assert_writable(file_path)
        rel_posix = target.relative_to(self.worktree_root).as_posix()
        if not rel_posix.startswith("tests/") or not rel_posix.endswith(".py"):
            raise ValueError(
                f"Test files must start with 'tests/' and end with '.py' (got: {rel_posix!r})"
            )

        try:
            ast.parse(content, filename=rel_posix)
        except SyntaxError as exc:
            raise SyntaxError(
                f"Invalid Python syntax in {rel_posix} at line {exc.lineno}: {exc.msg}"
            ) from exc

        self._atomic_write_text(target, content)
        return f"Created test file {rel_posix} ({len(content.splitlines())} lines)."

    def _validate_target_path(self, target_spec: str) -> str:
        if not target_spec or target_spec.startswith("-"):
            raise ValueError(f"Invalid target path: {target_spec!r}")
        file_part = target_spec.split("::", 1)[0]
        self.resolve_jailed_path(file_part)
        return target_spec

    def _uv_exec_prefix(self) -> list[str]:
        venv_dir = self.worktree_root / ".venv"
        if venv_dir.exists():
            return ["uv", "run", "--no-project"]
        return ["uv", "run"]

    async def run_pytest_raw(self, test_target: str = "tests/") -> tuple[int, str]:
        """Run pytest (or repo-configured test_command) inside the worktree."""
        safe_target = self._validate_target_path(test_target)
        if self.test_command:
            if any("{target}" in part for part in self.test_command):
                cmd = [part.replace("{target}", safe_target) for part in self.test_command]
            elif safe_target in {"tests", "tests/", "."}:
                cmd = list(self.test_command)
            else:
                cmd = [*self.test_command, safe_target]
        else:
            cmd = [
                *self._uv_exec_prefix(),
                "pytest",
                safe_target,
                "-q",
                "--tb=short",
                "-p",
                "no:cacheprovider",
            ]
        rc, output = await self._run_subprocess(cmd, timeout=self.test_timeout_seconds)
        return rc, _truncate_output(output)

    async def run_pytest(self, test_target: str = "tests/") -> str:
        """Execute pytest (or repo-configured test_command) inside the worktree."""
        rc, output = await self.run_pytest_raw(test_target)
        return f"exit_code={rc}\n{output}"

    async def run_ruff_raw(self, target: str = ".") -> tuple[int, str]:
        """Run ruff check (or repo-configured lint_command) inside the worktree."""
        safe_target = self._validate_target_path(target)
        if self.lint_command:
            if any("{target}" in part for part in self.lint_command):
                cmd = [part.replace("{target}", safe_target) for part in self.lint_command]
            else:
                cmd = list(self.lint_command)
        else:
            cmd = [*self._uv_exec_prefix(), "ruff", "check", "--no-cache", safe_target]
        rc, output = await self._run_subprocess(cmd, timeout=self.test_timeout_seconds)
        return rc, _truncate_output(output)

    async def run_ruff(self, target: str = ".") -> str:
        """Execute uv run ruff check inside the worktree."""
        rc, output = await self.run_ruff_raw(target)
        return f"exit_code={rc}\n{output}"

    async def get_git_diff(self, file_path: str | None = None) -> str:
        """Return the cumulative git diff against HEAD plus any new untracked files."""
        cmd = ["git", "diff", "HEAD"]
        untracked_cmd = ["git", "ls-files", "--others", "--exclude-standard"]
        if file_path:
            target = self.resolve_jailed_path(file_path)
            rel_posix = target.relative_to(self.worktree_root).as_posix()
            cmd.extend(["--", rel_posix])
            untracked_cmd.extend(["--", rel_posix])

        rc, diff_out = await self._run_subprocess(cmd, timeout=15)
        if rc != 0:
            raise OSError(f"git diff failed (exit_code={rc}): {diff_out}")

        rc_u, untracked_out = await self._run_subprocess(untracked_cmd, timeout=15)
        ignored_parts = {".venv", ".pytest_cache", ".ruff_cache", "__pycache__"}
        untracked_files: list[str] = []
        if rc_u == 0:
            for line in untracked_out.splitlines():
                rel = line.strip()
                if (
                    rel
                    and not any(part in ignored_parts for part in Path(rel).parts)
                    and not rel.endswith((".pyc", ".pyo"))
                ):
                    untracked_files.append(rel)

        sections: list[str] = []
        if diff_out.strip():
            sections.append(diff_out.strip())
        if untracked_files:
            untracked_lines = ["--- New untracked files ---"]
            for rel in sorted(untracked_files):
                try:
                    n_lines = len(
                        (self.worktree_root / rel)
                        .read_text(encoding="utf-8", errors="replace")
                        .splitlines()
                    )
                    untracked_lines.append(f"+ {rel} ({n_lines} lines)")
                except OSError:
                    untracked_lines.append(f"+ {rel}")
            sections.append("\n".join(untracked_lines))

        if not sections:
            return "(no changes against HEAD)"
        return _truncate_output("\n\n".join(sections))

    def openai_tool_schemas(self, allowed_tools: set[str] | None = None) -> list[dict[str, Any]]:
        """Return OpenAI-compatible function tool definitions."""
        all_tools: list[dict[str, Any]] = [
            {
                "type": "function",
                "function": {
                    "name": "search_symbol",
                    "description": (
                        "Search for a symbol or text pattern in the repository using ripgrep."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "Search pattern or symbol."},
                            "file_glob": {
                                "type": "string",
                                "description": "Optional glob filter (e.g. '*.py').",
                            },
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file_lines",
                    "description": "Read up to 180 lines from a file with 1-based line numbers.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "file_path": {"type": "string"},
                            "start_line": {"type": "integer", "minimum": 1},
                            "end_line": {"type": "integer", "minimum": 1},
                        },
                        "required": ["file_path", "start_line", "end_line"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "list_files",
                    "description": (
                        "List tracked and non-ignored repository files under a directory."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "sub_dir": {
                                "type": "string",
                                "default": ".",
                                "description": "Relative directory path to list.",
                            },
                        },
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "apply_search_replace",
                    "description": (
                        "Replace a single exact match of old_str with new_str in a file."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "file_path": {"type": "string"},
                            "old_str": {"type": "string"},
                            "new_str": {"type": "string"},
                        },
                        "required": ["file_path", "old_str", "new_str"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "create_test_file",
                    "description": "Create a syntactically valid Python test file under tests/.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "file_path": {
                                "type": "string",
                                "description": "Must start with 'tests/' and end with '.py'.",
                            },
                            "content": {"type": "string"},
                        },
                        "required": ["file_path", "content"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_pytest",
                    "description": (
                        "Run pytest on a test file, test node, or directory inside the sandbox."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "test_target": {
                                "type": "string",
                                "default": "tests/",
                            },
                        },
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_ruff",
                    "description": "Run ruff lint checks inside the sandbox.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "target": {
                                "type": "string",
                                "default": ".",
                            },
                        },
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_git_diff",
                    "description": (
                        "Inspect the current cumulative git diff against HEAD "
                        "(plus newly created untracked files) before finalizing."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "file_path": {
                                "type": "string",
                                "description": "Optional relative file path to scope the diff.",
                            },
                        },
                        "additionalProperties": False,
                    },
                },
            },
        ]

        if allowed_tools is None:
            return all_tools
        return [t for t in all_tools if t["function"]["name"] in allowed_tools]

    async def dispatch(self, name: str, arguments: dict[str, Any]) -> str:
        """Dispatch a tool call by name and return string output or an actionable error."""
        handlers: dict[str, Callable[..., Awaitable[str]]] = {
            "search_symbol": self.search_symbol,
            "read_file_lines": self.read_file_lines,
            "list_files": self.list_files,
            "apply_search_replace": self.apply_search_replace,
            "create_test_file": self.create_test_file,
            "run_pytest": self.run_pytest,
            "run_ruff": self.run_ruff,
            "get_git_diff": self.get_git_diff,
        }
        handler = handlers.get(name)
        if handler is None:
            return f"ERROR: Unknown tool {name!r}"
        try:
            return await handler(**arguments)
        except (
            PermissionError,
            ValueError,
            FileNotFoundError,
            SyntaxError,
            TypeError,
            OSError,
        ) as exc:
            return f"ERROR ({type(exc).__name__}): {exc}"

"""Tests for path-jailed SandboxToolRegistry security and patching semantics."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.tools import SandboxToolRegistry


def _setup_worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init"], cwd=wt, check=True, capture_output=True)
    (wt / "src").mkdir()
    (wt / "src" / "math_ops.py").write_text(
        "def inc(x: int) -> int:\n"
        "    return x + 1\n"
        "\n"
        "def dup(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    (wt / ".github" / "workflows").mkdir(parents=True)
    (wt / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
    (wt / ".env").write_text("SECRET=123\n", encoding="utf-8")
    (wt / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=wt, check=True, capture_output=True)
    return wt


async def test_path_traversal_rejected(tmp_path: Path) -> None:
    wt = _setup_worktree(tmp_path)
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")

    registry = SandboxToolRegistry(wt)

    with pytest.raises(PermissionError):
        await registry.read_file_lines("../secret.txt", 1, 10)

    with pytest.raises(PermissionError):
        await registry.apply_search_replace("../secret.txt", "top-secret", "pwned")

    with pytest.raises(PermissionError):
        await registry.read_file_lines(str(outside), 1, 5)

    with pytest.raises(PermissionError):
        await registry.list_files("..")


async def test_protected_file_writes_blocked(tmp_path: Path) -> None:
    wt = _setup_worktree(tmp_path)
    registry = SandboxToolRegistry(wt)

    with pytest.raises(PermissionError, match="protected path"):
        await registry.apply_search_replace(".github/workflows/ci.yml", "CI", "HACKED")

    with pytest.raises(PermissionError, match="protected path"):
        await registry.apply_search_replace(".env", "123", "456")

    with pytest.raises(PermissionError, match="protected path"):
        await registry.apply_search_replace("pyproject.toml", "demo", "hijacked")

    # Dispatch catches PermissionError and returns actionable error text to the LLM
    msg = await registry.dispatch(
        "apply_search_replace",
        {"file_path": ".github/workflows/ci.yml", "old_str": "CI", "new_str": "HACKED"},
    )
    assert msg.startswith("ERROR (PermissionError):")


async def test_apply_search_replace_zero_and_multi_match_fail_fast(tmp_path: Path) -> None:
    wt = _setup_worktree(tmp_path)
    registry = SandboxToolRegistry(wt)

    # Zero matches
    with pytest.raises(ValueError, match="not found"):
        await registry.apply_search_replace(
            "src/math_ops.py",
            "return x + 999",
            "return x + 2",
        )

    # Multiple (ambiguous) matches
    with pytest.raises(ValueError, match="Ambiguous match"):
        await registry.apply_search_replace(
            "src/math_ops.py",
            "return x + 1",
            "return x + 2",
        )

    # Exact single match with surrounding context succeeds atomically
    result = await registry.apply_search_replace(
        "src/math_ops.py",
        "def dup(x: int) -> int:\n    return x + 1",
        "def dup(x: int) -> int:\n    return x * 2",
    )
    assert "Successfully updated" in result
    updated = (wt / "src" / "math_ops.py").read_text(encoding="utf-8")
    assert "return x * 2" in updated
    assert updated.count("return x + 1") == 1


async def test_create_test_file_enforces_path_and_ast_syntax(tmp_path: Path) -> None:
    wt = _setup_worktree(tmp_path)
    registry = SandboxToolRegistry(wt)

    with pytest.raises(ValueError, match="tests/"):
        await registry.create_test_file("src/test_bad.py", "def test_x():\n    assert True\n")

    with pytest.raises(SyntaxError):
        await registry.create_test_file("tests/test_broken.py", "def test_x(:\n    pass\n")

    ok = await registry.create_test_file(
        "tests/test_valid.py",
        "def test_valid() -> None:\n    assert 1 + 1 == 2\n",
    )
    assert "Created test file tests/test_valid.py" in ok
    assert (wt / "tests" / "test_valid.py").is_file()


async def test_read_list_and_search(tmp_path: Path) -> None:
    wt = _setup_worktree(tmp_path)
    registry = SandboxToolRegistry(wt)

    listed = await registry.list_files(".")
    assert "src/math_ops.py" in listed

    snippet = await registry.read_file_lines("src/math_ops.py", 1, 2)
    assert "   1 | def inc(x: int) -> int:" in snippet
    assert "   2 |     return x + 1" in snippet

    search_out = await registry.search_symbol("def dup", file_glob="*.py")
    assert "math_ops.py" in search_out
    assert "def dup" in search_out

    # Regex query and missing query
    regex_out = await registry.search_symbol(r"def (inc|dup)", file_glob="*.py")
    assert "def inc" in regex_out
    assert "def dup" in regex_out
    assert "No matches found" in await registry.search_symbol("nonexistent_symbol_xyz")


async def test_symlink_escape_readonly_lock_and_dot_git_protection(tmp_path: Path) -> None:
    wt = _setup_worktree(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("sensitive", encoding="utf-8")
    (wt / "escape_link.txt").symlink_to(outside)
    (wt / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (wt / ".env.local").write_text("KEY=1\n", encoding="utf-8")
    (wt / "tests").mkdir()
    (wt / "tests" / "test_repro.py").write_text("def test_r():\n    assert False\n")

    registry = SandboxToolRegistry(wt, read_only_paths={"tests/test_repro.py"})

    # Symlink escaping worktree_root must raise PermissionError
    with pytest.raises(PermissionError):
        await registry.read_file_lines("escape_link.txt", 1, 5)

    # Additional protected paths
    for protected in ("uv.lock", ".env.local", ".git/config"):
        with pytest.raises(PermissionError, match="protected path"):
            await registry.apply_search_replace(protected, "x", "y")

    # Path traversal and .env inside create_test_file
    with pytest.raises(PermissionError):
        await registry.create_test_file("tests/../../evil.py", "assert True\n")
    with pytest.raises(PermissionError, match="protected path"):
        await registry.create_test_file("tests/.env.py", "assert True\n")

    # Locked reproduction test cannot be modified or overwritten in Stage 2
    with pytest.raises(PermissionError, match="locked"):
        await registry.apply_search_replace("tests/test_repro.py", "assert False", "assert True")
    with pytest.raises(PermissionError, match="locked"):
        await registry.create_test_file("tests/test_repro.py", "def test_r():\n    assert True\n")


async def test_read_line_cap_dispatch_errors_and_pytest_timeout(tmp_path: Path) -> None:
    wt = _setup_worktree(tmp_path)
    big_file = wt / "src" / "big.py"
    big_file.write_text("\n".join(f"x_{i} = {i}" for i in range(1, 251)), encoding="utf-8")

    # Symlink project .venv so uv run --no-sync pytest executes offline cleanly
    project_venv = Path(__file__).resolve().parent.parent / ".venv"
    if project_venv.exists():
        (wt / ".venv").symlink_to(project_venv)
    (wt / "tests").mkdir()
    (wt / "tests" / "test_slow.py").write_text(
        "import time\n\n\ndef test_hang() -> None:\n    time.sleep(5)\n    assert True\n",
        encoding="utf-8",
    )

    registry = SandboxToolRegistry(wt, test_timeout_seconds=1)

    capped = await registry.read_file_lines("src/big.py", 1, 250)
    assert "[capped to 180 lines]" in capped
    assert " 180 | x_180 = 180" in capped
    assert " 181 |" not in capped

    past_eof = await registry.read_file_lines("src/big.py", 999, 1000)
    assert "has only 250 lines" in past_eof

    # Dispatch error handling
    assert "Unknown tool" in await registry.dispatch("no_such_tool", {})
    assert "ERROR (TypeError):" in await registry.dispatch("read_file_lines", {"bad_arg": 1})

    # Real subprocess timeout returns 124 and kills hanging pytest cleanly
    rc, output = await registry.run_pytest_raw("tests/test_slow.py")
    assert rc == 124
    assert "timed out" in output


async def test_get_git_diff_tracks_edits_new_files_scoping_and_jail(tmp_path: Path) -> None:
    wt = _setup_worktree(tmp_path)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=wt,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=wt,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "commit", "-m", "base"], cwd=wt, check=True, capture_output=True)

    registry = SandboxToolRegistry(wt)
    assert await registry.get_git_diff() == "(no changes against HEAD)"

    # Edit a tracked file and add a new test file
    await registry.apply_search_replace(
        "src/math_ops.py",
        "def inc(x: int) -> int:\n    return x + 1",
        "def inc(x: int) -> int:\n    return x + 2",
    )
    await registry.create_test_file(
        "tests/test_new_diff.py",
        "def test_ok() -> None:\n    assert True\n",
    )

    full_diff = await registry.dispatch("get_git_diff", {})
    assert "return x + 2" in full_diff
    assert "--- New untracked files ---" in full_diff
    assert "tests/test_new_diff.py (2 lines)" in full_diff

    scoped = await registry.get_git_diff("src/math_ops.py")
    assert "return x + 2" in scoped
    assert "test_new_diff.py" not in scoped

    with pytest.raises(PermissionError):
        await registry.get_git_diff("../outside.txt")

    tool_names = {t["function"]["name"] for t in registry.openai_tool_schemas()}
    assert "get_git_diff" in tool_names


async def test_repo_policy_extra_protected_paths_and_custom_commands(tmp_path: Path) -> None:
    wt = _setup_worktree(tmp_path)
    (wt / ".issue-resolver.yml").write_text("max_diff_lines: 100\n", encoding="utf-8")
    (wt / "migrations").mkdir()
    (wt / "migrations" / "001_init.sql").write_text("CREATE TABLE t(id INT);\n", encoding="utf-8")
    (wt / "secrets.yaml").write_text("key: value\n", encoding="utf-8")

    registry = SandboxToolRegistry(
        wt,
        extra_protected_paths=["migrations/**", "secrets.yaml"],
        test_command=["python3", "-c", "print('custom-test-ok')"],
        lint_command=["python3", "-c", "print('custom-lint-ok')"],
    )

    # .issue-resolver.yml and extra_protected_paths are blocked from edits
    for blocked in (".issue-resolver.yml", "migrations/001_init.sql", "secrets.yaml"):
        with pytest.raises(PermissionError, match="protected path"):
            await registry.apply_search_replace(blocked, "a", "b")

    # Custom test_command and lint_command execute cleanly without pytest/ruff
    rc_t, out_t = await registry.run_pytest_raw("tests/")
    assert rc_t == 0 and "custom-test-ok" in out_t

    rc_l, out_l = await registry.run_ruff_raw(".")
    assert rc_l == 0 and "custom-lint-ok" in out_l

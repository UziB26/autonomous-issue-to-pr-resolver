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

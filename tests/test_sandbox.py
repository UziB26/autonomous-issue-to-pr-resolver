"""Tests for WorktreeSandbox lifecycle, .venv symlinking, diff stats, and cleanup."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.sandbox import SandboxError, WorktreeSandbox, _build_auth_git_args


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "Initial commit"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


async def test_worktree_creation_venv_symlink_and_diff_stats(tmp_path: Path) -> None:
    repo_dir = tmp_path / "sample-repo"
    worktree_base = tmp_path / "worktrees"
    _init_git_repo(repo_dir)

    # Create a fake .venv in REPO_ROOT to verify symlink handling
    fake_venv = repo_dir / ".venv"
    fake_venv.mkdir()
    (fake_venv / "marker.txt").write_text("venv-ok")

    sandbox = WorktreeSandbox(
        repo_root=repo_dir,
        worktree_base_dir=worktree_base,
        repo_name="sample-repo",
        issue_number=42,
    )

    created_path: Path | None = None
    async with sandbox as wt_path:
        created_path = wt_path
        assert wt_path.exists()
        assert wt_path.parent == worktree_base.resolve()
        assert "sample-repo-issue-42-" in wt_path.name

        # Branch should be fix/issue-42
        branch_proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=wt_path,
            check=True,
            capture_output=True,
            text=True,
        )
        assert branch_proc.stdout.strip() == "fix/issue-42"

        # .venv should be symlinked to REPO_ROOT/.venv
        wt_venv = wt_path / ".venv"
        assert wt_venv.is_symlink()
        assert wt_venv.resolve() == fake_venv.resolve()

        # Modify a tracked file and add a new untracked file; .venv must not pollute diff stats
        (wt_path / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n\n\n"
            "def sub(a: int, b: int) -> int:\n"
            "    return a - b\n"
        )
        (wt_path / "tests").mkdir()
        (wt_path / "tests" / "test_repro.py").write_text("def test_ok():\n    assert True\n")

        diff_lines, changed_files = await sandbox.get_diff_stats()
        assert diff_lines == 6  # 4 added lines in calc.py + 2 lines in new test_repro.py
        assert "calc.py" in changed_files
        assert "tests/test_repro.py" in changed_files
        assert ".venv" not in changed_files

    # After context exit, worktree must be removed and source .venv untouched
    assert created_path is not None
    assert not created_path.exists()
    assert fake_venv.exists()
    assert (fake_venv / "marker.txt").read_text() == "venv-ok"


async def test_worktree_guaranteed_cleanup_on_exception(tmp_path: Path) -> None:
    repo_dir = tmp_path / "boom-repo"
    worktree_base = tmp_path / "worktrees"
    _init_git_repo(repo_dir)

    sandbox = WorktreeSandbox(
        repo_root=repo_dir,
        worktree_base_dir=worktree_base,
        repo_name="boom-repo",
        issue_number=99,
    )

    leaked_path: Path | None = None
    with pytest.raises(RuntimeError, match="simulated crash"):
        async with sandbox as wt_path:
            leaked_path = wt_path
            assert wt_path.exists()
            raise RuntimeError("simulated crash")

    assert leaked_path is not None
    assert not leaked_path.exists()

    # git worktree list should only contain the main repo
    wt_list = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    assert str(leaked_path) not in wt_list.stdout


async def test_worktree_checkout_existing_pr_branch_and_push(tmp_path: Path) -> None:
    bare_origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare_origin)], check=True, capture_output=True)

    repo_dir = tmp_path / "local-repo"
    _init_git_repo(repo_dir)
    subprocess.run(
        ["git", "remote", "add", "origin", str(bare_origin)],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "checkout", "-b", "fix/issue-12"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 0\n")
    subprocess.run(
        ["git", "commit", "-am", "Initial PR commit"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "fix/issue-12"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    # Switch main checkout back to default branch so worktree can check out fix/issue-12
    subprocess.run(["git", "checkout", "-"], cwd=repo_dir, check=True, capture_output=True)

    sandbox = WorktreeSandbox(
        repo_root=repo_dir,
        worktree_base_dir=tmp_path / "worktrees",
        repo_name="local-repo",
        issue_number=12,
        branch_name="fix/issue-12",
        checkout_existing_branch=True,
    )

    async with sandbox as wt_path:
        assert "local-repo-pr-12-" in wt_path.name
        assert "+ 0" in (wt_path / "calc.py").read_text()

        (wt_path / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n")
        diff_lines, changed = await sandbox.get_diff_stats(base_ref="HEAD")
        assert diff_lines == 2
        assert changed == ["calc.py"]

        await sandbox.commit_and_push(
            "fix(review): simplify return [agent-review-fix]",
            branch_name="fix/issue-12",
            push_token="",
        )

    # Confirm the commit landed on origin/fix/issue-12
    log_out = subprocess.run(
        ["git", "--git-dir", str(bare_origin), "log", "-1", "--pretty=%s", "fix/issue-12"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert log_out == "fix(review): simplify return [agent-review-fix]"


async def test_worktree_detached_fallback_when_branch_checked_out_in_repo_root(
    tmp_path: Path,
) -> None:
    bare_origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare_origin)], check=True, capture_output=True)

    repo_dir = tmp_path / "active-branch-repo"
    _init_git_repo(repo_dir)
    subprocess.run(
        ["git", "remote", "add", "origin", str(bare_origin)],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "checkout", "-b", "fix/issue-55"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "fix/issue-55"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    # Deliberately KEEP fix/issue-55 checked out in repo_dir!
    sandbox = WorktreeSandbox(
        repo_root=repo_dir,
        worktree_base_dir=tmp_path / "worktrees",
        repo_name="active-branch-repo",
        issue_number=55,
        branch_name="fix/issue-55",
        checkout_existing_branch=True,
    )
    async with sandbox as wt_path:
        (wt_path / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 1\n")
        await sandbox.commit_and_push("fix(review): detached push [agent-review-fix]")

    log_out = subprocess.run(
        ["git", "--git-dir", str(bare_origin), "log", "-1", "--pretty=%s", "fix/issue-55"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert log_out == "fix(review): detached push [agent-review-fix]"


async def test_commit_and_push_excludes_venv_even_without_gitignore(tmp_path: Path) -> None:
    bare_origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare_origin)], check=True, capture_output=True)

    repo_dir = tmp_path / "no-gitignore-repo"
    _init_git_repo(repo_dir)
    subprocess.run(
        ["git", "remote", "add", "origin", str(bare_origin)],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    # Create .venv with NO .gitignore in repo_dir
    (repo_dir / ".venv").mkdir()
    (repo_dir / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")

    sandbox = WorktreeSandbox(
        repo_root=repo_dir,
        worktree_base_dir=tmp_path / "worktrees",
        repo_name="no-gitignore-repo",
        issue_number=3,
    )
    async with sandbox as wt_path:
        assert (wt_path / ".venv").is_symlink()
        (wt_path / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return int(a + b)\n")
        await sandbox.commit_and_push("fix: issue 3")

    tree_files = subprocess.run(
        ["git", "--git-dir", str(bare_origin), "ls-tree", "-r", "--name-only", "fix/issue-3"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    assert "calc.py" in tree_files
    assert ".venv" not in tree_files


async def test_auth_git_args_resets_extraheader_and_handles_binary_diff(tmp_path: Path) -> None:
    repo_dir = tmp_path / "https-repo"
    _init_git_repo(repo_dir)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/UziB26/demo.git"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    auth_args = await _build_auth_git_args(repo_dir, "ghp_secret_token")
    assert auth_args[:2] == ["-c", "http.https://github.com/.extraheader="]
    assert auth_args[2] == "-c"
    assert auth_args[3].startswith("http.https://github.com/.extraheader=AUTHORIZATION: basic ")

    # Non-GitHub / SSH remote should not inject extraheader
    subprocess.run(
        ["git", "remote", "set-url", "origin", "git@github.com:UziB26/demo.git"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    assert await _build_auth_git_args(repo_dir, "ghp_secret_token") == []

    # Binary + deleted tracked file in get_diff_stats should not crash
    sandbox = WorktreeSandbox(
        repo_root=repo_dir,
        worktree_base_dir=tmp_path / "worktrees",
        repo_name="https-repo",
        issue_number=8,
    )
    async with sandbox as wt_path:
        (wt_path / "calc.py").unlink()
        (wt_path / "icon.bin").write_bytes(b"\x00\x01\x02\xff")
        diff_lines, changed = await sandbox.get_diff_stats()
        assert diff_lines >= 2
        assert "calc.py" in changed
        assert "icon.bin" in changed


async def test_commit_and_push_allow_force_push_updates_diverged_fix_branch(
    tmp_path: Path,
) -> None:
    bare_origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare_origin)], check=True, capture_output=True)

    repo_dir = tmp_path / "diverge-repo"
    _init_git_repo(repo_dir)
    subprocess.run(
        ["git", "remote", "add", "origin", str(bare_origin)],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    # Push an older fix/issue-77 commit to origin
    subprocess.run(
        ["git", "checkout", "-b", "fix/issue-77"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 99\n")
    subprocess.run(
        ["git", "commit", "-am", "Old attempt"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "fix/issue-77"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    # Return to default branch so fresh fix/issue-77 diverges from origin/fix/issue-77
    subprocess.run(["git", "checkout", "-"], cwd=repo_dir, check=True, capture_output=True)

    # 1. Without allow_force_push, diverged push fails cleanly
    sandbox_strict = WorktreeSandbox(
        repo_root=repo_dir,
        worktree_base_dir=tmp_path / "wt1",
        repo_name="diverge-repo",
        issue_number=77,
    )
    async with sandbox_strict as wt_path:
        (wt_path / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 1\n")
        with pytest.raises(SandboxError, match="git push failed"):
            await sandbox_strict.commit_and_push("fix: attempt 2", allow_force_push=False)

    # 2. With allow_force_push=True on fix/issue-77, diverged branch is force-updated cleanly
    sandbox_rerun = WorktreeSandbox(
        repo_root=repo_dir,
        worktree_base_dir=tmp_path / "wt2",
        repo_name="diverge-repo",
        issue_number=77,
    )
    async with sandbox_rerun as wt_path:
        (wt_path / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 2\n")
        await sandbox_rerun.commit_and_push("fix: attempt 3", allow_force_push=True)

    latest_msg = subprocess.run(
        ["git", "--git-dir", str(bare_origin), "log", "-1", "--pretty=%s", "fix/issue-77"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert latest_msg == "fix: attempt 3"


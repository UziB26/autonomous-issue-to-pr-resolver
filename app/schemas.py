"""Strict Pydantic v2 schemas for issues, PR reviews, edits, verification, and resolution."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class IssueContext(BaseModel):
    """Normalized GitHub (or local ad-hoc) issue payload."""

    owner: str
    repo: str
    issue_number: int
    title: str
    body: str
    comments: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)


class InlineReviewComment(BaseModel):
    """Single inline PR review comment (e.g. authored by Autonomous_PR_Auditor)."""

    comment_id: int
    path: str
    line: int | None = None
    body: str
    author: str


class PRReviewContext(BaseModel):
    """Normalized Pull Request review payload used by the Maker-Checker address-review flow."""

    owner: str
    repo: str
    pr_number: int
    head_branch: str
    base_branch: str
    pr_title: str
    pr_body: str
    review_id: int
    review_state: str
    review_summary: str
    inline_comments: list[InlineReviewComment] = Field(default_factory=list)
    existing_agent_push_count: int = 0


class ReproductionResult(BaseModel):
    """Structured output emitted at the end of Stage 1 (Reproduce & Localize)."""

    root_cause_summary: str
    target_files: list[str]
    repro_test_file: str
    repro_test_name: str
    confirmed_failing_on_base: bool
    failure_output_excerpt: str


class PatchOutcome(BaseModel):
    """Structured output emitted at the end of Stage 2 (Patch & Iterate) or Review-Fix."""

    fix_summary: str
    modified_files: list[str]
    root_cause_explanation: str
    verification_notes: str


class VerificationGateReport(BaseModel):
    """Deterministic verification gate output produced by Python checks."""

    passed: bool
    repro_test_passed: bool
    full_suite_passed: bool
    ruff_clean: bool
    diff_line_count: int
    protected_files_untouched: bool
    failure_reasons: list[str] = Field(default_factory=list)


class ResolutionResult(BaseModel):
    """End-to-end outcome of resolving an issue or addressing PR audit feedback."""

    mode: Literal["issue_solve", "review_fix"]
    target_number: int
    success: bool
    branch_name: str
    trace_id: str = ""
    pr_url: str | None = None
    reproduction: ReproductionResult | None = None
    patch: PatchOutcome | None = None
    verification: VerificationGateReport | None = None
    total_tokens: int = 0
    tool_calls_count: int = 0
    elapsed_seconds: float = 0.0

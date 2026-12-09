"""Strict Pydantic v2 schemas for issues, agent stages, verification, and PR results."""

from __future__ import annotations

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


class ReproductionResult(BaseModel):
    """Structured output emitted at the end of Stage 1 (Reproduce & Localize)."""

    root_cause_summary: str
    target_files: list[str]
    repro_test_file: str
    repro_test_name: str
    confirmed_failing_on_base: bool
    failure_output_excerpt: str


class PatchOutcome(BaseModel):
    """Structured output emitted at the end of Stage 2 (Patch & Iterate)."""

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
    """End-to-end outcome of resolving a single issue."""

    issue_number: int
    success: bool
    branch_name: str
    pr_url: str | None = None
    reproduction: ReproductionResult | None = None
    patch: PatchOutcome | None = None
    verification: VerificationGateReport | None = None
    total_tokens: int = 0
    tool_calls_count: int = 0
    elapsed_seconds: float = 0.0

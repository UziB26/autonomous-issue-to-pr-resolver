"""Structured JSONL run audit log and aggregated metrics summary."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas import ResolutionResult

logger = logging.getLogger(__name__)


class RunMetricRecord(BaseModel):
    """Single persisted audit record for an issue_solve or review_fix run."""

    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    trace_id: str = ""
    mode: Literal["issue_solve", "review_fix"]
    repository: str
    target_number: int
    branch_name: str
    success: bool
    pr_url: str | None = None
    total_tokens: int = 0
    tool_calls_count: int = 0
    elapsed_seconds: float = 0.0
    diff_line_count: int = 0
    failure_reasons: list[str] = Field(default_factory=list)

    @classmethod
    def from_result(cls, repository: str, result: ResolutionResult) -> RunMetricRecord:
        verification = result.verification
        return cls(
            trace_id=result.trace_id,
            mode=result.mode,
            repository=repository,
            target_number=result.target_number,
            branch_name=result.branch_name,
            success=result.success,
            pr_url=result.pr_url,
            total_tokens=result.total_tokens,
            tool_calls_count=result.tool_calls_count,
            elapsed_seconds=round(result.elapsed_seconds, 3),
            diff_line_count=verification.diff_line_count if verification else 0,
            failure_reasons=list(verification.failure_reasons) if verification else [],
        )


def append_run_metric(log_path: Path, record: RunMetricRecord) -> None:
    """Append a single RunMetricRecord line to the JSONL audit log safely."""
    try:
        resolved = Path(log_path).expanduser()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        with resolved.open("a", encoding="utf-8") as handle:
            handle.write(record.model_dump_json() + "\n")
    except OSError as exc:
        logger.warning("Failed to append run metric to %s: %s", log_path, exc)


def load_run_metrics(log_path: Path) -> list[RunMetricRecord]:
    """Read all valid RunMetricRecord lines from a JSONL audit log."""
    resolved = Path(log_path).expanduser()
    if not resolved.is_file():
        return []
    records: list[RunMetricRecord] = []
    for line in resolved.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(RunMetricRecord.model_validate_json(line))
        except Exception:
            continue
    return records


def summarize_metrics(log_path: Path, *, recent_limit: int = 10) -> dict[str, Any]:
    """Compute aggregated solve-rate, token, and latency KPIs from the JSONL audit log."""
    records = load_run_metrics(log_path)
    total = len(records)
    successful = sum(1 for r in records if r.success)
    failed = total - successful
    total_tokens = sum(r.total_tokens for r in records)
    total_tool_calls = sum(r.tool_calls_count for r in records)
    total_elapsed = sum(r.elapsed_seconds for r in records)

    by_mode = {
        "issue_solve": sum(1 for r in records if r.mode == "issue_solve"),
        "review_fix": sum(1 for r in records if r.mode == "review_fix"),
    }

    recent = [
        {
            "timestamp": r.timestamp,
            "trace_id": r.trace_id,
            "mode": r.mode,
            "repository": r.repository,
            "target_number": r.target_number,
            "success": r.success,
            "total_tokens": r.total_tokens,
            "elapsed_seconds": r.elapsed_seconds,
        }
        for r in records[-recent_limit:]
    ]

    return {
        "total_runs": total,
        "successful_runs": successful,
        "failed_runs": failed,
        "success_rate": round(successful / total, 4) if total else 0.0,
        "by_mode": by_mode,
        "total_tokens": total_tokens,
        "avg_tokens_per_run": round(total_tokens / total, 1) if total else 0.0,
        "total_tool_calls": total_tool_calls,
        "avg_elapsed_seconds": round(total_elapsed / total, 2) if total else 0.0,
        "recent_runs": recent,
    }

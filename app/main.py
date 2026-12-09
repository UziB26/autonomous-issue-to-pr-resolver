"""FastAPI webhook server with HMAC-SHA256 verification and background issue resolution."""

from __future__ import annotations

import hashlib
import hmac
import logging
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request, status

from app.config import Settings, get_settings
from app.github_client import GitHubClient
from app.resolver import resolve_issue
from app.schemas import IssueContext

logger = logging.getLogger(__name__)

app = FastAPI(
    title="Autonomous Issue-to-PR Resolver",
    version="0.1.0",
    description=(
        "Local-first autonomous issue resolver with git worktree sandboxes and Spark support."
    ),
)


def verify_github_signature(payload: bytes, signature_header: str | None, secret: str) -> bool:
    """Verify GitHub X-Hub-Signature-256 header using constant-time HMAC comparison."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        payload,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header)


async def _handle_labeled_issue(
    owner: str,
    repo: str,
    issue_number: int,
    fallback_issue: IssueContext,
    settings: Settings,
) -> None:
    """Fetch full issue context (including comments) and run the resolver pipeline."""
    issue_ctx = fallback_issue
    gh_client: GitHubClient | None = None
    if settings.GITHUB_TOKEN:
        gh_client = GitHubClient(settings.GITHUB_TOKEN)
        try:
            issue_ctx = await gh_client.fetch_issue(owner, repo, issue_number)
        except Exception as exc:
            logger.warning(
                "Failed to fetch issue #%d comments via GitHub API (%s); using webhook payload.",
                issue_number,
                exc,
            )

    try:
        result = await resolve_issue(issue_ctx, settings, dry_run=False, github_client=gh_client)
        logger.info(
            "Finished issue #%d: success=%s pr_url=%s tokens=%d elapsed=%.2fs",
            issue_number,
            result.success,
            result.pr_url,
            result.total_tokens,
            result.elapsed_seconds,
        )
    except Exception:
        logger.exception("Unhandled error while resolving %s/%s#%d", owner, repo, issue_number)


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe endpoint."""
    return {"status": "ok"}


@app.post("/webhook/github", status_code=status.HTTP_202_ACCEPTED)
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_github_event: str | None = Header(default=None),
    x_hub_signature_256: str | None = Header(default=None),
) -> dict[str, Any]:
    """Receive GitHub issue webhooks, verify HMAC signature, and queue matching issues."""
    settings = get_settings()
    if not settings.GITHUB_WEBHOOK_SECRET:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="GITHUB_WEBHOOK_SECRET is not configured.",
        )

    raw_body = await request.body()
    if not verify_github_signature(raw_body, x_hub_signature_256, settings.GITHUB_WEBHOOK_SECRET):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid X-Hub-Signature-256 signature.",
        )

    if x_github_event != "issues":
        return {"status": "ignored", "reason": f"event={x_github_event}"}

    payload: dict[str, Any] = await request.json()
    action = payload.get("action")
    label_name = (payload.get("label") or {}).get("name")
    if action != "labeled" or label_name != settings.TARGET_LABEL:
        return {
            "status": "ignored",
            "reason": f"action={action}, label={label_name}",
        }

    repo_info = payload.get("repository") or {}
    owner = (repo_info.get("owner") or {}).get("login", "")
    repo = repo_info.get("name", "")
    issue_data = payload.get("issue") or {}
    issue_number = int(issue_data.get("number", 0))

    if not owner or not repo or issue_number <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed GitHub issues webhook payload.",
        )

    labels = [
        str(lbl["name"])
        for lbl in issue_data.get("labels", [])
        if isinstance(lbl, dict) and lbl.get("name")
    ]
    fallback_issue = IssueContext(
        owner=owner,
        repo=repo,
        issue_number=issue_number,
        title=str(issue_data.get("title") or ""),
        body=str(issue_data.get("body") or ""),
        comments=[],
        labels=labels,
    )

    background_tasks.add_task(
        _handle_labeled_issue,
        owner,
        repo,
        issue_number,
        fallback_issue,
        settings,
    )

    return {
        "status": "accepted",
        "repository": f"{owner}/{repo}",
        "issue_number": issue_number,
        "label": label_name,
    }

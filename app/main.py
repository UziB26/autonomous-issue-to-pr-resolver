"""FastAPI webhook server handling GitHub `issues` and `pull_request_review` events."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request, status

from app.config import Settings, get_settings
from app.github_client import GitHubClient, is_actionable_changes_requested_review
from app.metrics import summarize_metrics
from app.resolver import address_pr_review, resolve_issue
from app.schemas import IssueContext, PRReviewContext

logger = logging.getLogger(__name__)


class JobCoordinator:
    """In-process deduplicator and per-branch async lock preventing concurrent branch races."""

    def __init__(self) -> None:
        self._active_jobs: set[str] = set()
        self._branch_locks: dict[str, asyncio.Lock] = {}

    def try_claim(self, job_key: str) -> bool:
        """Atomically claim a job key; returns False if an identical job is already in flight."""
        if job_key in self._active_jobs:
            return False
        self._active_jobs.add(job_key)
        return True

    def release(self, job_key: str) -> None:
        """Release a claimed job key (safe to call even if not present)."""
        self._active_jobs.discard(job_key)

    def get_branch_lock(self, branch_key: str) -> asyncio.Lock:
        """Return a per-branch asyncio.Lock to serialize git operations on the same branch."""
        lock = self._branch_locks.get(branch_key)
        if lock is None:
            lock = asyncio.Lock()
            self._branch_locks[branch_key] = lock
        return lock

    def is_active(self, job_key: str) -> bool:
        return job_key in self._active_jobs

    def reset(self) -> None:
        """Clear coordinator state (intended for tests)."""
        self._active_jobs.clear()
        self._branch_locks.clear()


coordinator = JobCoordinator()

app = FastAPI(
    title="Autonomous Issue-to-PR Resolver",
    version="0.2.0",
    description=(
        "Local-first autonomous issue resolver & Maker-Checker audit responder "
        "with git worktree sandboxes and Spark support."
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
    job_key: str | None = None,
) -> None:
    """Fetch full issue context (including comments) and run the issue resolver pipeline."""
    branch_key = f"{owner}/{repo}:fix/issue-{issue_number}"
    lock = coordinator.get_branch_lock(branch_key)
    try:
        async with lock:
            issue_ctx = fallback_issue
            gh_client: GitHubClient | None = None
            token = settings.effective_github_token
            if token:
                gh_client = GitHubClient(token)
                try:
                    issue_ctx = await gh_client.fetch_issue(owner, repo, issue_number)
                except Exception as exc:
                    logger.warning(
                        "Failed to fetch issue #%d comments via GitHub API (%s); "
                        "using webhook payload.",
                        issue_number,
                        exc,
                    )

            try:
                result = await resolve_issue(
                    issue_ctx, settings, dry_run=False, github_client=gh_client
                )
                logger.info(
                    "Finished issue #%d: success=%s pr_url=%s tokens=%d elapsed=%.2fs",
                    issue_number,
                    result.success,
                    result.pr_url,
                    result.total_tokens,
                    result.elapsed_seconds,
                )
            except Exception:
                logger.exception(
                    "Unhandled error while resolving %s/%s#%d", owner, repo, issue_number
                )
    finally:
        if job_key is not None:
            coordinator.release(job_key)


async def _handle_pr_review(
    owner: str,
    repo: str,
    pr_number: int,
    review_id: int,
    fallback_review: PRReviewContext,
    settings: Settings,
    job_key: str | None = None,
) -> None:
    """Fetch full PR review context + inline comments and run address_pr_review."""
    branch_key = f"{owner}/{repo}:{fallback_review.head_branch}"
    lock = coordinator.get_branch_lock(branch_key)
    try:
        async with lock:
            review_ctx = fallback_review
            gh_client: GitHubClient | None = None
            token = settings.effective_github_token
            if token:
                gh_client = GitHubClient(token)
                try:
                    review_ctx = await gh_client.fetch_pr_review_context(
                        owner, repo, pr_number, review_id=review_id or None
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to fetch full PR #%d review context via GitHub API (%s); "
                        "using payload.",
                        pr_number,
                        exc,
                    )

            try:
                result = await address_pr_review(
                    review_ctx, settings, dry_run=False, github_client=gh_client
                )
                logger.info(
                    "Finished PR review #%d on PR #%d: success=%s tokens=%d elapsed=%.2fs",
                    review_id,
                    pr_number,
                    result.success,
                    result.total_tokens,
                    result.elapsed_seconds,
                )
            except Exception:
                logger.exception(
                    "Unhandled error while addressing review #%d on %s/%s#%d",
                    review_id,
                    owner,
                    repo,
                    pr_number,
                )
    finally:
        if job_key is not None:
            coordinator.release(job_key)


def is_authorized_trigger(
    payload: dict[str, Any],
    settings: Settings,
    *,
    event: str,
) -> bool:
    """Verify the actor triggering a webhook is authorized (protects public repos from abuse)."""
    allowed_assocs = settings.allowed_trigger_associations_set
    allowed_users = settings.allowed_trigger_users_set
    if not allowed_assocs and not allowed_users:
        return True

    repo_owner = str(((payload.get("repository") or {}).get("owner") or {}).get("login") or "")
    sender = payload.get("sender") or {}
    sender_login = str(sender.get("login") or "")
    sender_type = str(sender.get("type") or "")

    # Explicit username allowlist
    if sender_login and sender_login.lower() in allowed_users:
        return True

    # Repository owner is always authorized when OWNER is allowed
    if (
        sender_login
        and repo_owner
        and sender_login.lower() == repo_owner.lower()
        and "OWNER" in allowed_assocs
    ):
        return True

    # Automated bots (e.g. github-actions[bot] running Autonomous_PR_Auditor) on PR reviews
    if event == "pull_request_review" and sender_type == "Bot":
        return True

    if event == "pull_request_review":
        review = payload.get("review") or {}
        assoc = str(review.get("author_association") or "").upper()
        if assoc:
            return assoc in allowed_assocs
        # If payload omitted both sender and author_association (minimal local payload), allow
        return not sender_login

    if event == "issues":
        issue = payload.get("issue") or {}
        assoc = str(issue.get("author_association") or "").upper()
        if assoc and assoc in allowed_assocs:
            return True
        # If neither sender nor author_association is present, allow minimal payloads;
        # if sender IS present and wasn't repo owner / allowlisted / authorized assoc, deny.
        return not sender_login and not assoc

    return True


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe endpoint."""
    return {"status": "ok"}


@app.get("/metrics")
async def metrics() -> dict[str, Any]:
    """Return aggregated solve-rate, token, and latency KPIs from the JSONL audit log."""
    settings = get_settings()
    return summarize_metrics(settings.AUDIT_LOG_PATH)


@app.post("/webhook/github", status_code=status.HTTP_202_ACCEPTED)
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_github_event: str | None = Header(default=None),
    x_hub_signature_256: str | None = Header(default=None),
) -> dict[str, Any]:
    """Receive GitHub `issues` and `pull_request_review` webhooks with HMAC verification."""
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

    payload: dict[str, Any] = await request.json()
    repo_info = payload.get("repository") or {}
    owner = (repo_info.get("owner") or {}).get("login", "")
    repo = repo_info.get("name", "")

    if x_github_event == "issues":
        action = payload.get("action")
        label_name = (payload.get("label") or {}).get("name")
        if action != "labeled" or label_name != settings.TARGET_ISSUE_LABEL:
            return {
                "status": "ignored",
                "reason": f"action={action}, label={label_name}",
            }

        issue_data = payload.get("issue") or {}
        issue_number = int(issue_data.get("number", 0))
        if not owner or not repo or issue_number <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Malformed GitHub issues webhook payload.",
            )

        if not is_authorized_trigger(payload, settings, event="issues"):
            return {
                "status": "ignored",
                "reason": "unauthorized_trigger",
                "issue_number": issue_number,
            }

        job_key = f"issue:{owner}/{repo}#{issue_number}"
        if not coordinator.try_claim(job_key):
            return {
                "status": "duplicate",
                "reason": "already_in_progress",
                "job_key": job_key,
            }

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
            job_key,
        )
        return {
            "status": "accepted",
            "mode": "issue_solve",
            "repository": f"{owner}/{repo}",
            "issue_number": issue_number,
            "label": label_name,
        }

    if x_github_event == "pull_request_review":
        action = payload.get("action")
        review_data = payload.get("review") or {}
        review_state = str(review_data.get("state") or "")
        review_body = str(review_data.get("body") or "")

        if action != "submitted" or not is_actionable_changes_requested_review(
            review_state, review_body
        ):
            return {
                "status": "ignored",
                "reason": f"action={action}, review_state={review_state}",
            }

        pr_data = payload.get("pull_request") or {}
        pr_number = int(pr_data.get("number", 0))
        head_branch = str((pr_data.get("head") or {}).get("ref") or "")
        base_branch = str((pr_data.get("base") or {}).get("ref") or "main")
        pr_labels = {
            str(lbl["name"])
            for lbl in pr_data.get("labels", [])
            if isinstance(lbl, dict) and lbl.get("name")
        }

        is_agent_pr = (
            settings.AUDITOR_PR_LABEL in pr_labels or head_branch.startswith("fix/issue-")
        )
        if not is_agent_pr:
            return {
                "status": "ignored",
                "reason": f"PR #{pr_number} is not labeled {settings.AUDITOR_PR_LABEL!r}",
            }

        review_id = int(review_data.get("id", 0))
        if not owner or not repo or pr_number <= 0 or not head_branch:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Malformed GitHub pull_request_review webhook payload.",
            )

        if not is_authorized_trigger(payload, settings, event="pull_request_review"):
            return {
                "status": "ignored",
                "reason": "unauthorized_trigger",
                "pr_number": pr_number,
            }

        job_key = f"pr:{owner}/{repo}#{pr_number}"
        if not coordinator.try_claim(job_key):
            return {
                "status": "duplicate",
                "reason": "already_in_progress",
                "job_key": job_key,
            }

        fallback_review = PRReviewContext(
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            head_branch=head_branch,
            base_branch=base_branch,
            pr_title=str(pr_data.get("title") or ""),
            pr_body=str(pr_data.get("body") or ""),
            review_id=review_id,
            review_state=review_state.lower(),
            review_summary=review_body,
        )
        background_tasks.add_task(
            _handle_pr_review,
            owner,
            repo,
            pr_number,
            review_id,
            fallback_review,
            settings,
            job_key,
        )
        return {
            "status": "accepted",
            "mode": "review_fix",
            "repository": f"{owner}/{repo}",
            "pr_number": pr_number,
            "review_id": review_id,
        }

    return {"status": "ignored", "reason": f"event={x_github_event}"}

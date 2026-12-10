"""Async GitHub REST API client for issues, PRs, inline review comments, and replies."""

from __future__ import annotations

import contextlib
import logging
import re
from typing import Any

import httpx

from app.schemas import InlineReviewComment, IssueContext, PRReviewContext

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"
AGENT_REVIEW_FIX_MARKER = "[agent-review-fix]"

_AUDITOR_COMMENT_MARKER_RE = re.compile(
    r"<!--\s*pr-auditor:category=([a-z_]+);fp=([a-f0-9]+)\s*-->",
    re.IGNORECASE,
)


def is_actionable_changes_requested_review(review_state: str, review_body: str) -> bool:
    """Return True if a PR review requests changes (including pr-auditor COMMENT 422 fallback)."""
    state_lower = (review_state or "").strip().lower()
    if state_lower == "changes_requested":
        return True
    return (
        state_lower == "commented"
        and "**verdict:** changes requested" in (review_body or "").lower()
    )


class GitHubClientError(RuntimeError):
    """Raised when a GitHub API request fails."""


class GitHubClient:
    """Thin async wrapper around the GitHub REST API v3."""

    def __init__(
        self,
        token: str,
        base_url: str = GITHUB_API_BASE,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "autonomous-issue-resolver/0.1.0",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _build_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            headers=self._headers(),
            timeout=self.timeout,
            transport=self._transport,
        )

    @staticmethod
    def _raise_for_status(response: httpx.Response, action: str) -> None:
        if response.is_success:
            return
        detail = response.text[:500]
        raise GitHubClientError(
            f"GitHub API error during {action} (HTTP {response.status_code}): {detail}"
        )

    async def get_default_branch(self, owner: str, repo: str) -> str:
        """Fetch the repository's default branch name (fallback: 'main')."""
        async with self._build_client() as client:
            resp = await client.get(f"/repos/{owner}/{repo}")
            if not resp.is_success:
                return "main"
            data: dict[str, Any] = resp.json()
            return str(data.get("default_branch") or "main")

    async def fetch_issue(self, owner: str, repo: str, issue_number: int) -> IssueContext:
        """Fetch a GitHub issue along with its comments and labels."""
        async with self._build_client() as client:
            issue_resp = await client.get(f"/repos/{owner}/{repo}/issues/{issue_number}")
            self._raise_for_status(issue_resp, f"fetch issue #{issue_number}")
            issue_data: dict[str, Any] = issue_resp.json()

            comments_resp = await client.get(
                f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
                params={"per_page": 50},
            )
            self._raise_for_status(comments_resp, f"fetch comments for issue #{issue_number}")
            comments_data: list[dict[str, Any]] = comments_resp.json()

        comments = [
            f"@{c.get('user', {}).get('login', 'unknown')}: {c.get('body', '').strip()}"
            for c in comments_data
            if c.get("body")
        ]
        labels = [
            str(lbl["name"])
            for lbl in issue_data.get("labels", [])
            if isinstance(lbl, dict) and lbl.get("name")
        ]

        return IssueContext(
            owner=owner,
            repo=repo,
            issue_number=issue_number,
            title=str(issue_data.get("title") or ""),
            body=str(issue_data.get("body") or ""),
            comments=comments,
            labels=labels,
        )

    async def add_labels(
        self,
        owner: str,
        repo: str,
        issue_number: int,
        labels: list[str],
    ) -> None:
        """Apply one or more labels to an issue or Pull Request."""
        clean_labels = [lbl.strip() for lbl in labels if lbl.strip()]
        if not clean_labels:
            return
        async with self._build_client() as client:
            resp = await client.post(
                f"/repos/{owner}/{repo}/issues/{issue_number}/labels",
                json={"labels": clean_labels},
            )
            self._raise_for_status(resp, f"add labels to #{issue_number}")

    async def find_open_pull_request(
        self,
        owner: str,
        repo: str,
        head_branch: str,
    ) -> dict[str, Any] | None:
        """Find an existing open Pull Request for `owner:head_branch`, if one exists."""
        async with self._build_client() as client:
            resp = await client.get(
                f"/repos/{owner}/{repo}/pulls",
                params={"state": "open", "head": f"{owner}:{head_branch}", "per_page": 1},
            )
            if not resp.is_success:
                return None
            items: Any = resp.json()
            if isinstance(items, list) and items:
                return dict(items[0])
            return None

    async def update_pull_request(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        *,
        title: str | None = None,
        body: str | None = None,
    ) -> str:
        """Update an existing Pull Request's title and/or body and return its HTML URL."""
        payload: dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if body is not None:
            payload["body"] = body
        async with self._build_client() as client:
            resp = await client.patch(
                f"/repos/{owner}/{repo}/pulls/{pr_number}",
                json=payload,
            )
            self._raise_for_status(resp, f"update PR #{pr_number}")
            data: dict[str, Any] = resp.json()
            return str(data["html_url"])

    async def create_pull_request(
        self,
        owner: str,
        repo: str,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
    ) -> str:
        """Idempotently open or update a Pull Request, apply labels, and return its HTML URL."""
        existing = await self.find_open_pull_request(owner, repo, head_branch)
        if existing is not None and int(existing.get("number") or 0) > 0:
            pr_number = int(existing["number"])
            pr_url = await self.update_pull_request(
                owner, repo, pr_number, title=title, body=body
            )
            if labels:
                try:
                    await self.add_labels(owner, repo, pr_number, labels)
                except GitHubClientError as exc:
                    logger.warning(
                        "PR #%d updated at %s, but applying labels %s failed: %s",
                        pr_number,
                        pr_url,
                        labels,
                        exc,
                    )
            return pr_url

        payload = {
            "title": title,
            "head": head_branch,
            "base": base_branch,
            "body": body,
        }
        async with self._build_client() as client:
            resp = await client.post(f"/repos/{owner}/{repo}/pulls", json=payload)
            if resp.status_code == 422:
                # Race condition fallback: PR was created concurrently for this head branch
                raced = await self.find_open_pull_request(owner, repo, head_branch)
                if raced is not None and int(raced.get("number") or 0) > 0:
                    pr_number = int(raced["number"])
                    pr_url = await self.update_pull_request(
                        owner, repo, pr_number, title=title, body=body
                    )
                    if labels:
                        with contextlib.suppress(GitHubClientError):
                            await self.add_labels(owner, repo, pr_number, labels)
                    return pr_url
            self._raise_for_status(resp, f"create PR for {head_branch}")
            data: dict[str, Any] = resp.json()
            pr_url = str(data["html_url"])
            pr_number = int(data.get("number") or 0)

        if labels and pr_number > 0:
            try:
                await self.add_labels(owner, repo, pr_number, labels)
            except GitHubClientError as exc:
                logger.warning(
                    "PR #%d created at %s, but applying labels %s failed: %s",
                    pr_number,
                    pr_url,
                    labels,
                    exc,
                )

        return pr_url

    async def post_issue_comment(
        self,
        owner: str,
        repo: str,
        issue_number: int,
        body: str,
    ) -> str:
        """Post a comment on a GitHub issue or PR and return its HTML URL."""
        async with self._build_client() as client:
            resp = await client.post(
                f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
                json={"body": body},
            )
            self._raise_for_status(resp, f"post comment on #{issue_number}")
            data: dict[str, Any] = resp.json()
            return str(data.get("html_url", ""))

    async def fetch_pr_review_context(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        review_id: int | None = None,
    ) -> PRReviewContext:
        """Fetch PR metadata, target review, inline audit comments, and agent review-fix count."""
        async with self._build_client() as client:
            pr_resp = await client.get(f"/repos/{owner}/{repo}/pulls/{pr_number}")
            self._raise_for_status(pr_resp, f"fetch PR #{pr_number}")
            pr_data: dict[str, Any] = pr_resp.json()

            reviews_resp = await client.get(
                f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews",
                params={"per_page": 100},
            )
            self._raise_for_status(reviews_resp, f"fetch reviews for PR #{pr_number}")
            reviews_data: list[dict[str, Any]] = reviews_resp.json()

            comments_resp = await client.get(
                f"/repos/{owner}/{repo}/pulls/{pr_number}/comments",
                params={"per_page": 100},
            )
            self._raise_for_status(comments_resp, f"fetch review comments for PR #{pr_number}")
            all_inline_raw: list[dict[str, Any]] = comments_resp.json()

            commits_resp = await client.get(
                f"/repos/{owner}/{repo}/pulls/{pr_number}/commits",
                params={"per_page": 100},
            )
            self._raise_for_status(commits_resp, f"fetch commits for PR #{pr_number}")
            commits_data: list[dict[str, Any]] = commits_resp.json()

        selected_review: dict[str, Any] | None = None
        if review_id is not None:
            for item in reviews_data:
                if int(item.get("id") or 0) == review_id:
                    selected_review = item
                    break
        if selected_review is None:
            for item in reversed(reviews_data):
                if is_actionable_changes_requested_review(
                    str(item.get("state") or ""),
                    str(item.get("body") or ""),
                ):
                    selected_review = item
                    break
        if selected_review is None and reviews_data:
            selected_review = reviews_data[-1]

        resolved_review_id = int((selected_review or {}).get("id") or (review_id or 0))
        review_state = str((selected_review or {}).get("state") or "CHANGES_REQUESTED").lower()
        review_summary = str((selected_review or {}).get("body") or "")

        # Prefer inline comments tied to the selected review; fallback to pr-auditor comments
        matched_raw = [
            c
            for c in all_inline_raw
            if resolved_review_id
            and int(c.get("pull_request_review_id") or 0) == resolved_review_id
            and not c.get("in_reply_to_id")
        ]
        if not matched_raw:
            matched_raw = [
                c
                for c in all_inline_raw
                if not c.get("in_reply_to_id")
                and _AUDITOR_COMMENT_MARKER_RE.search(str(c.get("body") or ""))
            ]

        inline_comments = [
            InlineReviewComment(
                comment_id=int(c["id"]),
                path=str(c.get("path") or ""),
                line=(
                    int(c["line"])
                    if isinstance(c.get("line"), int)
                    else (
                        int(c["original_line"])
                        if isinstance(c.get("original_line"), int)
                        else None
                    )
                ),
                body=str(c.get("body") or "").strip(),
                author=str((c.get("user") or {}).get("login") or "unknown"),
            )
            for c in matched_raw
            if c.get("id") and c.get("path")
        ]

        existing_agent_push_count = sum(
            1
            for commit in commits_data
            if AGENT_REVIEW_FIX_MARKER
            in str((commit.get("commit") or {}).get("message") or "").lower()
        )

        head_info = pr_data.get("head") or {}
        base_info = pr_data.get("base") or {}

        return PRReviewContext(
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            head_branch=str(head_info.get("ref") or ""),
            base_branch=str(base_info.get("ref") or "main"),
            pr_title=str(pr_data.get("title") or ""),
            pr_body=str(pr_data.get("body") or ""),
            review_id=resolved_review_id,
            review_state=review_state,
            review_summary=review_summary,
            inline_comments=inline_comments,
            existing_agent_push_count=existing_agent_push_count,
        )

    async def reply_to_review_comment(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        comment_id: int,
        body: str,
    ) -> str:
        """Post a threaded reply to an inline PR review comment and return its HTML URL."""
        async with self._build_client() as client:
            resp = await client.post(
                f"/repos/{owner}/{repo}/pulls/{pr_number}/comments/{comment_id}/replies",
                json={"body": body},
            )
            self._raise_for_status(
                resp, f"reply to review comment {comment_id} on PR #{pr_number}"
            )
            data: dict[str, Any] = resp.json()
            return str(data.get("html_url", ""))

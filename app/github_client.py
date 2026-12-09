"""Async GitHub REST API client for issues, comments, and pull requests."""

from __future__ import annotations

from typing import Any

import httpx

from app.schemas import IssueContext

GITHUB_API_BASE = "https://api.github.com"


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

    async def create_pull_request(
        self,
        owner: str,
        repo: str,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
    ) -> str:
        """Open a Pull Request and return its HTML URL."""
        payload = {
            "title": title,
            "head": head_branch,
            "base": base_branch,
            "body": body,
        }
        async with self._build_client() as client:
            resp = await client.post(f"/repos/{owner}/{repo}/pulls", json=payload)
            self._raise_for_status(resp, f"create PR for {head_branch}")
            data: dict[str, Any] = resp.json()
            return str(data["html_url"])

    async def post_issue_comment(
        self,
        owner: str,
        repo: str,
        issue_number: int,
        body: str,
    ) -> str:
        """Post a comment on a GitHub issue and return its HTML URL."""
        async with self._build_client() as client:
            resp = await client.post(
                f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
                json={"body": body},
            )
            self._raise_for_status(resp, f"post comment on issue #{issue_number}")
            data: dict[str, Any] = resp.json()
            return str(data.get("html_url", ""))

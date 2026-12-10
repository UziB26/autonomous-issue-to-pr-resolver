"""Application configuration, Spark auto-detection, and Auditor bridge settings."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SPARK_DEFAULT_BASE_URL = "https://appproxyspark-elenjicalsolutions.msappproxy.net/v1"
SPARK_DEFAULT_MODEL = "ornith-1.5-35b"
OPENAI_DEFAULT_MODEL = "gpt-4o"
GEMINI_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
GEMINI_DEFAULT_MODEL = "gemini-2.5-flash"
GROQ_DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_DEFAULT_MODEL = "llama-3.3-70b-versatile"


def normalize_base_url(url: str) -> str:
    """Normalize an OpenAI-compatible base URL so trailing slashes and /v1 are consistent."""
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    path = parsed.path.rstrip("/")
    if not path or (not path.endswith("/v1") and not path.endswith("/openai")):
        return f"{cleaned}/v1"
    return cleaned


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # LLM & Spark settings
    LLM_PROVIDER: Literal["auto", "spark", "openai", "gemini", "groq"] = "auto"
    LLM_API_KEY: str = ""
    ELENJICAL_API_KEY: str = ""
    SPARK_API_KEY: str = ""
    LLM_BASE_URL: str = ""
    ELENJICAL_API_URL: str = ""
    LLM_MODEL: str = ""
    LLM_STREAM: Literal["auto", "true", "false"] = "auto"
    LLM_TIMEOUT_SECONDS: float = 120.0
    LLM_REASONING_EFFORT: str = "low"

    # GitHub & Autonomous_PR_Auditor Maker-Checker bridge settings
    GITHUB_TOKEN: str = ""
    RESOLVER_GITHUB_TOKEN: str = ""
    GITHUB_WEBHOOK_SECRET: str = ""
    TARGET_ISSUE_LABEL: str = "agent-fix"
    AUDITOR_PR_LABEL: str = "agent-pr"
    MAX_REVIEW_ROUNDS: int = Field(default=2, ge=1, le=10)
    ALLOWED_TRIGGER_ASSOCIATIONS: str = "OWNER,MEMBER,COLLABORATOR"
    ALLOWED_TRIGGER_USERS: str = ""

    # Sandbox, verification & audit log limits
    REPO_ROOT: Path = Path(".")
    WORKTREE_BASE_DIR: Path = Path("/tmp/issue-resolver-worktrees")
    AUDIT_LOG_PATH: Path = Path(".issue-resolver-runs.jsonl")
    MAX_REPRO_ITERATIONS: int = 5
    MAX_PATCH_ITERATIONS: int = 8
    MAX_SELF_HEAL_ATTEMPTS: int = Field(default=1, ge=0, le=3)
    MAX_DIFF_LINES: int = 300
    TEST_TIMEOUT_SECONDS: int = 45

    @model_validator(mode="after")
    def _resolve_provider_defaults(self) -> Settings:
        self.LLM_API_KEY = self.LLM_API_KEY.strip()
        self.ELENJICAL_API_KEY = self.ELENJICAL_API_KEY.strip()
        self.SPARK_API_KEY = self.SPARK_API_KEY.strip()
        self.LLM_BASE_URL = self.LLM_BASE_URL.strip()
        self.ELENJICAL_API_URL = self.ELENJICAL_API_URL.strip()
        self.LLM_MODEL = self.LLM_MODEL.strip()

        if not self.LLM_API_KEY:
            self.LLM_API_KEY = self.ELENJICAL_API_KEY or self.SPARK_API_KEY

        if not self.LLM_BASE_URL and self.ELENJICAL_API_URL:
            self.LLM_BASE_URL = self.ELENJICAL_API_URL

        provider = self._detect_provider()
        self.LLM_PROVIDER = provider

        if provider == "spark":
            if not self.LLM_BASE_URL:
                self.LLM_BASE_URL = SPARK_DEFAULT_BASE_URL
            if not self.LLM_MODEL:
                self.LLM_MODEL = SPARK_DEFAULT_MODEL
            elif self.LLM_MODEL.lower().startswith("elenjical/"):
                self.LLM_MODEL = self.LLM_MODEL.split("/", 1)[1]
        elif provider == "gemini":
            if not self.LLM_BASE_URL:
                self.LLM_BASE_URL = GEMINI_DEFAULT_BASE_URL
            if not self.LLM_MODEL:
                self.LLM_MODEL = GEMINI_DEFAULT_MODEL
        elif provider == "groq":
            if not self.LLM_BASE_URL:
                self.LLM_BASE_URL = GROQ_DEFAULT_BASE_URL
            if not self.LLM_MODEL:
                self.LLM_MODEL = GROQ_DEFAULT_MODEL
        elif provider == "openai" and not self.LLM_MODEL:
            self.LLM_MODEL = OPENAI_DEFAULT_MODEL

        if self.LLM_BASE_URL:
            self.LLM_BASE_URL = normalize_base_url(self.LLM_BASE_URL)

        return self

    def _detect_provider(self) -> Literal["spark", "openai", "gemini", "groq"]:
        if self.LLM_PROVIDER != "auto":
            return self.LLM_PROVIDER

        base_url_lower = self.LLM_BASE_URL.lower()
        model_lower = self.LLM_MODEL.lower()

        is_spark = (
            self.LLM_API_KEY.startswith("ej_")
            or bool(self.ELENJICAL_API_KEY)
            or bool(self.SPARK_API_KEY)
            or bool(self.ELENJICAL_API_URL)
            or "spark.elenjical" in base_url_lower
            or "appproxyspark-elenjicalsolutions.msappproxy.net" in base_url_lower
            or model_lower.startswith("ornith")
            or model_lower.startswith("elenjical/")
        )
        if is_spark:
            return "spark"

        if "generativelanguage.googleapis.com" in base_url_lower or model_lower.startswith(
            "gemini"
        ):
            return "gemini"

        if "api.groq.com" in base_url_lower:
            return "groq"

        return "openai"

    @property
    def resolved_provider(self) -> Literal["spark", "openai", "gemini", "groq"]:
        return self._detect_provider()

    @property
    def use_streaming(self) -> bool:
        if self.LLM_STREAM == "true":
            return True
        if self.LLM_STREAM == "false":
            return False
        return self.resolved_provider == "spark"

    @property
    def effective_github_token(self) -> str:
        """Token for opening PRs and pushing commits (prefers PAT/App token for downstream CI)."""
        return self.RESOLVER_GITHUB_TOKEN.strip() or self.GITHUB_TOKEN.strip()

    @property
    def allowed_trigger_associations_set(self) -> set[str]:
        return {
            item.strip().upper()
            for item in self.ALLOWED_TRIGGER_ASSOCIATIONS.split(",")
            if item.strip()
        }

    @property
    def allowed_trigger_users_set(self) -> set[str]:
        return {
            item.strip().lower()
            for item in self.ALLOWED_TRIGGER_USERS.split(",")
            if item.strip()
        }


class RepoResolverPolicy(BaseModel):
    """Repository-level policy loaded from `.issue-resolver.yml` or `.issue-resolver.yaml`."""

    test_command: list[str] | None = None
    lint_command: list[str] | None = None
    extra_protected_paths: list[str] = Field(default_factory=list)
    max_diff_lines: int | None = Field(default=None, ge=10, le=5000)
    custom_instructions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_commands(self) -> RepoResolverPolicy:
        if self.test_command is not None and len(self.test_command) == 0:
            raise ValueError("test_command must not be an empty list.")
        if self.lint_command is not None and len(self.lint_command) == 0:
            raise ValueError("lint_command must not be an empty list.")
        return self


def load_repo_policy(repo_root: Path) -> RepoResolverPolicy:
    """Safely load optional `.issue-resolver.yml` or `.issue-resolver.yaml` from repo_root."""
    base = Path(repo_root).expanduser().resolve()
    for filename in (".issue-resolver.yml", ".issue-resolver.yaml"):
        policy_path = (base / filename).resolve()
        if not policy_path.is_relative_to(base) or not policy_path.is_file():
            continue
        raw = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
        if raw is None:
            return RepoResolverPolicy()
        if not isinstance(raw, dict):
            raise ValueError(f"{filename} must define a YAML mapping at the top level.")
        return RepoResolverPolicy.model_validate(raw)
    return RepoResolverPolicy()


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()

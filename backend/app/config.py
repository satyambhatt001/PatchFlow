"""Settings, read from environment variables (or a .env file)."""
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="SELFHEAL_", extra="ignore")

    # LLM
    anthropic_api_key: str = ""
    model: str = "claude-sonnet-5-5"
    max_agent_turns: int = 25

    # GitHub
    github_token: str = ""             # PAT or GitHub App installation token (repo + pull_requests scopes)
    github_webhook_secret: str = ""    # must match the secret set on the webhook
    github_api: str = "https://api.github.com"

    # Sandbox
    sandbox: str = "docker"            # "docker" (isolated) or "local" (dev only, no isolation)
    sandbox_image: str = "selfheal-runner:latest"
    sandbox_timeout_s: int = 300
    sandbox_memory: str = "1g"
    sandbox_cpus: str = "1.0"

    # Storage
    data_dir: Path = Path("./data")

    # Demo: replay a recorded agent session instead of calling the LLM (no API key needed)
    demo_replay: bool = False

    # Safety: only touch repos on this list (comma-separated "owner/name"); empty = any
    allowed_repos: str = ""

    def repo_allowed(self, full_name: str) -> bool:
        allowed = {r.strip().lower() for r in self.allowed_repos.split(",") if r.strip()}
        return not allowed or full_name.lower() in allowed


settings = Settings()

"""GitHub: webhook verification, cloning, pushing a branch, opening the PR."""
from __future__ import annotations

import hashlib
import hmac
import subprocess
from pathlib import Path

import httpx

from .config import settings


def verify_signature(body: bytes, signature_header: str | None, secret: str | None = None) -> bool:
    secret = secret if secret is not None else settings.github_webhook_secret
    if not secret:
        return False  # refuse unsigned webhooks; set SELFHEAL_GITHUB_WEBHOOK_SECRET
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(a for a in args if 'x-access-token' not in a)} failed: {p.stderr.strip()[:500]}")
    return p.stdout


def _auth_url(full_name: str) -> str:
    if settings.github_token:
        return f"https://x-access-token:{settings.github_token}@github.com/{full_name}.git"
    return f"https://github.com/{full_name}.git"


def clone(full_name: str, sha: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    _git(dest, "init", "-q")
    _git(dest, "remote", "add", "origin", _auth_url(full_name))
    _git(dest, "fetch", "-q", "--depth", "50", "origin", sha)
    _git(dest, "checkout", "-q", "FETCH_HEAD")


class GitHubClient:
    def __init__(self, token: str | None = None):
        self.token = token or settings.github_token
        self.http = httpx.Client(base_url=settings.github_api, timeout=30, headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"})

    def failing_jobs(self, full_name: str, run_id: int) -> list[dict]:
        r = self.http.get(f"/repos/{full_name}/actions/runs/{run_id}/jobs")
        r.raise_for_status()
        return [j for j in r.json().get("jobs", []) if j.get("conclusion") == "failure"]

    def open_pr(self, full_name: str, head: str, base: str, title: str, body: str) -> str:
        r = self.http.post(f"/repos/{full_name}/pulls",
                           json={"title": title, "head": head, "base": base, "body": body, "draft": False})
        r.raise_for_status()
        return r.json()["html_url"]

    def comment(self, full_name: str, number: int, body: str) -> None:
        self.http.post(f"/repos/{full_name}/issues/{number}/comments", json={"body": body}).raise_for_status()


def push_fix_branch(repo: Path, full_name: str, branch: str, message: str, files: list[str]) -> None:
    _git(repo, "config", "user.name", "patchflow-bot")
    _git(repo, "config", "user.email", "patchflow-bot@users.noreply.github.com")
    _git(repo, "checkout", "-q", "-b", branch)
    _git(repo, "add", "--", *files)
    _git(repo, "commit", "-q", "-m", message)
    _git(repo, "push", "-q", _auth_url(full_name), f"HEAD:refs/heads/{branch}")


def parse_event(event: str, payload: dict) -> dict | None:
    """Return a job description if this webhook should trigger a heal, else None."""
    repo = payload.get("repository", {}).get("full_name")
    if not repo:
        return None
    if event == "workflow_run":
        wr = payload.get("workflow_run", {})
        if payload.get("action") != "completed" or wr.get("conclusion") != "failure":
            return None
        if (wr.get("head_branch") or "").startswith("patchflow/"):
            return None  # never try to heal our own fix branches
        prs = wr.get("pull_requests") or []
        return {"trigger": "workflow_run", "repo": repo, "ref": wr.get("head_branch"), "sha": wr.get("head_sha"),
                "title": f"CI failed: {wr.get('name', 'workflow')} on {wr.get('head_branch')}",
                "meta": {"workflow_run_id": wr.get("id"), "html_url": wr.get("html_url"),
                         "pr_number": prs[0]["number"] if prs else None}}
    if event == "pull_request":
        pr = payload.get("pull_request", {})
        if payload.get("action") not in ("opened", "synchronize", "reopened"):
            return None
        if pr.get("head", {}).get("ref", "").startswith("patchflow/"):
            return None
        if pr.get("head", {}).get("repo", {}).get("full_name") != repo:
            return None  # forks: we can't push there, and their code is untrusted
        return {"trigger": "pull_request", "repo": repo, "ref": pr["head"]["ref"], "sha": pr["head"]["sha"],
                "title": f"PR #{pr['number']}: {pr.get('title', '')}",
                "meta": {"pr_number": pr["number"], "html_url": pr.get("html_url")}}
    return None

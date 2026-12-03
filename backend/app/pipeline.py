"""One heal run: checkout → reproduce → analyze → fix → verify → open PR.

The verification step does not trust the agent. A fix is accepted only if:
  1. it changes source code (not just tests),
  2. it adds a regression test that FAILS on the original code,
  3. that test and every originally failing test PASS with the fix,
  4. the full suite passes with the fix.
"""
from __future__ import annotations

import shutil
import subprocess
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import analysis, events, github
from .agent import AgentOutcome, run_agent
from .analysis import is_test_file
from .config import settings
from .llm import LLM, default_llm
from .sandbox import RepoConfig, Sandbox, get_sandbox

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="heal")
COPY_IGNORE = shutil.ignore_patterns(".git", ".selfheal", "__pycache__", ".pytest_cache", "node_modules", ".venv", "venv")


class Abort(Exception):
    """Stop the run with a final status."""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def git(cwd: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()[:400]}")
    return p.stdout


def changed_files(repo: Path) -> tuple[list[str], list[str]]:
    """(modified tracked files, new untracked files), ignoring our own scratch dir."""
    modified = [f for f in git(repo, "diff", "--name-only", "HEAD").split() if f]
    new = [f for f in git(repo, "ls-files", "--others", "--exclude-standard").split()
           if f and not f.startswith(".selfheal/")]
    return modified, new


def full_diff(repo: Path, new_files: list[str]) -> str:
    if new_files:
        git(repo, "add", "-N", "--", *new_files)
    return git(repo, "diff", "HEAD", "--", ".", ":(exclude).selfheal")


class Heal:
    def __init__(self, run_id: str, job: dict, llm: LLM | None = None, sandbox: Sandbox | None = None):
        self.run_id = run_id
        self.job = job
        self.llm = llm
        self.sandbox = sandbox or get_sandbox()
        self.work = settings.data_dir / "work" / run_id

    def emit(self, step: str, status: str, message: str = "", data=None):
        events.emit(self.run_id, step, status, message, data)

    # ---- steps -------------------------------------------------------------
    def checkout(self) -> Path:
        self.emit("checkout", "started", f"Checking out {self.job['repo']} @ {(self.job.get('sha') or 'HEAD')[:8]}")
        if self.work.exists():
            shutil.rmtree(self.work)
        if self.job.get("local_path"):
            shutil.copytree(self.job["local_path"], self.work, ignore=COPY_IGNORE)
            git(self.work, "init", "-q")
            git(self.work, "add", "-A")
            git(self.work, "-c", "user.name=selfheal", "-c", "user.email=selfheal@localhost",
                "commit", "-q", "-m", "baseline")
        else:
            github.clone(self.job["repo"], self.job["sha"], self.work)
        (self.work / ".git" / "info").mkdir(parents=True, exist_ok=True)
        with open(self.work / ".git" / "info" / "exclude", "a") as f:
            f.write("\n.selfheal/\n__pycache__/\n.pytest_cache/\n")
        self.emit("checkout", "ok", "Checked out")
        return self.work

    def reproduce(self, cfg: RepoConfig):
        self.emit("reproduce", "started", "Installing dependencies and running the test suite in the sandbox")
        code, out = self.sandbox.setup(self.work, cfg)
        if code != 0:
            self.emit("reproduce", "error", "Dependency install failed", {"output": out[-3000:]})
            raise Abort("failed", "Could not install dependencies")
        result = self.sandbox.run_tests(self.work, cfg)
        if result.passed:
            self.emit("reproduce", "ok", "All tests pass in the sandbox: nothing to heal (flaky or environment-specific failure?)",
                      result.summary())
            raise Abort("no_failure", "Could not reproduce the failure")
        self.emit("reproduce", "ok", f"Reproduced: {len(result.failures) or 'collection'} failing", result.summary())
        return result

    def analyze(self, result):
        self.emit("analyze", "started", "Tracing the root cause from tracebacks and the AST")
        reports = analysis.analyze(self.work, result)
        top = reports[0].suspects[0] if reports and reports[0].suspects else None
        self.emit("analyze", "ok",
                  f"Most likely in {top.file} → {top.symbol}" if top else "No in-repo frames found; agent will explore",
                  {"reports": [r.to_dict() for r in reports]})
        return reports

    def fix(self, cfg: RepoConfig, reports, result) -> AgentOutcome:
        self.emit("fix", "started", "Agent is investigating and writing a fix")
        llm = self.llm or default_llm()
        outcome = run_agent(
            llm, self.work, self.sandbox, cfg, analysis.render_report(reports),
            [c.id for c in result.failures], max_turns=settings.max_agent_turns,
            on_step=lambda kind, data: self.emit("fix", "info", kind, data),
        )
        self.emit("fix", "ok" if outcome.fixed else "error",
                  f"Agent finished in {outcome.turns} turns: {'fix proposed' if outcome.fixed else 'no fix'}",
                  {"root_cause": outcome.root_cause, "summary": outcome.summary, "usage": outcome.usage})
        if not outcome.fixed:
            raise Abort("failed", outcome.summary or "Agent could not fix it")
        return outcome

    def verify(self, cfg: RepoConfig, result, outcome: AgentOutcome) -> tuple[list[str], list[str], str]:
        self.emit("verify", "started", "Verifying the fix independently")
        modified, new = changed_files(self.work)
        source = [f for f in modified if not is_test_file(f)]
        touched_tests = [f for f in modified if is_test_file(f)]
        reg = [t for t in outcome.regression_tests if t in new]
        checks = []

        def check(name: str, ok: bool, detail: str = ""):
            checks.append({"name": name, "ok": ok, "detail": detail})
            self.emit("verify", "info" if ok else "error", f"{'✔' if ok else '✘'} {name}", {"detail": detail})
            if not ok:
                raise Abort("failed", f"Verification failed: {name}")

        check("Fix changes source code", bool(source), ", ".join(source))
        check("Existing tests untouched", not touched_tests, ", ".join(touched_tests))
        check("Regression test added", bool(reg), ", ".join(reg))

        # Regression test must fail on the original code: temporarily revert source changes.
        patch = git(self.work, "diff", "HEAD", "--", *source)
        git(self.work, "checkout", "HEAD", "--", *source)
        try:
            before = self.sandbox.run_tests(self.work, cfg, reg)
        finally:
            p = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=self.work, input=patch,
                               text=True, capture_output=True)
            if p.returncode != 0:
                raise RuntimeError(f"could not re-apply fix: {p.stderr}")
        check("Regression test fails without the fix", not before.passed, str(before.summary()["counts"]))

        targets = [c.id for c in result.failures if not c.id.startswith("<")] + reg
        after = self.sandbox.run_tests(self.work, cfg, targets)
        check("Originally failing tests + regression test pass with the fix", after.passed, str(after.summary()["counts"]))

        full = self.sandbox.run_tests(self.work, cfg)
        check("Full test suite passes", full.passed, str(full.summary()["counts"]))

        diff = full_diff(self.work, reg)
        self.emit("verify", "ok", "Fix verified", {"checks": checks})
        return source, reg, diff

    def open_pr(self, outcome: AgentOutcome, reports, files: list[str], diff: str) -> str | None:
        if self.job.get("local_path"):
            self.emit("pr", "info", "Local/demo run: skipping PR, diff is shown in the dashboard")
            return None
        self.emit("pr", "started", "Opening a pull request")
        repo, base = self.job["repo"], self.job.get("ref") or "main"
        branch = f"patchflow/{self.run_id}"
        first_test = reports[0].test_id if reports else "tests"
        title = f"fix: {outcome.summary.split('.')[0][:70]}" if outcome.summary else f"fix: failing {first_test}"
        body = (
            f"🤖 **PatchFlow** fixed a failure in `{base}` ({self.job.get('title', '')}).\n\n"
            f"## Root cause\n{outcome.root_cause}\n\n## Fix\n{outcome.summary}\n\n"
            f"## Verification\n- Regression test `{', '.join(files[-1:])}` fails on the original code\n"
            f"- Originally failing tests and the regression test pass with the fix\n- Full test suite passes\n\n"
            f"<details><summary>Failure analysis</summary>\n\n{analysis.render_report(reports)[:30000]}\n</details>\n\n"
            f"Run `{self.run_id}`. Please review before merging."
        )
        github.push_fix_branch(self.work, repo, branch, title, files)
        url = github.GitHubClient().open_pr(repo, branch, base, title, body)
        pr_number = self.job.get("meta", {}).get("pr_number")
        if pr_number:
            try:
                github.GitHubClient().comment(repo, pr_number, f"🤖 PatchFlow opened a verified fix: {url}")
            except Exception:
                pass
        self.emit("pr", "ok", f"Opened {url}", {"url": url})
        return url

    # ---- orchestration ------------------------------------------------------
    def run(self) -> None:
        events.run_changed(self.run_id, status="running")
        try:
            self.checkout()
            cfg = RepoConfig.load(self.work)
            result = self.reproduce(cfg)
            reports = self.analyze(result)
            outcome = self.fix(cfg, reports, result)
            source, reg, diff = self.verify(cfg, result, outcome)
            events.run_changed(self.run_id, root_cause=outcome.root_cause, summary=outcome.summary, diff=diff)
            url = self.open_pr(outcome, reports, source + reg, diff)
            events.run_changed(self.run_id, status="fixed", pr_url=url)
            self.emit("done", "ok", "Verified fix opened as a pull request." if url
                      else "Verified fix ready. Local runs show the diff here instead of opening a PR.")
        except Abort as a:
            events.run_changed(self.run_id, status=a.status, summary=str(a))
            self.emit("done", "error" if a.status == "failed" else "info", str(a))
        except Exception as e:  # unexpected: keep the server alive, record it
            events.run_changed(self.run_id, status="failed", summary=f"Internal error: {e}")
            self.emit("done", "error", f"Internal error: {e}", {"traceback": traceback.format_exc()[-4000:]})


def submit(run_id: str, job: dict, llm: LLM | None = None, sandbox: Sandbox | None = None):
    return _executor.submit(Heal(run_id, job, llm, sandbox).run)

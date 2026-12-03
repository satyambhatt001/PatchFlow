"""Run a repo's tests in isolation and collect structured results.

DockerSandbox: each command runs in a throwaway container with no network (tests),
CPU/memory/pid limits, and only the checkout mounted. Dependency install is the one
step that gets network, and it installs into a venv inside the checkout so the
offline test step can use it.

LocalSandbox: plain subprocess, for development and CI of this project only.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .config import settings

RESULTS_DIR = ".selfheal"
JUNIT = f"{RESULTS_DIR}/junit.xml"
VENV = ".selfheal/venv"
MAX_OUTPUT = 20_000


@dataclass
class TestCase:
    id: str              # e.g. tests/test_cart.py::test_discount
    name: str
    classname: str
    outcome: str         # passed | failed | error | skipped
    message: str = ""
    details: str = ""    # traceback text


@dataclass
class TestResult:
    exit_code: int
    output: str
    timed_out: bool = False
    cases: list[TestCase] = field(default_factory=list)

    @property
    def failures(self) -> list[TestCase]:
        return [c for c in self.cases if c.outcome in ("failed", "error")]

    @property
    def passed(self) -> bool:
        # A collection error leaves exit_code != 0 with no failing cases: still a failure.
        return self.exit_code == 0 and not self.timed_out and not self.failures

    def summary(self) -> dict:
        counts: dict[str, int] = {}
        for c in self.cases:
            counts[c.outcome] = counts.get(c.outcome, 0) + 1
        return {"exit_code": self.exit_code, "timed_out": self.timed_out, "counts": counts,
                "failures": [c.id for c in self.failures]}


@dataclass
class RepoConfig:
    setup: str | None
    test: str

    @classmethod
    def load(cls, repo: Path) -> "RepoConfig":
        """Read .selfheal.json if present; otherwise assume a Python/pytest project."""
        cfg_file = repo / ".selfheal.json"
        cfg = json.loads(cfg_file.read_text()) if cfg_file.exists() else {}
        setup = cfg.get("setup")
        if setup is None:
            parts = []
            if (repo / "requirements.txt").exists():
                parts.append("pip install -q -r requirements.txt")
            if (repo / "pyproject.toml").exists() or (repo / "setup.py").exists():
                parts.append("pip install -q -e .")
            setup = " && ".join(parts) or None
        test = cfg.get("test", "python -m pytest -q -p no:cacheprovider")
        return cls(setup=setup, test=test)


def junit_args(test_cmd: str, node_ids: list[str] | None = None) -> str:
    cmd = test_cmd
    if "pytest" in cmd and "--junitxml" not in cmd:
        cmd += f" --junitxml={JUNIT}"
    if node_ids:
        cmd += " " + " ".join(shlex.quote(n) for n in node_ids)
    return cmd


def parse_junit(path: Path, repo: Path) -> list[TestCase]:
    if not path.exists():
        return []
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return []
    cases = []
    for tc in root.iter("testcase"):
        classname = tc.get("classname", "")
        name = tc.get("name", "")
        file = tc.get("file")
        if not file and classname:
            # pytest classname: "tests.test_cart" or "tests.test_cart.TestCart"
            parts = classname.split(".")
            for i in range(len(parts), 0, -1):
                cand = "/".join(parts[:i]) + ".py"
                if (repo / cand).exists():
                    file = cand
                    cls_part = parts[i:]
                    break
            else:
                cls_part = []
        else:
            cls_part = []
        node = f"{file}::" + "::".join([*cls_part, name]) if file else f"{classname}::{name}"
        outcome, message, details = "passed", "", ""
        for tag in ("failure", "error", "skipped"):
            el = tc.find(tag)
            if el is not None:
                outcome = {"failure": "failed", "error": "error", "skipped": "skipped"}[tag]
                message = el.get("message", "")
                details = (el.text or "").strip()
                break
        cases.append(TestCase(id=node, name=name, classname=classname, outcome=outcome,
                              message=message, details=details))
    return cases


class Sandbox:
    def exec(self, repo: Path, command: str, network: bool = False, timeout: int | None = None) -> tuple[int, str, bool]:
        raise NotImplementedError

    def setup(self, repo: Path, cfg: RepoConfig) -> tuple[int, str]:
        if not cfg.setup:
            return 0, "no setup step"
        code, out, _ = self.exec(repo, cfg.setup, network=True, timeout=max(settings.sandbox_timeout_s, 600))
        return code, out

    def run_tests(self, repo: Path, cfg: RepoConfig, node_ids: list[str] | None = None) -> TestResult:
        junit = repo / JUNIT
        junit.parent.mkdir(parents=True, exist_ok=True)
        if junit.exists():
            junit.unlink()
        code, out, timed_out = self.exec(repo, junit_args(cfg.test, node_ids))
        return TestResult(exit_code=code, output=out[-MAX_OUTPUT:], timed_out=timed_out,
                          cases=parse_junit(junit, repo))


class LocalSandbox(Sandbox):
    """No isolation. Use only for trusted code (this project's own tests, local demos)."""

    def exec(self, repo, command, network=False, timeout=None):
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        # Make "python"/"pip" resolve to the interpreter running us.
        env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
        try:
            p = subprocess.run(command, shell=True, cwd=repo, env=env, capture_output=True, text=True,
                               timeout=timeout or settings.sandbox_timeout_s)
            return p.returncode, (p.stdout + p.stderr), False
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            return 124, out + "\n[selfheal] timed out", True


class DockerSandbox(Sandbox):
    def exec(self, repo, command, network=False, timeout=None):
        timeout = timeout or settings.sandbox_timeout_s
        # Use the in-checkout venv if setup created one.
        script = (
            f"if [ ! -d {VENV} ]; then python -m venv --system-site-packages {VENV}; fi; "
            f". {VENV}/bin/activate; {command}"
        )
        name = f"selfheal-{os.getpid()}-{abs(hash((str(repo), command))) % 10**8}"
        args = [
            "docker", "run", "--rm", "--name", name,
            "--network", "bridge" if network else "none",
            "--memory", settings.sandbox_memory, "--cpus", settings.sandbox_cpus,
            "--pids-limit", "512",
            "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
            "--tmpfs", "/tmp:rw,size=256m",
            "-v", f"{repo.resolve()}:/work:rw", "-w", "/work",
            settings.sandbox_image, "sh", "-c", script,
        ]
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
            return p.returncode, (p.stdout + p.stderr), False
        except subprocess.TimeoutExpired as e:
            subprocess.run(["docker", "kill", name], capture_output=True)  # stop the runaway container
            out = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            return 124, out + "\n[selfheal] timed out", True


def get_sandbox() -> Sandbox:
    return LocalSandbox() if settings.sandbox == "local" else DockerSandbox()

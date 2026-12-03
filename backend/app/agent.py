"""The fix agent: an LLM tool-calling loop over a sandboxed checkout.

Guardrails enforced here (not left to the model):
- It may not edit or delete existing test files, so it cannot "fix" a failure by
  weakening the test.
- New files are only allowed as regression tests: tests/test_selfheal_*.py.
- All paths are confined to the checkout.
- It must call `finish` with a root cause and the regression test it wrote.
"""
from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .analysis import is_test_file
from .llm import LLM
from .sandbox import RepoConfig, Sandbox

REGRESSION_GLOB = "test_selfheal_*.py"
SKIP_DIRS = {".git", ".selfheal", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"}

SYSTEM = """You are PatchFlow, a senior engineer who fixes failing tests in a repository.

You get a failure report (failing tests, call chain, and the functions most likely at fault).
Work like this:
1. Read the suspect code and the failing test. Form a hypothesis about the ROOT CAUSE.
2. Fix the root cause in the source code with the smallest correct change. Do not paper over
   symptoms (no try/except swallowing, no special-casing the test's inputs).
3. Write ONE new regression test file named tests/test_selfheal_<topic>.py that pins the bug:
   it must FAIL on the original code and PASS after your fix. Keep it small and deterministic.
4. Run the tests (run_tests) until the originally failing tests and your regression test pass,
   then run the full suite.
5. Call `finish` with the root cause, a one-paragraph fix summary, and the regression test path.

Rules: you cannot modify or delete existing test files; the tests describe intended behavior.
If the test itself is genuinely wrong, call `finish` with fixed=false and explain why.
Be efficient: you have a limited number of turns."""

TOOLS = [
    {"name": "list_files", "description": "List files in the repo (optionally under a directory, optionally filtered by glob).",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "glob": {"type": "string"}}}},
    {"name": "read_file", "description": "Read a file, with line numbers. Optional 1-based start/end lines.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "integer"},
                      "end": {"type": "integer"}}, "required": ["path"]}},
    {"name": "search_code", "description": "Regex search across the repo's text files. Returns file:line: text.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}, "glob": {"type": "string"}},
                      "required": ["pattern"]}},
    {"name": "edit_file", "description": "Replace an exact, unique snippet in an existing source file.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old": {"type": "string"},
                      "new": {"type": "string"}}, "required": ["path", "old", "new"]}},
    {"name": "write_test", "description": "Create or overwrite your regression test file. Path must match tests/test_selfheal_*.py.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                      "required": ["path", "content"]}},
    {"name": "run_tests", "description": "Run tests in the sandbox. Pass pytest node ids to run a subset; omit for the full suite.",
     "input_schema": {"type": "object", "properties": {"tests": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "finish", "description": "Stop and report.",
     "input_schema": {"type": "object", "properties": {
         "fixed": {"type": "boolean"}, "root_cause": {"type": "string"}, "summary": {"type": "string"},
         "regression_test": {"type": "string"}}, "required": ["fixed", "root_cause", "summary"]}},
]


class ToolError(Exception):
    pass


@dataclass
class AgentOutcome:
    fixed: bool
    root_cause: str
    summary: str
    regression_tests: list[str]
    turns: int
    transcript: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=lambda: {"input": 0, "output": 0})


class Workspace:
    """File operations confined to the checkout, with the test-file guardrails."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.created: set[str] = set()

    def path(self, rel: str) -> Path:
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise ToolError(f"path escapes the repository: {rel}")
        if any(part in SKIP_DIRS for part in p.relative_to(self.root).parts):
            raise ToolError(f"path not allowed: {rel}")
        return p

    def rel(self, p: Path) -> str:
        return str(p.relative_to(self.root))

    def iter_files(self, base: Path):
        for p in sorted(base.rglob("*")):
            if p.is_file() and not any(part in SKIP_DIRS for part in p.relative_to(self.root).parts):
                yield p

    def list_files(self, path: str = ".", glob: str | None = None) -> str:
        base = self.path(path)
        files = [self.rel(p) for p in self.iter_files(base)]
        if glob:
            files = [f for f in files if fnmatch.fnmatch(f, glob) or fnmatch.fnmatch(Path(f).name, glob)]
        return "\n".join(files[:500]) or "(no files)"

    def read_file(self, path: str, start: int | None = None, end: int | None = None) -> str:
        p = self.path(path)
        if not p.is_file():
            raise ToolError(f"no such file: {path}")
        lines = p.read_text(errors="replace").splitlines()
        s = max(1, start or 1)
        e = min(len(lines), end or len(lines), s + 400)
        return "\n".join(f"{i:>5} | {lines[i - 1]}" for i in range(s, e + 1)) or "(empty file)"

    def search_code(self, pattern: str, glob: str | None = None) -> str:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            raise ToolError(f"bad regex: {e}")
        hits = []
        for p in self.iter_files(self.root):
            rel = self.rel(p)
            if glob and not (fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(p.name, glob)):
                continue
            try:
                for i, line in enumerate(p.read_text().splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{rel}:{i}: {line.strip()[:200]}")
            except (UnicodeDecodeError, OSError):
                continue
            if len(hits) > 200:
                break
        return "\n".join(hits[:200]) or "(no matches)"

    def edit_file(self, path: str, old: str, new: str) -> str:
        p = self.path(path)
        rel = self.rel(p)
        if is_test_file(rel) and rel not in self.created:
            raise ToolError("existing test files are read-only; fix the source code instead")
        if not p.is_file():
            raise ToolError(f"no such file: {path} (only regression tests can be created, via write_test)")
        text = p.read_text()
        n = text.count(old)
        if n != 1:
            raise ToolError(f"`old` must match exactly once, found {n} matches")
        p.write_text(text.replace(old, new, 1))
        return f"edited {rel}"

    def write_test(self, path: str, content: str) -> str:
        p = self.path(path)
        rel = self.rel(p)
        if not fnmatch.fnmatch(p.name, REGRESSION_GLOB):
            raise ToolError("regression test must be named test_selfheal_<topic>.py")
        if p.exists() and rel not in self.created:
            raise ToolError("that file already exists in the repo")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        self.created.add(rel)
        return f"wrote {rel}"


def run_agent(
    llm: LLM,
    repo: Path,
    sandbox: Sandbox,
    cfg: RepoConfig,
    failure_report: str,
    failing_tests: list[str],
    max_turns: int = 25,
    on_step: Callable[[str, dict], None] | None = None,
) -> AgentOutcome:
    ws = Workspace(repo)
    emit = on_step or (lambda kind, data: None)
    messages: list[dict] = [{"role": "user", "content": (
        f"These tests fail: {', '.join(failing_tests) or '(test collection failed)'}\n\n"
        f"## Failure report\n{failure_report}\n\nFind the root cause and fix it.")}]
    usage = {"input": 0, "output": 0}

    for turn in range(1, max_turns + 1):
        resp = llm.chat(SYSTEM, messages, TOOLS)
        for k in usage:
            usage[k] += resp.get("usage", {}).get(k, 0)
        messages.append({"role": "assistant", "content": resp["content"]})
        for block in resp["content"]:
            if block["type"] == "text" and block["text"].strip():
                emit("thought", {"text": block["text"].strip()[:2000]})
        calls = [b for b in resp["content"] if b["type"] == "tool_use"]
        if not calls:
            messages.append({"role": "user", "content": "Use the tools, and call `finish` when you are done."})
            continue

        results = []
        for call in calls:
            name, args = call["name"], call["input"] or {}
            if name == "finish":
                reg = [r for r in [args.get("regression_test")] if r] or sorted(ws.created)
                emit("tool", {"name": "finish", "input": args})
                return AgentOutcome(fixed=bool(args.get("fixed")), root_cause=args.get("root_cause", ""),
                                    summary=args.get("summary", ""), regression_tests=reg, turns=turn,
                                    transcript=messages, usage=usage)
            try:
                if name == "run_tests":
                    res = sandbox.run_tests(repo, cfg, args.get("tests") or None)
                    out = json.dumps(res.summary())
                    if res.failures:
                        out += "\n\n" + "\n\n".join(f"--- {c.id}\n{c.details[-2500:]}" for c in res.failures[:5])
                    elif not res.passed:
                        out += "\n\n" + res.output[-4000:]
                elif name in ("list_files", "read_file", "search_code", "edit_file", "write_test"):
                    out = getattr(ws, name)(**args)
                else:
                    raise ToolError(f"unknown tool {name}")
                is_error = False
            except ToolError as e:
                out, is_error = f"ERROR: {e}", True
            except TypeError as e:
                out, is_error = f"ERROR: bad arguments: {e}", True
            emit("tool", {"name": name, "input": _short(args), "ok": not is_error, "output": out[:1500]})
            results.append({"type": "tool_result", "tool_use_id": call["id"], "content": out[:12000],
                            **({"is_error": True} if is_error else {})})
        messages.append({"role": "user", "content": results})

    return AgentOutcome(fixed=False, root_cause="", summary=f"Agent ran out of turns ({max_turns})",
                        regression_tests=sorted(ws.created), turns=max_turns, transcript=messages, usage=usage)


def _short(args: dict) -> dict:
    return {k: (v[:400] + "…" if isinstance(v, str) and len(v) > 400 else v) for k, v in args.items()}

"""Turn raw test failures into a focused failure report for the agent.

1. Pull stack frames out of each failure's traceback (pytest and plain Python styles).
2. Keep frames inside the repo, skip the virtualenv and site-packages.
3. Use the AST to find the function/method enclosing each frame and grab its source.
4. Rank suspects: the deepest non-test frame is usually where the bug is.
"""
from __future__ import annotations

import ast
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .sandbox import TestCase, TestResult

PYTEST_FRAME = re.compile(r"^(?P<file>[^\s:][^:\n]*?\.py):(?P<line>\d+):(?: in (?P<func>\S+))?", re.M)
PY_FRAME = re.compile(r'File "(?P<file>[^"]+\.py)", line (?P<line>\d+), in (?P<func>\S+)')
IGNORED = ("site-packages", ".selfheal", "/usr/lib", "<frozen", "_pytest", "pluggy")


@dataclass
class Frame:
    file: str
    line: int
    func: str | None = None
    is_test: bool = False


@dataclass
class Suspect:
    file: str
    line: int
    symbol: str            # e.g. Cart.total
    start: int
    end: int
    source: str


@dataclass
class FailureReport:
    test_id: str
    message: str
    frames: list[Frame] = field(default_factory=list)
    suspects: list[Suspect] = field(default_factory=list)
    traceback: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _rel(repo: Path, file: str) -> str | None:
    p = Path(file)
    if any(s in file for s in IGNORED):
        return None
    if p.is_absolute():
        try:
            # Docker paths look like /work/...; local paths are the real checkout.
            p = p.relative_to("/work") if str(p).startswith("/work/") else p.resolve().relative_to(repo.resolve())
        except ValueError:
            return None
    return str(p) if (repo / p).is_file() else None


def is_test_file(path: str) -> bool:
    name = Path(path).name
    return name.startswith("test_") or name.endswith("_test.py") or "/tests/" in f"/{path}" or name == "conftest.py"


def extract_frames(repo: Path, tb: str) -> list[Frame]:
    frames: list[Frame] = []
    for rx in (PY_FRAME, PYTEST_FRAME):
        for m in rx.finditer(tb):
            rel = _rel(repo, m.group("file"))
            if not rel:
                continue
            fr = Frame(file=rel, line=int(m.group("line")), func=m.group("func"), is_test=is_test_file(rel))
            if not frames or (frames[-1].file, frames[-1].line) != (fr.file, fr.line):
                frames.append(fr)
        if frames:
            break
    return frames


def enclosing_symbol(source: str, line: int) -> tuple[str, int, int] | None:
    """Return (qualified name, start, end) of the innermost def/class around `line`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    best: tuple[str, int, int] | None = None

    def visit(node: ast.AST, prefix: str) -> None:
        nonlocal best
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start = min([d.lineno for d in child.decorator_list] + [child.lineno])
                end = child.end_lineno or child.lineno
                name = f"{prefix}{child.name}"
                if start <= line <= end:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) or best is None:
                        best = (name, start, end)
                    visit(child, name + ".")
            else:
                visit(child, prefix)

    visit(tree, "")
    return best


def make_suspect(repo: Path, frame: Frame) -> Suspect | None:
    path = repo / frame.file
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError):
        return None
    sym = enclosing_symbol(text, frame.line)
    lines = text.splitlines()
    if sym:
        name, start, end = sym
    else:
        name, start, end = "<module>", max(1, frame.line - 10), min(len(lines), frame.line + 10)
    end = min(end, start + 120)  # keep huge functions readable
    snippet = "\n".join(f"{i:>5} | {lines[i - 1]}" for i in range(start, end + 1) if i <= len(lines))
    return Suspect(file=frame.file, line=frame.line, symbol=name, start=start, end=end, source=snippet)


@dataclass
class Definition:
    file: str
    qualname: str
    name: str
    start: int
    end: int
    node: ast.AST


SKIP_INDEX = {".git", ".selfheal", "venv", ".venv", "node_modules", "site-packages", "__pycache__"}


def index_definitions(repo: Path) -> dict[str, list[Definition]]:
    """simple name -> definitions of functions/methods/classes in non-test source files."""
    idx: dict[str, list[Definition]] = {}
    for p in repo.rglob("*.py"):
        rel = str(p.relative_to(repo))
        if any(part in SKIP_INDEX for part in p.relative_to(repo).parts) or is_test_file(rel):
            continue
        try:
            tree = ast.parse(p.read_text())
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue

        def visit(node: ast.AST, prefix: str) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    d = Definition(rel, prefix + child.name, child.name, child.lineno,
                                   child.end_lineno or child.lineno, child)
                    idx.setdefault(child.name, []).append(d)
                    visit(child, d.qualname + ".")

        visit(tree, "")
    return idx


def _called_names(node: ast.AST) -> list[str]:
    names = []
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name):
                names.append(f.id)
            elif isinstance(f, ast.Attribute):
                names.append(f.attr)
    return names


def static_callees(repo: Path, test_frame: Frame, depth: int = 3) -> list[Frame]:
    """When a test's own assertion fails, the traceback stops in the test. Follow the calls
    made on the failing line (then the rest of the test) through the source via the AST."""
    try:
        tree = ast.parse((repo / test_frame.file).read_text())
    except (SyntaxError, OSError, UnicodeDecodeError):
        return []
    stmt_calls, func_calls = [], []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
                node.lineno <= test_frame.line <= (node.end_lineno or node.lineno):
            func_calls = _called_names(node)
            for st in ast.walk(node):
                if isinstance(st, ast.stmt) and not isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and st.lineno <= test_frame.line <= (st.end_lineno or st.lineno):
                    stmt_calls = _called_names(st)
    idx = index_definitions(repo)
    out: list[Frame] = []
    seen: set[tuple[str, str]] = set()

    def follow(names: list[str], level: int) -> None:
        # Depth-first, so the chain behind the failing line (test → Cart.total → apply_discount)
        # comes before unrelated setup calls made elsewhere in the test.
        if level > depth:
            return
        for name in dict.fromkeys(names):
            for d in idx.get(name, [])[:3]:
                if (d.file, d.qualname) in seen or isinstance(d.node, ast.ClassDef):
                    continue
                seen.add((d.file, d.qualname))
                out.append(Frame(file=d.file, line=d.start, func=d.qualname))
                follow(_called_names(d.node), level + 1)

    follow(stmt_calls, 1)
    follow([c for c in func_calls if c not in stmt_calls], 1)
    return out


def analyze_case(repo: Path, case: TestCase) -> FailureReport:
    tb = case.details or case.message
    frames = extract_frames(repo, tb)
    # Deepest non-test frames first; if the failure surfaced in the test itself, follow
    # its calls statically; the test frames last.
    ordered = [f for f in reversed(frames) if not f.is_test]
    test_frames = [f for f in reversed(frames) if f.is_test]
    if test_frames:
        ordered += static_callees(repo, test_frames[0])
    ordered += test_frames
    suspects, seen = [], set()
    for fr in ordered:
        s = make_suspect(repo, fr)
        if s and (s.file, s.symbol) not in seen:
            seen.add((s.file, s.symbol))
            suspects.append(s)
        if len(suspects) >= 6:
            break
    return FailureReport(test_id=case.id, message=case.message, frames=frames,
                         suspects=suspects, traceback=tb[-6000:])


def analyze(repo: Path, result: TestResult, limit: int = 5) -> list[FailureReport]:
    reports = [analyze_case(repo, c) for c in result.failures[:limit]]
    if not reports and not result.passed:
        # Collection/import error: no test cases, just output.
        frames = extract_frames(repo, result.output)
        fake = TestCase(id="<collection>", name="collection", classname="", outcome="error",
                        message="Test run failed before tests ran", details=result.output[-6000:])
        reports = [analyze_case(repo, fake)] if frames or result.output else []
    return reports


def render_report(reports: list[FailureReport]) -> str:
    """Markdown the agent (and the PR body) can read."""
    out = []
    for r in reports:
        out.append(f"### Failing: `{r.test_id}`\n**Error:** {r.message or '(see traceback)'}\n")
        if r.frames:
            chain = " → ".join(f"{f.file}:{f.line}" + (f" ({f.func})" if f.func else "") for f in r.frames)
            out.append(f"**Call chain:** {chain}\n")
        for i, s in enumerate(r.suspects):
            label = "Most likely location" if i == 0 else "Also involved"
            out.append(f"**{label}:** `{s.file}` → `{s.symbol}` (line {s.line})\n```python\n{s.source}\n```\n")
        out.append(f"<details><summary>Traceback</summary>\n\n```\n{r.traceback[-3000:]}\n```\n</details>\n")
    return "\n".join(out)

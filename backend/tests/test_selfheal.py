import hashlib
import hmac
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app import analysis, db, github, pipeline
from app.agent import ToolError, Workspace
from app.config import settings
from app.llm import ScriptedLLM
from app.sandbox import LocalSandbox, RepoConfig

DEMO = Path(__file__).resolve().parents[2] / "demo" / "broken-shop"

GOOD_FIX = [
    {"tool": "read_file", "input": {"path": "shop/pricing.py"}, "say": "The cart total goes through apply_discount."},
    {"tool": "edit_file", "input": {"path": "shop/pricing.py",
                                    "old": "    return to_money(price - percent)",
                                    "new": "    return to_money(price * (Decimal(100) - percent) / Decimal(100))"}},
    {"tool": "write_test", "input": {"path": "tests/test_selfheal_discount.py", "content":
        "from decimal import Decimal\nfrom shop.pricing import apply_discount\n\n\n"
        "def test_discount_is_a_percentage_of_price():\n"
        "    assert apply_discount(Decimal('50.00'), 20) == Decimal('40.00')\n"}},
    {"tool": "run_tests", "input": {}},
    {"tool": "finish", "input": {"fixed": True, "root_cause": "apply_discount subtracted the percent as a flat amount",
                                 "summary": "Compute the discount as a percentage of the price.",
                                 "regression_test": "tests/test_selfheal_discount.py"}},
]


@pytest.fixture(autouse=True)
def tmp_data(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "sandbox", "local")
    db.init(settings.data_dir)


@pytest.fixture
def repo(tmp_path):
    dest = tmp_path / "repo"
    shutil.copytree(DEMO, dest, ignore=shutil.ignore_patterns("__pycache__", ".selfheal"))
    return dest


def heal(steps):
    job = {"trigger": "demo", "repo": "demo/broken-shop", "ref": "main", "sha": None, "title": "t",
           "local_path": str(DEMO), "meta": {}}
    run_id = db.create_run(job["trigger"], job["repo"], None, None, "t")
    pipeline.Heal(run_id, job, llm=ScriptedLLM(steps), sandbox=LocalSandbox()).run()
    return db.get_run(run_id), db.get_events(run_id)


# ---- sandbox + analysis ---------------------------------------------------
def test_sandbox_reproduces_and_parses_junit(repo):
    res = LocalSandbox().run_tests(repo, RepoConfig.load(repo))
    assert not res.passed
    assert [c.id for c in res.failures] == ["tests/test_cart.py::test_total_with_discount"]
    assert len(res.cases) == 5


def test_analysis_traces_into_source_through_ast(repo):
    res = LocalSandbox().run_tests(repo, RepoConfig.load(repo))
    [report] = analysis.analyze(repo, res)
    symbols = [s.symbol for s in report.suspects]
    assert symbols[0] == "Cart.total"            # called on the failing line
    assert symbols[1] == "apply_discount"         # where the bug actually is, next in the chain
    assert "apply_discount" in analysis.render_report([report])


def test_traceback_frames_in_source_rank_first(repo):
    tb = ('tests/test_cart.py:22: in test_x\n    cart.total()\n'
          'shop/cart.py:28: in total\n    return apply_discount(...)\n'
          'shop/pricing.py:13: ValueError')
    frames = analysis.extract_frames(repo, tb)
    assert [f.file for f in frames] == ["tests/test_cart.py", "shop/cart.py", "shop/pricing.py"]
    case = type("C", (), {"id": "x", "message": "boom", "details": tb})()
    assert analysis.analyze_case(repo, case).suspects[0].symbol == "apply_discount"


# ---- agent guardrails -------------------------------------------------------
def test_workspace_guardrails(repo):
    ws = Workspace(repo)
    with pytest.raises(ToolError, match="read-only"):
        ws.edit_file("tests/test_cart.py", "180.00", "190.00")
    with pytest.raises(ToolError, match="escapes"):
        ws.read_file("../../etc/passwd")
    with pytest.raises(ToolError, match="test_selfheal_"):
        ws.write_test("tests/test_new.py", "x")
    with pytest.raises(ToolError, match="exactly once"):
        ws.edit_file("shop/pricing.py", "price", "p")
    assert "shop/pricing.py" in ws.list_files()
    assert "shop/pricing.py:13:" in ws.search_code(r"price - percent")


# ---- end-to-end pipeline ----------------------------------------------------
def test_pipeline_heals_demo_repo():
    run, events = heal(GOOD_FIX)
    assert run["status"] == "fixed", run["summary"]
    assert "price * (Decimal(100) - percent)" in run["diff"]
    assert "tests/test_selfheal_discount.py" in run["diff"]
    msgs = [e["message"] for e in events if e["step"] == "verify"]
    assert "✔ Regression test fails without the fix" in msgs
    assert "✔ Full test suite passes" in msgs
    assert [e["step"] for e in events][-1] == "done"


def test_pipeline_rejects_fix_without_regression_test():
    steps = [GOOD_FIX[1], {"tool": "finish", "input": {"fixed": True, "root_cause": "r", "summary": "s"}}]
    run, _ = heal(steps)
    assert run["status"] == "failed" and "Regression test added" in run["summary"]


def test_pipeline_rejects_regression_test_that_passes_on_original_code():
    weak = {"tool": "write_test", "input": {"path": "tests/test_selfheal_weak.py",
                                            "content": "def test_nothing():\n    assert True\n"}}
    steps = [GOOD_FIX[1], weak, {"tool": "finish", "input": {"fixed": True, "root_cause": "r", "summary": "s",
                                                             "regression_test": "tests/test_selfheal_weak.py"}}]
    run, _ = heal(steps)
    assert run["status"] == "failed" and "fails without the fix" in run["summary"]


def test_pipeline_rejects_wrong_fix():
    wrong = {"tool": "edit_file", "input": {"path": "shop/pricing.py", "old": "    return to_money(price - percent)",
                                            "new": "    return to_money(price - percent * 2)"}}
    steps = [wrong, GOOD_FIX[2], {"tool": "finish", "input": {"fixed": True, "root_cause": "r", "summary": "s",
                                                              "regression_test": "tests/test_selfheal_discount.py"}}]
    run, _ = heal(steps)
    assert run["status"] == "failed"


def test_cheating_by_editing_tests_is_blocked():
    cheat = {"tool": "edit_file", "input": {"path": "tests/test_cart.py", "old": '"180.00"', "new": '"190.00"'}}
    steps = [cheat, {"tool": "finish", "input": {"fixed": True, "root_cause": "r", "summary": "s"}}]
    run, events = heal(steps)
    assert run["status"] == "failed"
    assert any("read-only" in json.dumps(e["data"] or {}) for e in events)


# ---- github -----------------------------------------------------------------
def test_webhook_signature():
    body = b'{"a":1}'
    sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert github.verify_signature(body, sig, "s3cret")
    assert not github.verify_signature(body, sig, "other")
    assert not github.verify_signature(body, None, "s3cret")
    assert not github.verify_signature(body, sig, "")  # no secret configured -> refuse


def test_parse_events():
    repo = {"full_name": "me/app"}
    failed = {"action": "completed", "repository": repo, "workflow_run": {
        "id": 7, "name": "CI", "conclusion": "failure", "head_branch": "main", "head_sha": "abc", "pull_requests": []}}
    job = github.parse_event("workflow_run", failed)
    assert job["sha"] == "abc" and job["trigger"] == "workflow_run"
    ok = json.loads(json.dumps(failed)); ok["workflow_run"]["conclusion"] = "success"
    assert github.parse_event("workflow_run", ok) is None
    ours = json.loads(json.dumps(failed)); ours["workflow_run"]["head_branch"] = "patchflow/abc"
    assert github.parse_event("workflow_run", ours) is None
    fork_pr = {"action": "opened", "repository": repo, "pull_request": {
        "number": 3, "head": {"ref": "x", "sha": "d", "repo": {"full_name": "evil/app"}}}}
    assert github.parse_event("pull_request", fork_pr) is None


def test_webhook_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setattr(settings, "github_webhook_secret", "s3cret")
    started = []
    monkeypatch.setattr("app.main.pipeline.submit", lambda run_id, job: started.append(job))
    body = json.dumps({"action": "completed", "repository": {"full_name": "me/app"}, "workflow_run": {
        "id": 1, "name": "CI", "conclusion": "failure", "head_branch": "main", "head_sha": "abc"}}).encode()
    sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    with TestClient(app) as c:
        assert c.post("/webhook/github", content=body, headers={"X-GitHub-Event": "workflow_run"}).status_code == 401
        r = c.post("/webhook/github", content=body,
                   headers={"X-GitHub-Event": "workflow_run", "X-Hub-Signature-256": sig})
        assert r.status_code == 200 and r.json()["run_id"]
        assert started and started[0]["repo"] == "me/app"
        assert c.get(f"/api/runs/{r.json()['run_id']}").json()["status"] == "queued"

# PatchFlow

Catches a failing CI run or a broken pull request, reproduces the failure in an isolated
sandbox, traces the root cause, and opens a **verified** fix PR with a new regression test.

```
GitHub webhook ─▶ checkout ─▶ reproduce (Docker) ─▶ root cause (tracebacks + AST call graph)
                                                         │
     PR ◀── verify (independent) ◀── LLM agent with tools (read / search / edit / run tests)
```

## What makes it trustworthy

The agent's word is never taken for it. A fix is accepted only if the pipeline itself confirms:

1. The fix changes **source code**. Existing tests are read-only to the agent, so it can't
   "fix" a failure by weakening the assertion.
2. It adds a **regression test** (`tests/test_selfheal_*.py`) that **fails on the original
   code**. The pipeline temporarily reverts the fix to check this.
3. The originally failing tests and the regression test **pass** with the fix.
4. The **full test suite passes**.

Other guardrails:
- Webhooks are rejected without a valid HMAC signature.
- PRs from forks are ignored.
- It never re-triggers on its own `patchflow/*` branches.
- Tests run in containers with no network, CPU, memory and process limits, and all capabilities dropped.
- `SELFHEAL_ALLOWED_REPOS` limits which repos it will touch.

## Project layout

```
backend/app/
  main.py         FastAPI: webhook, runs API, live SSE stream, serves the dashboard
  pipeline.py     checkout → reproduce → analyze → fix → verify → PR
  sandbox.py      Docker (isolated) and local runners, JUnit parsing
  analysis.py     traceback frames + AST: enclosing functions, static call-graph tracing
  agent.py        tool-calling loop + guardrails (read-only tests, path confinement)
  llm.py          Anthropic provider + scripted provider for tests
  github.py       signature check, event parsing, clone, push, open PR
  demo_replay.py  recorded agent session for the demo (no API key needed)
backend/tests/    12 tests, incl. full heals and rejected cheating/wrong fixes
frontend/         React (Vite) dashboard with live updates
sandbox/          Dockerfile for the test runner image
demo/broken-shop/ demo repo with a planted bug
```

## Run it

Requirements: Python 3.11+, Node 18+, Docker, git.

```bash
# 1. Backend
cd backend
pip install -r requirements.txt
cp .env.example .env          # add your API key (see below)
python -m pytest              # 12 tests should pass

# 2. Sandbox image
docker build -t selfheal-runner:latest ../sandbox

# 3. Dashboard
cd ../frontend && npm install && npm run build

# 4. Start (serves the dashboard at http://localhost:8000)
cd ../backend && uvicorn app.main:app --port 8000
```

For dashboard development with hot reload, run `npm run dev` in `frontend/`. Then open http://localhost:5173.
It proxies `/api` to the backend on port 8000.

### The 3-minute demo

Open the dashboard and press **Run demo**. The bundled `demo/broken-shop` repo has a bug:
a 10% discount on $200 gives $190.

- With `SELFHEAL_ANTHROPIC_API_KEY` set, a live agent fixes it.
- With `SELFHEAL_DEMO_REPLAY=true` and no key, it replays a recorded agent session. The sandbox runs and verification are still real.

You'll watch it reproduce the failure and trace `test → Cart.total → apply_discount`. Then it fixes the
root cause, proves the regression test fails without the fix, and turns the suite green.

## Connect a real GitHub repo

1. **Expose the backend.** For local testing: `ngrok http 8000`.
2. **Create a token.** Make a fine-grained GitHub token for the repo with these permissions:
   - Contents: read/write
   - Pull requests: read/write
   - Actions: read

   Put it in `SELFHEAL_GITHUB_TOKEN`.
3. **Add a webhook** in the repo under Settings → Webhooks:
   - Payload URL: `https://<your-url>/webhook/github`
   - Content type: `application/json`
   - Secret: a random string, also set as `SELFHEAL_GITHUB_WEBHOOK_SECRET`
   - Events: **Workflow runs** and **Pull requests**
4. **Allow the repo.** Set `SELFHEAL_ALLOWED_REPOS=owner/repo` and keep `SELFHEAL_SANDBOX=docker`.

Push a commit that breaks a test. When the CI run fails, a run appears in the dashboard.
A `patchflow/<run-id>` PR follows, and the original PR gets a comment linking to it.

To heal a specific commit without a webhook, call the API:
`curl -X POST localhost:8000/api/runs -H 'content-type: application/json' -d '{"repo":"owner/repo","sha":"<sha>","ref":"main"}'`.

### Non-pytest projects

Add a `.selfheal.json` to the repo:

```json
{ "setup": "pip install -e .[dev]", "test": "python -m pytest -q" }
```

The analyzer and agent are tuned for Python today. Any test command that writes JUnit XML to
`.selfheal/junit.xml` can be plugged in.

## Ideas for next steps

- Download the failing job's logs from GitHub Actions and add them to the failure report.
- JavaScript/TypeScript support (Jest/Vitest JUnit reporters + a TS AST analyzer).
- Retry flaky tests before healing, and label runs where the failure won't reproduce as flaky.
- A GitHub App instead of a personal token, with per-installation tokens.
- A job queue (Redis/RQ) and Postgres instead of the in-process pool and SQLite.

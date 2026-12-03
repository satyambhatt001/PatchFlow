import React, { useEffect, useMemo, useRef, useState } from "react";

const STEPS = [
  { key: "checkout", label: "Checkout" },
  { key: "reproduce", label: "Reproduce" },
  { key: "analyze", label: "Root cause" },
  { key: "fix", label: "Agent fix" },
  { key: "verify", label: "Verify" },
  { key: "pr", label: "Pull request" },
];

const STATUS_LABEL = {
  queued: "Queued", running: "Healing", fixed: "Healed", failed: "Failed", no_failure: "Not reproduced",
};

async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error((await r.text()) || r.statusText);
  return r.json();
}

function ago(ts) {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return `${Math.floor(s)}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return new Date(ts * 1000).toLocaleDateString();
}

function useLive(onMessage) {
  const ref = useRef(onMessage);
  ref.current = onMessage;
  useEffect(() => {
    const es = new EventSource("/api/stream");
    es.onmessage = (e) => ref.current(JSON.parse(e.data));
    return () => es.close();
  }, []);
}

export default function App() {
  const [health, setHealth] = useState(null);
  const [runs, setRuns] = useState([]);
  const [selected, setSelected] = useState(null);
  const [detail, setDetail] = useState(null);
  const [error, setError] = useState("");

  useEffect(() => {
    api("/api/health").then(setHealth).catch(() => setHealth({ ok: false }));
    api("/api/runs").then((rs) => {
      setRuns(rs);
      if (rs[0]) setSelected(rs[0].id);
    });
  }, []);

  useEffect(() => {
    if (!selected) return;
    api(`/api/runs/${selected}`).then(setDetail).catch(() => setDetail(null));
  }, [selected]);

  useLive((msg) => {
    if (msg.kind === "run") {
      setRuns((rs) => [msg.run, ...rs.filter((r) => r.id !== msg.run.id)].sort((a, b) => b.created_at - a.created_at));
      setDetail((d) => (d && d.id === msg.run.id ? { ...d, ...msg.run } : d));
    } else if (msg.kind === "event") {
      setDetail((d) =>
        d && d.id === msg.run_id && !d.events.some((e) => e.id === msg.id) ? { ...d, events: [...d.events, msg] } : d
      );
    }
  });

  async function runDemo() {
    setError("");
    try {
      const { run_id } = await api("/api/demo", { method: "POST" });
      setSelected(run_id);
    } catch (e) {
      setError(String(e.message || e));
    }
  }

  return (
    <div className="app">
      <header className="top">
        <div className="brand">
          <span className="logo">✚</span>
          <div>
            <h1>PatchFlow</h1>
            <p>Catches failing CI, finds the root cause, opens a verified fix PR.</p>
          </div>
        </div>
        <div className="top-right">
          {health && (
            <div className="badges">
              <Badge ok={health.llm_configured} label="LLM" />
              <Badge ok={health.github_configured} label="GitHub" />
              {health.demo_replay && <span className="pill warn">demo: replay</span>}
              <span className="pill neutral">sandbox: {health.sandbox}</span>
            </div>
          )}
          <button className="btn primary" onClick={runDemo}>▶ Run demo</button>
        </div>
      </header>
      {error && <div className="banner">{error}</div>}

      <main className="layout">
        <aside className="runs">
          <div className="runs-head">Runs <span className="count">{runs.length}</span></div>
          {runs.length === 0 && (
            <div className="empty-small">No runs yet. Push a failing commit to a connected repo, or press Run demo.</div>
          )}
          {runs.map((r) => (
            <button key={r.id} className={`run-item ${selected === r.id ? "active" : ""}`} onClick={() => setSelected(r.id)}>
              <span className={`dot ${r.status}`} />
              <div className="run-text">
                <div className="run-title">{r.title}</div>
                <div className="run-sub">{r.repo} · {ago(r.created_at)}</div>
              </div>
            </button>
          ))}
        </aside>

        <section className="detail">
          {detail ? <RunDetail run={detail} /> : <EmptyState onDemo={runDemo} />}
        </section>
      </main>
    </div>
  );
}

function Badge({ ok, label }) {
  return <span className={`pill ${ok ? "ok" : "warn"}`}>{ok ? "●" : "○"} {label}</span>;
}

function EmptyState({ onDemo }) {
  return (
    <div className="empty">
      <div className="empty-icon">🩹</div>
      <h2>Watch a broken build turn green</h2>
      <p>
        The demo repo has a planted bug: a 10% discount on $200 comes out as $190. The agent reproduces the failure in
        a sandbox, traces it through the call graph, fixes the root cause, and proves the fix with a new regression test.
      </p>
      <button className="btn primary big" onClick={onDemo}>▶ Run the demo</button>
    </div>
  );
}

function stepState(events, key, runStatus) {
  const evs = events.filter((e) => e.step === key);
  if (!evs.length) return "pending";
  if (evs.some((e) => e.status === "error")) return "error";
  if (evs.some((e) => e.status === "ok")) return "ok";
  if (key === "pr" && evs.some((e) => e.status === "info")) return "skipped";
  return runStatus === "running" ? "active" : "pending";
}

function RunDetail({ run }) {
  const events = run.events || [];
  const analysis = events.find((e) => e.step === "analyze" && e.status === "ok")?.data?.reports || [];
  const reproduce = events.find((e) => e.step === "reproduce" && e.status === "ok")?.data;
  const agentSteps = events.filter((e) => e.step === "fix" && e.status === "info");
  const checks = events.filter((e) => e.step === "verify" && (e.status === "info" || e.status === "error") && e.message.match(/^[✔✘]/));
  const fixEvent = events.find((e) => e.step === "fix" && (e.status === "ok" || e.status === "error"));
  const done = events.find((e) => e.step === "done");

  return (
    <div className="run">
      <div className="run-header">
        <div>
          <div className="eyebrow">{run.trigger.replace("_", " ")} · {run.repo}{run.sha ? ` @ ${run.sha.slice(0, 8)}` : ""}</div>
          <h2>{run.title}</h2>
        </div>
        <span className={`status ${run.status}`}>{STATUS_LABEL[run.status] || run.status}</span>
      </div>

      <ol className="stepper">
        {STEPS.map((s) => {
          const st = stepState(events, s.key, run.status);
          return (
            <li key={s.key} className={st}>
              <span className="step-dot">{st === "ok" ? "✓" : st === "error" ? "✕" : st === "skipped" ? "–" : ""}</span>
              <span className="step-label">{s.label}</span>
            </li>
          );
        })}
      </ol>

      {done && (
        <div className={`outcome ${run.status}`}>
          <strong>{run.status === "fixed" ? "✅ Healed." : STATUS_LABEL[run.status] + "."}</strong> {done.message}
          {run.pr_url && (
            <a className="btn small" href={run.pr_url} target="_blank" rel="noreferrer">Open pull request ↗</a>
          )}
        </div>
      )}

      <div className="grid">
        {reproduce && (
          <Card title="Reproduced in sandbox">
            <div className="counts">
              {Object.entries(reproduce.counts || {}).map(([k, v]) => (
                <span key={k} className={`count-pill ${k}`}>{v} {k}</span>
              ))}
            </div>
            <ul className="mono-list">
              {(reproduce.failures || []).map((f) => <li key={f}>✘ {f}</li>)}
            </ul>
          </Card>
        )}

        {run.root_cause && (
          <Card title="Root cause">
            <p className="lead">{run.root_cause}</p>
            {run.summary && <p className="muted">{run.summary}</p>}
          </Card>
        )}
      </div>

      {analysis.length > 0 && (
        <Card title="Failure analysis">
          {analysis.map((r) => (
            <div key={r.test_id} className="report">
              <div className="mono test-id">{r.test_id}</div>
              {r.message && <div className="err">{r.message}</div>}
              <div className="suspects">
                {r.suspects.map((s, i) => (
                  <details key={s.file + s.symbol} open={i < 2}>
                    <summary>
                      <span className={`rank ${i === 0 ? "top" : ""}`}>{i === 0 ? "suspect #1" : `#${i + 1}`}</span>
                      <span className="mono">{s.file}</span> → <span className="mono strong">{s.symbol}</span>
                    </summary>
                    <pre className="code">{s.source}</pre>
                  </details>
                ))}
              </div>
            </div>
          ))}
        </Card>
      )}

      {agentSteps.length > 0 && (
        <Card title={`Agent activity${fixEvent?.data?.usage && fmtTokens(fixEvent.data.usage) ? ` · ${fmtTokens(fixEvent.data.usage)}` : ""}`}>
          <ol className="timeline">
            {agentSteps.map((e) => <AgentStep key={e.id} ev={e} />)}
          </ol>
        </Card>
      )}

      {checks.length > 0 && (
        <Card title="Independent verification">
          <ul className="checks">
            {checks.map((c) => (
              <li key={c.id} className={c.status === "error" ? "bad" : "good"}>
                <span>{c.message.slice(0, 1)}</span> {c.message.slice(2)}
                {c.data?.detail && <span className="muted mono small"> {c.data.detail}</span>}
              </li>
            ))}
          </ul>
        </Card>
      )}

      {run.diff && (
        <Card title="The fix">
          <Diff text={run.diff} />
        </Card>
      )}

      <Card title="Event log">
        <ul className="log">
          {events.map((e) => (
            <li key={e.id} className={e.status}>
              <span className="mono muted">{new Date(e.ts * 1000).toLocaleTimeString()}</span>
              <span className="log-step">{e.step}</span>
              <span>{logText(e)}</span>
            </li>
          ))}
        </ul>
      </Card>
    </div>
  );
}

function logText(e) {
  if (e.step !== "fix" || e.status !== "info") return e.message;
  if (e.message === "thought") return `💭 ${e.data?.text || ""}`;
  const arg = e.data?.input?.path || e.data?.input?.pattern || "";
  return `${e.data?.name}${arg ? ` ${arg}` : ""}${e.data?.ok === false ? " (refused)" : ""}`;
}

function fmtTokens(u) {
  const t = (u.input || 0) + (u.output || 0);
  return t ? `${(t / 1000).toFixed(1)}k tokens` : "";
}

function AgentStep({ ev }) {
  if (ev.message === "thought") {
    return <li className="thought">💭 {ev.data.text}</li>;
  }
  const d = ev.data || {};
  const arg = d.input?.path || (d.input?.tests ? d.input.tests.join(" ") : "") || d.input?.pattern || "";
  return (
    <li className={`tool ${d.ok === false ? "bad" : ""}`}>
      <details>
        <summary>
          <span className="tool-name">{d.name}</span> <span className="mono muted">{arg}</span>
          {d.ok === false && <span className="tag bad">refused</span>}
        </summary>
        {d.name === "edit_file" && (
          <pre className="code"><Diff text={`- ${d.input.old}\n+ ${d.input.new}`} inline /></pre>
        )}
        {d.output && <pre className="code">{d.output}</pre>}
        {d.name === "finish" && <pre className="code">{JSON.stringify(d.input, null, 2)}</pre>}
      </details>
    </li>
  );
}

function Diff({ text, inline }) {
  const lines = useMemo(() => text.split("\n"), [text]);
  const body = lines.map((l, i) => {
    let cls = "";
    if (l.startsWith("+++") || l.startsWith("---") || l.startsWith("diff ") || l.startsWith("index ")) cls = "meta";
    else if (l.startsWith("@@")) cls = "hunk";
    else if (l.startsWith("+")) cls = "add";
    else if (l.startsWith("-")) cls = "del";
    return <div key={i} className={`dl ${cls}`}>{l || " "}</div>;
  });
  return inline ? <>{body}</> : <pre className="code diff">{body}</pre>;
}

function Card({ title, children }) {
  return (
    <div className="card">
      <div className="card-title">{title}</div>
      {children}
    </div>
  );
}

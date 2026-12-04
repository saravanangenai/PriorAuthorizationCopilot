import { useCallback, useEffect, useState } from "react";
import { NotSignedIn, api, getDemoRoles, setAuthMode, setDemoRoles, type AuditEvent, type CaseDetail, type CaseSummary, type Me } from "./api";

const ROUTE_LABEL: Record<string, [string, string]> = {
  nurse_review_criteria_met: ["Criteria met", "ok"],
  nurse_review_criteria_not_met: ["Criteria not met", "bad"],
  request_more_info: ["Request more info", "warn"],
  intake_staff_queue: ["Intake staff", "muted"],
};
const STATUS_LABEL: Record<string, string> = { met: "Met", not_met: "Not met", missing: "Missing", clinician_judgment: "Clinician judgment" };
const STATUS_CLASS: Record<string, string> = { met: "ok", not_met: "bad", missing: "warn", clinician_judgment: "muted" };

const fmt = (d?: string | null) => (d ? new Date(d).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "–");
const Pill = ({ kind, children }: { kind: string; children: React.ReactNode }) => <span className={`pill ${kind}`}>{children}</span>;
const RoutePill = ({ route }: { route: string | null }) => (route ? <Pill kind={ROUTE_LABEL[route]?.[1] ?? "muted"}>{ROUTE_LABEL[route]?.[0] ?? route}</Pill> : <span className="muted">–</span>);

function useHash(): [string, (h: string) => void] {
  const [hash, setHash] = useState(window.location.hash || "#/queue");
  useEffect(() => {
    const on = () => setHash(window.location.hash || "#/queue");
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return [hash, (h) => (window.location.hash = h)];
}

export default function App() {
  const [me, setMe] = useState<Me | null>(null);
  const [error, setError] = useState("");
  const [needsLogin, setNeedsLogin] = useState(false);
  const [hash, go] = useHash();

  useEffect(() => {
    api
      .authConfig()
      .then((cfg) => {
        setAuthMode(cfg.mode);
        return api.me();
      })
      .then(setMe)
      .catch((e) => (e instanceof NotSignedIn ? setNeedsLogin(true) : setError(String(e.message))));
  }, []);

  if (needsLogin) return <Login onDone={(m) => { setMe(m); setNeedsLogin(false); }} />;
  if (error) return <div className="page"><p className="error">{error}</p></div>;
  if (!me) return <div className="page muted">Loading…</div>;

  const is = (r: string) => me.roles.includes(r as Me["roles"][number]);
  const caseId = hash.startsWith("#/cases/") ? hash.slice(8) : null;

  return (
    <>
      <header>
        <div>
          <strong>PA Review</strong> <span className="muted">POC · synthetic data only</span>
        </div>
        <nav>
          <a className={hash === "#/queue" ? "active" : ""} href="#/queue">Queue</a>
          {(is("PA.Intake") || is("PA.Nurse")) && <a className={hash === "#/upload" ? "active" : ""} href="#/upload">Upload</a>}
          {is("PA.Admin") && <a className={hash === "#/admin" ? "active" : ""} href="#/admin">Operations</a>}
        </nav>
        <div className="user">
          {me.mode === "demo" ? (
            <label>
              <span className="pill warn">Demo · no sign-in</span>{" "}
              <select
                aria-label="Demo role"
                style={{ width: "auto", display: "inline-block" }}
                value={getDemoRoles() ?? ""}
                onChange={(e) => {
                  setDemoRoles(e.target.value || null);
                  window.location.reload();
                }}
              >
                <option value="">All roles</option>
                <option value="PA.Intake">Intake staff</option>
                <option value="PA.Nurse">Nurse reviewer</option>
                <option value="PA.Admin">Admin</option>
              </select>
            </label>
          ) : (
            <>
              {me.name} <span className="muted">({me.roles.map((r) => r.replace("PA.", "")).join(", ") || "no role"})</span>
              {me.mode === "easyauth" && <> · <a href="/.auth/logout">Sign out</a></>}
              {me.mode === "jwt" && (
                <>
                  {" · "}
                  <button className="link" onClick={() => api.logout().finally(() => window.location.reload())}>Sign out</button>
                </>
              )}
            </>
          )}
        </div>
      </header>
      <div className="banner">AI organizes evidence against policy; a licensed clinician makes every decision. There is no deny option.</div>
      <div className="page">
        {caseId ? <CaseView id={caseId} me={me} onBack={() => go("#/queue")} /> : hash === "#/upload" ? <Upload onDone={(id) => go(`#/cases/${id}`)} /> : hash === "#/admin" ? <Admin /> : <Queue />}
      </div>
    </>
  );
}

function Queue() {
  const [rows, setRows] = useState<CaseSummary[]>([]);
  const [filter, setFilter] = useState("ready");
  const [error, setError] = useState("");
  const load = useCallback(() => api.list(filter || undefined).then(setRows).catch((e) => setError(e.message)), [filter]);
  useEffect(() => {
    load();
    const t = setInterval(load, 10000); // poll; push updates are on the MVP roadmap
    return () => clearInterval(t);
  }, [load]);
  return (
    <section className="card">
      <div className="row">
        <h2>Case queue</h2>
        <select value={filter} onChange={(e) => setFilter(e.target.value)}>
          <option value="ready">Ready for review</option>
          <option value="">All</option>
          <option value="processing">Processing</option>
          <option value="failed">Failed</option>
          <option value="decided">Decided</option>
        </select>
      </div>
      <p className="muted small">Sorted by due date: 72 hours urgent; routine within 5 working days (max 14 calendar days).</p>
      {error && <p className="error">{error}</p>}
      <table>
        <thead><tr><th>Due by</th><th>Service</th><th>Urgency</th><th>AI route</th><th>Status</th><th>Assigned</th></tr></thead>
        <tbody>
          {rows.map((c) => (
            <tr key={c.id} className="click" onClick={() => (window.location.hash = `#/cases/${c.id}`)}>
              <td>{fmt(c.due_by)}</td>
              <td>{c.service ?? c.filename}<div className="muted small">{c.service_category ?? ""}</div></td>
              <td>{c.urgency === "urgent" ? <Pill kind="bad">Urgent</Pill> : <span>Standard</span>}</td>
              <td><RoutePill route={c.route} /></td>
              <td>{c.decision ? c.decision.replaceAll("_", " ") : c.status}</td>
              <td>{c.assigned_to ?? <span className="muted">–</span>}</td>
            </tr>
          ))}
          {!rows.length && <tr><td colSpan={6} className="muted">No cases.</td></tr>}
        </tbody>
      </table>
    </section>
  );
}

function Upload({ onDone }: { onDone: (id: string) => void }) {
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const submit = async () => {
    if (!file) return setError("Choose a file first.");
    setBusy(true);
    setError("");
    try {
      onDone((await api.upload(file)).id);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <section className="card narrow">
      <h2>Upload a prior authorization request</h2>
      <p className="muted small">PDF, scanned fax image (PNG, JPG, TIFF) or text. Up to 10 MB and 30 pages. Synthetic data only.</p>
      <input type="file" accept=".pdf,.png,.jpg,.jpeg,.tif,.tiff,.txt" onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
      {error && <p className="error">{error}</p>}
      <button className="primary" disabled={busy} onClick={submit}>{busy ? "Uploading…" : "Submit"}</button>
    </section>
  );
}

function CaseView({ id, me, onBack }: { id: string; me: Me; onBack: () => void }) {
  const [d, setD] = useState<CaseDetail | null>(null);
  const [reveal, setReveal] = useState(false);
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [error, setError] = useState("");
  const [action, setAction] = useState("approve");
  const [reason, setReason] = useState("");
  const isNurse = me.roles.includes("PA.Nurse");

  const load = useCallback(async () => {
    try {
      const detail = await api.get(id, reveal);
      setD(detail);
      if (isNurse || me.roles.includes("PA.Admin")) setEvents((await api.audit(id)).events);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [id, reveal, isNurse, me.roles]);

  useEffect(() => {
    load();
  }, [load]);
  useEffect(() => {
    if (d && ["received", "processing"].includes(d.case.status)) {
      const t = setTimeout(load, 2000);
      return () => clearTimeout(t);
    }
  }, [d, load]);

  if (error) return <p className="error">{error}</p>;
  if (!d) return <p className="muted">Loading…</p>;
  const { case: c, result: r } = d;

  const act = async (fn: () => Promise<unknown>) => {
    setError("");
    try {
      await fn();
      await load();
    } catch (e) {
      setError((e as Error).message);
    }
  };

  return (
    <>
      <button className="link" onClick={onBack}>← Back to queue</button>
      <section className="card">
        <div className="row">
          <div>
            <h2>{c.service ?? c.filename}</h2>
            <div className="muted small">
              {r?.extraction.cpt_codes?.length ? `CPT/HCPCS ${r.extraction.cpt_codes.join(", ")} · ` : ""}
              {r?.extraction.icd10_codes?.length ? `ICD-10 ${r.extraction.icd10_codes.join(", ")} · ` : ""}
              {r?.extraction.ordering_npi ? `NPI ${r.extraction.ordering_npi}` : ""}
            </div>
          </div>
          <div className="right">
            <RoutePill route={c.route} /> {c.urgency === "urgent" && <Pill kind="bad">Urgent</Pill>}
            <div className="small">Due {fmt(c.due_by)}</div>
            {r && <div className="small">Eligibility: <Pill kind={r.eligibility.status === "active" ? "ok" : "bad"}>{r.eligibility.status}</Pill> {r.eligibility.line_of_business ?? ""}</div>}
          </div>
        </div>
        {["received", "processing"].includes(c.status) && <p className="muted">Processing… this usually takes under a minute.</p>}
        {c.status === "failed" && <p className="error">Processing failed ({c.error}). Routed to intake staff.</p>}
        {r && r.route_reasons.length > 0 && <ul className="small reasons">{r.route_reasons.map((x) => <li key={x}>{x}</li>)}</ul>}
        <div className="actions">
          {isNurse && c.status === "ready" && !c.assigned_to && <button onClick={() => act(() => api.claim(id))}>Claim case</button>}
          {c.assigned_to && <span className="small muted">Assigned to {c.assigned_to}</span>}
          {isNurse && <a className="button" href={`/api/cases/${id}/document`} target="_blank" rel="noreferrer">Open original</a>}
          {isNurse && r && !d.phi_revealed && <button onClick={() => setReveal(true)}>Show member details (logged)</button>}
          {d.phi_revealed && <Pill kind="warn">PHI visible · access logged</Pill>}
        </div>
      </section>

      {r && r.criteria.length > 0 && (
        <section className="card">
          <h3>Criteria checklist <span className="muted small">{r.guideline?.policy_id} · decision tree v{r.guideline?.version} · decided by rules, not AI</span></h3>
          {r.criteria.map((k) => {
            const cite = r.citations.find((x) => x.label === k.citation);
            return (
              <div key={k.id} className="criterion">
                <div className="row"><span>{k.question}</span><Pill kind={STATUS_CLASS[k.status]}>{STATUS_LABEL[k.status]}</Pill></div>
                {k.quote ? <blockquote>“{k.quote}” <span className="ok-text small">✓ verified in notes</span></blockquote> : <p className="muted small">No verified evidence found in the notes.</p>}
                {cite && <details className="small"><summary>Policy: {cite.title} — {cite.section}</summary><p>{cite.text}</p></details>}
              </div>
            );
          })}
        </section>
      )}

      {r && (
        <div className="grid2">
          <section className="card">
            <h3>Document text {d.phi_revealed ? <Pill kind="warn">PHI visible</Pill> : <Pill kind="ok">PHI redacted</Pill>}</h3>
            <pre>{r.redacted_text}</pre>
            {r.flags.length > 0 && <p className="small">Flags: {r.flags.map((f) => <Pill key={f} kind="warn">{f}</Pill>)}</p>}
          </section>
          <section className="card">
            <h3>Draft letter</h3>
            {r.letter_draft ? <pre>{r.letter_draft}</pre> : <p className="muted small">No letter for this route.</p>}
            {isNurse && c.status === "ready" && (
              <div className="review">
                <h3>Your decision</h3>
                <select value={action} onChange={(e) => setAction(e.target.value)}>
                  <option value="approve">Approve</option>
                  <option value="request_info">Request more information</option>
                  <option value="refer_to_physician">Refer to physician</option>
                </select>
                <textarea rows={3} placeholder="Reason for your decision" value={reason} onChange={(e) => setReason(e.target.value)} />
                <button className="primary" onClick={() => (reason.trim().length < 5 ? setError("Enter a reason (at least 5 characters).") : act(() => api.review(id, action, reason)))}>Record decision</button>
              </div>
            )}
            {c.decision && <p>Decision: <strong>{c.decision.replaceAll("_", " ")}</strong> by {c.assigned_to}</p>}
          </section>
        </div>
      )}

      {events.length > 0 && (
        <section className="card">
          <h3>Audit trail {d.audit.valid ? <Pill kind="ok">Hash chain valid</Pill> : <Pill kind="bad">Tampering detected</Pill>}</h3>
          <table className="small">
            <tbody>
              {events.map((e) => (
                <tr key={e.seq}><td>{e.seq}</td><td>{fmt(e.ts)}</td><td>{e.actor}</td><td>{e.action}</td><td className="muted">{JSON.stringify(e.details)}</td></tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
    </>
  );
}

function Admin() {
  const [m, setM] = useState<Awaited<ReturnType<typeof api.metrics>> | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    api.metrics().then(setM).catch((e) => setError(e.message));
  }, []);
  if (error) return <p className="error">{error}</p>;
  if (!m) return <p className="muted">Loading…</p>;
  return (
    <section className="card">
      <h2>Operations</h2>
      <div className="tiles">
        <div className="tile"><span className="muted small">Cases</span><b>{m.cases}</b></div>
        <div className="tile"><span className="muted small">Decided</span><b>{m.decided}</b></div>
        <div className="tile"><span className="muted small">Override rate</span><b>{m.override_rate === null ? "–" : `${Math.round(m.override_rate * 100)}%`}</b></div>
      </div>
      <h3>By route</h3>
      <ul>{Object.entries(m.by_route).map(([k, v]) => <li key={k}><RoutePill route={k} /> {v}</li>)}</ul>
      <h3>By status</h3>
      <ul>{Object.entries(m.by_status).map(([k, v]) => <li key={k}>{k}: {v}</li>)}</ul>
    </section>
  );
}

function Login({ onDone }: { onDone: (me: Me) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    api
      .login(username.trim(), password)
      .then(onDone)
      .catch((err) => setError(err instanceof NotSignedIn ? "Wrong username or password" : String(err.message)))
      .finally(() => {
        setBusy(false);
        setPassword("");
      });
  };
  return (
    <div className="page">
      <section className="card login">
        <h2>PA Review</h2>
        <p className="muted small">POC · synthetic data only</p>
        <form onSubmit={submit}>
          <label>
            Username
            <input autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} required />
          </label>
          <label>
            Password
            <input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} required />
          </label>
          {error && <p className="error">{error}</p>}
          <button disabled={busy || !username || !password}>{busy ? "Signing in…" : "Sign in"}</button>
        </form>
      </section>
    </div>
  );
}

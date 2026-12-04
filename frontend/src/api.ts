// Same-origin calls to the BFF. The browser holds only the App Service session
// cookie; no tokens in JavaScript.

export type Role = "PA.Intake" | "PA.Nurse" | "PA.Admin";
export type AuthMode = "easyauth" | "dev" | "demo" | "jwt";
export type Me = { name: string; roles: Role[]; mode?: AuthMode };

export class NotSignedIn extends Error {}
let authMode: AuthMode = "easyauth";
export function setAuthMode(mode: AuthMode): void {
  authMode = mode;
}

export type CaseSummary = {
  id: string;
  created_at: string;
  created_by: string;
  filename: string;
  status: "received" | "processing" | "ready" | "decided" | "failed";
  route: string | null;
  urgency: string | null;
  due_by: string | null;
  service: string | null;
  service_category: string | null;
  assigned_to: string | null;
  decision: string | null;
  error: string | null;
};

export type Criterion = {
  id: string;
  question: string;
  status: "met" | "not_met" | "missing" | "clinician_judgment";
  value: string | number | boolean | null;
  quote: string | null;
  quote_verified: boolean;
  citation: string | null;
};

export type Citation = { label: string; policy_id: string; title: string; section: string; text: string; score: number };

export type CaseResult = {
  pages: number;
  ocr_confidence: number | null;
  redacted_text: string;
  redaction_counts: Record<string, number>;
  extraction: { requested_service?: string; cpt_codes?: string[]; icd10_codes?: string[]; ordering_npi?: string; urgency?: string };
  extraction_method: string;
  eligibility: { status: string; line_of_business?: string; reason?: string };
  guideline: { id: string; version: number; policy_id: string } | null;
  criteria: Criterion[];
  citations: Citation[];
  route: string;
  route_reasons: string[];
  letter_draft: string | null;
  flags: string[];
  trace: Record<string, unknown>;
};

export type CaseDetail = { case: CaseSummary; result: CaseResult | null; phi_revealed: boolean; audit: { valid: boolean; events?: number } };
export type AuditEvent = { seq: number; ts: string; actor: string; action: string; details: Record<string, unknown>; hash: string };

// Demo mode only (no sign-in): the role switcher's choice, sent as X-Demo-Roles.
// The server ignores this header in every other auth mode.
const DEMO_KEY = "pa-demo-roles";
export function getDemoRoles(): string | null {
  try {
    return window.localStorage.getItem(DEMO_KEY);
  } catch {
    return null;
  }
}
export function setDemoRoles(roles: string | null): void {
  try {
    if (roles === null) window.localStorage.removeItem(DEMO_KEY);
    else window.localStorage.setItem(DEMO_KEY, roles);
  } catch {
    /* storage unavailable: the choice lasts until reload */
  }
}

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const demo = getDemoRoles();
  const res = await fetch(path, {
    ...init,
    credentials: "same-origin",
    // Makes App Service auth answer 401 (not a login redirect) when the session expires.
    headers: { "X-Requested-With": "XMLHttpRequest", ...(demo !== null ? { "X-Demo-Roles": demo } : {}), ...(init.headers || {}) },
  });
  if (res.status === 401) {
    if (authMode === "easyauth") {
      window.location.href = `/.auth/login/aad?post_login_redirect_uri=${encodeURIComponent(window.location.pathname + window.location.hash)}`;
      throw new Error("Signing in…");
    }
    throw new NotSignedIn("Please sign in");
  }
  const body = res.headers.get("content-type")?.includes("json") ? await res.json() : await res.text();
  if (!res.ok) throw new Error(typeof body === "object" && body?.detail ? String(body.detail) : res.statusText);
  return body as T;
}

export const api = {
  authConfig: () => call<{ mode: AuthMode }>("/api/auth/config"),
  login: (username: string, password: string) =>
    call<Me>("/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username, password }) }),
  logout: () => call<{ ok: boolean }>("/api/auth/logout", { method: "POST" }),
  me: () => call<Me>("/api/me"),
  list: (status?: string) => call<CaseSummary[]>(`/api/cases${status ? `?status=${status}` : ""}`),
  get: (id: string, reveal = false) => call<CaseDetail>(`/api/cases/${id}${reveal ? "?reveal=true" : ""}`),
  upload: (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return call<{ id: string }>("/api/cases", { method: "POST", body: fd });
  },
  claim: (id: string) => call<CaseSummary>(`/api/cases/${id}/claim`, { method: "POST" }),
  review: (id: string, action: string, reason: string) =>
    call<CaseSummary>(`/api/cases/${id}/review`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action, reason }) }),
  audit: (id: string) => call<{ events: AuditEvent[]; verify: { valid: boolean } }>(`/api/cases/${id}/audit`),
  metrics: () => call<{ cases: number; by_status: Record<string, number>; by_route: Record<string, number>; decided: number; override_rate: number | null }>("/api/metrics"),
};

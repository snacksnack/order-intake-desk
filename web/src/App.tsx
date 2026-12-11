// The review desk shell: who is signed in, and which case is open. Sign-in is the server's (/auth/login with a
// validated `next`); losing the session or signing out clears every original held in memory.
import { useEffect, useState } from "react";
import { api } from "./api/endpoints";
import { ApiError, onAuthLost } from "./api/http";
import type { Me } from "./api/types";
import { CaseScreen } from "./case/CaseScreen";
import { sourceCache } from "./source/cache";

const CASE_PATH = /^\/cases\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;

type Session = { state: "loading" } | { state: "in"; me: Me } | { state: "out" } | { state: "error"; message: string };

function usePath(): [string, (p: string) => void] {
  const [path, setPath] = useState(window.location.pathname);
  useEffect(() => {
    const on = () => setPath(window.location.pathname);
    window.addEventListener("popstate", on);
    return () => window.removeEventListener("popstate", on);
  }, []);
  return [path, (p: string) => {
    window.history.pushState(null, "", p);
    setPath(p);
  }];
}

export function App() {
  const [session, setSession] = useState<Session>({ state: "loading" });
  const [path, go] = usePath();

  useEffect(() => onAuthLost(() => {
    sourceCache.clear();
    setSession({ state: "out" });
  }), []);

  useEffect(() => {
    api.me().then(({ data }) => setSession({ state: "in", me: data }), (e) => {
      if (e instanceof ApiError && e.status === 401) setSession({ state: "out" });
      else setSession({ state: "error", message: "Harbor could not be reached." });
    });
  }, []);

  async function signOut() {
    sourceCache.clear();
    try {
      await api.signOut();
    } finally {
      setSession({ state: "out" });
    }
  }

  const caseId = path.match(CASE_PATH)?.[1] ?? null;
  return (
    <div className="app">
      <header className="top">
        <h1>Harbor review desk</h1>
        {session.state === "in" && (
          <span className="who">
            {session.me.name ?? session.me.actor} · {session.me.roles.join(", ")}
            {session.me.via === "okta" && <button type="button" onClick={() => void signOut()}>Sign out</button>}
          </span>
        )}
      </header>
      {session.state === "loading" && <p role="status">Checking your session...</p>}
      {session.state === "error" && <p role="alert">{session.message}</p>}
      {session.state === "out" && (
        <main>
          <p>You are signed out.</p>
          <a href={`/auth/login?next=${encodeURIComponent(caseId ? `/cases/${caseId}` : "/")}`}>Sign in</a>
        </main>
      )}
      {session.state === "in" && (caseId
        ? <CaseScreen key={caseId} caseId={caseId} me={session.me} />
        : <Home onOpen={(id) => go(`/cases/${id}`)} />)}
    </div>
  );
}

function Home({ onOpen }: { onOpen: (id: string) => void }) {
  const [value, setValue] = useState("");
  const id = value.trim().toLowerCase();
  const ok = CASE_PATH.test(`/cases/${id}`);
  return (
    <main>
      <form onSubmit={(e) => { e.preventDefault(); if (ok) onOpen(id); }}>
        <label htmlFor="case-id">Open a case by ID</label>
        <input id="case-id" value={value} onChange={(e) => setValue(e.target.value)} aria-describedby="case-id-help" />
        <button type="submit" disabled={!ok}>Open</button>
        <p id="case-id-help" className="muted">The inbox arrives with RC1-756.</p>
      </form>
    </main>
  );
}

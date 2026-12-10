import { useState } from "react";
import type { EmailDraft } from "../schemas/apiSchemas";
import { approveEmailDraft, cancelEmailDraft, deleteEmailDraft, sendEmailDraft, updateEmailDraft } from "../api/emailApi";
import { resolveApiBaseUrl } from "../api/client";

export function EmailDraftCard({ initialDraft }: { initialDraft: EmailDraft }) {
  const [draft, setDraft] = useState(initialDraft);
  const [body, setBody] = useState(initialDraft.body);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const run = async (action: () => Promise<{ data: EmailDraft }>) => {
    setBusy(true); setError(null); setNotice(null);
    try { const result = await action(); setDraft(result.data); setBody(result.data.body); return result.data; }
    catch (e) { setError(e instanceof Error ? e.message : "Email action failed."); return null; }
    finally { setBusy(false); }
  };
  const save = async () => {
    const saved = await run(() => updateEmailDraft(draft.id, { recipient: draft.recipient, cc: draft.cc, bcc: draft.bcc, subject: draft.subject, body, tone: draft.tone, attachments: draft.attachments }));
    if (saved) { setEditing(false); setNotice("Draft updated. Any previous approval was cleared."); }
  };
  const approveSend = async () => {
    const approved = await run(() => approveEmailDraft(draft.id));
    if (!approved) return;
    const sent = await run(() => sendEmailDraft(draft.id));
    if (sent?.status === "sent") setNotice("Mock delivery successful — no real email was sent.");
  };
  const copy = async () => { await navigator.clipboard.writeText(`To: ${draft.recipient}\nSubject: ${draft.subject}\n\n${draft.body}`); setNotice("Email copied."); };
  const download = async (id: string) => {
    setBusy(true); setError(null);
    try { const response = await fetch(`${resolveApiBaseUrl()}/api/v1/reports/${encodeURIComponent(id)}/download`); if (!response.ok) throw new Error("Attachment download failed."); const blob = await response.blob(); const url = URL.createObjectURL(blob); const link = document.createElement("a"); link.href = url; link.download = id; link.click(); window.setTimeout(() => URL.revokeObjectURL(url), 1000); }
    catch (e) { setError(e instanceof Error ? e.message : "Attachment download failed."); }
    finally { setBusy(false); }
  };
  return <section className="email-draft-card" aria-label="Email draft">
    <header><strong>Email draft</strong><span>{draft.status} · v{draft.version}</span></header>
    <dl><dt>To</dt><dd>{draft.recipient}</dd>{draft.cc.length > 0 && <><dt>CC</dt><dd>{draft.cc.join(", ")}</dd></>}{draft.bcc.length > 0 && <><dt>BCC</dt><dd>{draft.bcc.join(", ")}</dd></>}<dt>Subject</dt><dd>{draft.subject}</dd></dl>
    {editing ? <textarea aria-label="Email body" value={body} onChange={e => setBody(e.target.value)} /> : <p className="email-draft-body">{draft.body}</p>}
    {draft.attachments.length > 0 && <ul aria-label="Email attachments">{draft.attachments.map(id => <li key={id}>{id} <button type="button" disabled={busy} onClick={() => void download(id)}>Download attachment</button></li>)}</ul>}
    <div className="email-draft-actions">
      {editing ? <><button disabled={busy} onClick={() => void save()}>Save edit</button><button disabled={busy} onClick={() => { setEditing(false); setBody(draft.body); }}>Discard edit</button></> : <button disabled={busy || draft.status === "sent"} onClick={() => setEditing(true)}>Edit</button>}
      <button disabled={busy} onClick={() => void copy()}>Copy</button>
      <button disabled={busy || draft.status === "sent" || draft.status === "cancelled"} onClick={() => void approveSend()}>Approve and send (mock)</button>
      <button disabled={busy || draft.status === "sent" || draft.status === "cancelled"} onClick={() => void run(() => cancelEmailDraft(draft.id))}>Cancel</button>
      <button disabled={busy || draft.status === "sent"} onClick={() => void deleteEmailDraft(draft.id).then(() => setNotice("Draft deleted.")).catch(e => setError(String(e)))}>Delete</button>
    </div>
    {busy && <p role="status">Working…</p>}{error && <p role="alert">{error}</p>}{notice && <p role="status">{notice}</p>}
  </section>;
}

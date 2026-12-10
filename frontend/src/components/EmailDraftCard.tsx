import { useState } from "react";
import type { EmailDraft } from "../schemas/apiSchemas";
import { downloadArtifactById } from "../api/agentApi";
import {
  approveEmailDraft,
  cancelEmailDraft,
  deleteEmailDraft,
  getEmailDraftAudit,
  getEmailDraftVersions,
  sendEmailDraft,
  updateEmailDraft,
} from "../api/emailApi";

const TONE_OPTIONS: EmailDraft["tone"][] = [
  "professional",
  "formal",
  "friendly",
  "concise",
  "persuasive",
  "neutral",
];

function parseAddressList(raw: string): string[] {
  return raw
    .split(",")
    .map((part) => part.trim())
    .filter(Boolean);
}

export function EmailDraftCard({ initialDraft }: { initialDraft: EmailDraft }) {
  const [draft, setDraft] = useState(initialDraft);
  const [recipient, setRecipient] = useState(initialDraft.recipient);
  const [ccText, setCcText] = useState(initialDraft.cc.join(", "));
  const [bccText, setBccText] = useState(initialDraft.bcc.join(", "));
  const [subject, setSubject] = useState(initialDraft.subject);
  const [tone, setTone] = useState<EmailDraft["tone"]>(initialDraft.tone);
  const [body, setBody] = useState(initialDraft.body);
  const [editing, setEditing] = useState(false);
  const [deleted, setDeleted] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [versions, setVersions] = useState<EmailDraft[] | null>(null);
  const [auditEvents, setAuditEvents] = useState<
    Array<{ action: string; version: number; occurred_at: string; details: string }> | null
  >(null);

  const syncFormFields = (next: EmailDraft) => {
    setRecipient(next.recipient);
    setCcText(next.cc.join(", "));
    setBccText(next.bcc.join(", "));
    setSubject(next.subject);
    setTone(next.tone);
    setBody(next.body);
  };

  const run = async (action: () => Promise<{ data: EmailDraft }>) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const result = await action();
      setDraft(result.data);
      syncFormFields(result.data);
      return result.data;
    } catch (e) {
      setError(e instanceof Error ? e.message : "Email action failed.");
      return null;
    } finally {
      setBusy(false);
    }
  };

  const save = async () => {
    const saved = await run(() =>
      updateEmailDraft(draft.id, {
        recipient: recipient.trim(),
        cc: parseAddressList(ccText),
        bcc: parseAddressList(bccText),
        subject: subject.trim(),
        body,
        tone,
        attachments: draft.attachments,
      }),
    );
    if (saved) {
      setEditing(false);
      setNotice("Draft updated. Any previous approval was cleared.");
    }
  };

  const approveOnly = async () => {
    const approved = await run(() => approveEmailDraft(draft.id));
    if (approved?.status === "approved") {
      setNotice("Draft approved. Ready for mock send.");
    }
  };

  const sendOnly = async () => {
    const sent = await run(() => sendEmailDraft(draft.id));
    if (sent?.status === "sent") {
      setNotice("Mock delivery successful — no real email was sent.");
    }
  };

  const approveSend = async () => {
    const approved =
      draft.status === "approved" ? draft : await run(() => approveEmailDraft(draft.id));
    if (!approved) return;
    const sent = await run(() => sendEmailDraft(draft.id));
    if (sent?.status === "sent") {
      setNotice("Mock delivery successful — no real email was sent.");
    }
  };

  const handleDelete = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await deleteEmailDraft(draft.id);
      setDeleted(true);
      setEditing(false);
      setNotice("Draft deleted.");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to delete email draft.");
    } finally {
      setBusy(false);
    }
  };

  const copy = async () => {
    await navigator.clipboard.writeText(
      `To: ${draft.recipient}\nSubject: ${draft.subject}\n\n${draft.body}`,
    );
    setNotice("Email copied.");
  };

  const download = async (id: string) => {
    setBusy(true);
    setError(null);
    try {
      const { blob, filename } = await downloadArtifactById(id);
      if (typeof window !== "undefined" && typeof URL.createObjectURL === "function") {
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = filename;
        document.body.appendChild(link);
        link.click();
        link.remove();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Attachment download failed.");
    } finally {
      setBusy(false);
    }
  };

  const toggleHistory = async () => {
    if (historyOpen) {
      setHistoryOpen(false);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const [verRes, audRes] = await Promise.all([
        getEmailDraftVersions(draft.id),
        getEmailDraftAudit(draft.id),
      ]);
      setVersions(verRes.data);
      setAuditEvents(audRes.data);
      setHistoryOpen(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unable to load draft history.");
    } finally {
      setBusy(false);
    }
  };

  const locked = busy || deleted;
  const terminalState = draft.status === "sent" || draft.status === "cancelled" || deleted;

  return (
    <section className="email-draft-card" aria-label="Email draft">
      <header>
        <strong>Email draft</strong>
        <span className="pill pill--neutral pill--mono">
          {deleted ? "deleted" : draft.status} · v{draft.version} · {draft.tone}
        </span>
      </header>

      {editing ? (
        <div className="email-draft-form">
          <label>
            To
            <input
              aria-label="Recipient"
              type="email"
              value={recipient}
              onChange={(e) => setRecipient(e.target.value)}
            />
          </label>
          <label>
            CC
            <input
              aria-label="CC"
              type="text"
              placeholder="comma-separated emails"
              value={ccText}
              onChange={(e) => setCcText(e.target.value)}
            />
          </label>
          <label>
            BCC
            <input
              aria-label="BCC"
              type="text"
              placeholder="comma-separated emails"
              value={bccText}
              onChange={(e) => setBccText(e.target.value)}
            />
          </label>
          <label>
            Subject
            <input
              aria-label="Subject"
              type="text"
              value={subject}
              onChange={(e) => setSubject(e.target.value)}
            />
          </label>
          <label>
            Tone
            <select
              aria-label="Tone"
              value={tone}
              onChange={(e) => setTone(e.target.value as EmailDraft["tone"])}
            >
              {TONE_OPTIONS.map((t) => (
                <option key={t} value={t}>
                  {t}
                </option>
              ))}
            </select>
          </label>
          <label>
            Body
            <textarea
              aria-label="Email body"
              value={body}
              onChange={(e) => setBody(e.target.value)}
            />
          </label>
        </div>
      ) : (
        <>
          <dl>
            <dt>To</dt>
            <dd>{draft.recipient}</dd>
            {draft.cc.length > 0 && (
              <>
                <dt>CC</dt>
                <dd>{draft.cc.join(", ")}</dd>
              </>
            )}
            {draft.bcc.length > 0 && (
              <>
                <dt>BCC</dt>
                <dd>{draft.bcc.join(", ")}</dd>
              </>
            )}
            <dt>Subject</dt>
            <dd>{draft.subject}</dd>
          </dl>
          <p className="email-draft-body">{draft.body}</p>
        </>
      )}

      {draft.attachments.length > 0 && (
        <ul className="email-attachments-list" aria-label="Email attachments">
          {draft.attachments.map((id) => (
            <li key={id}>
              <span className="pill--mono">{id}</span>
              <button
                type="button"
                className="btn btn--sm"
                disabled={locked}
                onClick={() => void download(id)}
              >
                Download attachment
              </button>
            </li>
          ))}
        </ul>
      )}

      {draft.status === "sent" && draft.result?.message ? (
        <p className="email-delivery-note" role="status">
          Mock delivery status: {String(draft.result.message)}
        </p>
      ) : null}

      <div className="email-draft-actions">
        {editing ? (
          <>
            <button type="button" disabled={locked} onClick={() => void save()}>
              Save edit
            </button>
            <button
              type="button"
              disabled={locked}
              onClick={() => {
                setEditing(false);
                syncFormFields(draft);
              }}
            >
              Discard edit
            </button>
          </>
        ) : (
          <button
            type="button"
            disabled={locked || terminalState}
            onClick={() => setEditing(true)}
          >
            Edit
          </button>
        )}

        <button type="button" disabled={locked} onClick={() => void copy()}>
          Copy
        </button>

        {draft.status === "approved" ? (
          <button
            type="button"
            disabled={locked || terminalState}
            onClick={() => void sendOnly()}
          >
            Send (mock)
          </button>
        ) : (
          <>
            <button
              type="button"
              disabled={locked || terminalState}
              onClick={() => void approveOnly()}
            >
              Approve
            </button>
            <button
              type="button"
              disabled={locked || terminalState}
              onClick={() => void approveSend()}
            >
              Approve and send (mock)
            </button>
          </>
        )}

        <button
          type="button"
          disabled={locked || terminalState}
          onClick={() => void run(() => cancelEmailDraft(draft.id))}
        >
          Cancel
        </button>
        <button
          type="button"
          disabled={locked || draft.status === "sent"}
          onClick={() => void handleDelete()}
        >
          Delete
        </button>
        <button type="button" disabled={locked} onClick={() => void toggleHistory()}>
          {historyOpen ? "Hide history" : "History"}
        </button>
      </div>

      {historyOpen && (
        <div className="email-history-panel">
          {versions && (
            <div>
              <strong>Versions ({versions.length})</strong>
              <ul>
                {versions.map((v) => (
                  <li key={v.version}>
                    v{v.version} ({v.status}): {v.subject}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {auditEvents && (
            <div>
              <strong>Audit Trail ({auditEvents.length})</strong>
              <ul>
                {auditEvents.map((ev, idx) => (
                  <li key={`${ev.occurred_at}-${idx}`}>
                    {ev.action} (v{ev.version}) — {ev.occurred_at}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}

      {busy && <p role="status">Working…</p>}
      {error && <p role="alert">{error}</p>}
      {notice && <p role="status">{notice}</p>}
    </section>
  );
}

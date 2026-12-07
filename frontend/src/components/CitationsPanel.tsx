import { useState } from "react";
import type { AgentResponseStatus } from "../schemas/apiSchemas";
import { parseSourceAttribution } from "../utils/citations";

export interface CitationsPanelProps {
  sources: string[];
  status: AgentResponseStatus;
}

export function CitationsPanel({ sources, status }: CitationsPanelProps) {
  const [copiedSource, setCopiedSource] = useState<string | null>(null);

  // Never render source citations when output was blocked by guardrails.
  if (status === "blocked" || sources.length === 0) {
    return null;
  }

  const handleCopy = async (rawSource: string) => {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(rawSource).catch(() => undefined);
      setCopiedSource(rawSource);
    }
  };

  return (
    <section className="subpanel" aria-label="Sources and document citations">
      <div className="subpanel-header">
        <h3 className="subpanel-title">Sources &amp; Citations ({sources.length})</h3>
      </div>

      <ul className="citations-list">
        {sources.map((raw, index) => {
          const parsed = parseSourceAttribution(raw);
          return (
            <li key={`${raw}-${index}`} className="citation-item">
              <div className="citation-badges">
                <span
                  className={`pill ${parsed.isSynthetic ? "pill--warning" : "pill--info"}`}
                >
                  {parsed.isSynthetic
                    ? "Synthetic Demo"
                    : parsed.kind === "document"
                      ? "Document Corpus"
                      : "Verified Source"}
                </span>

                {parsed.documentName ? (
                  <span className="pill pill--neutral">
                    Doc: {parsed.documentName}
                  </span>
                ) : null}

                {parsed.pageNumber !== null ? (
                  <span className="pill pill--neutral pill--mono">
                    Page {parsed.pageNumber}
                  </span>
                ) : null}

                {parsed.section ? (
                  <span className="pill pill--neutral">
                    Section: {parsed.section}
                  </span>
                ) : null}

                {parsed.chunkId ? (
                  <span className="pill pill--neutral pill--mono">
                    {parsed.chunkId}
                  </span>
                ) : null}
              </div>

              <div className="citation-raw-row">
                <code className="citation-raw">{parsed.raw}</code>
                <button
                  type="button"
                  className="btn btn--sm"
                  onClick={() => void handleCopy(parsed.raw)}
                >
                  {copiedSource === parsed.raw ? "Copied" : "Copy"}
                </button>
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

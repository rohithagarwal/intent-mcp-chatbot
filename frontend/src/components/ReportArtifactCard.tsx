import { useState } from "react";
import { downloadReportArtifact } from "../api/agentApi";
import type { ReportArtifactMetadata } from "../schemas/apiSchemas";

export interface ReportArtifactCardProps {
  artifacts: ReportArtifactMetadata[];
}

function formatBytes(sizeBytes: number): string {
  if (sizeBytes < 1024) {
    return `${sizeBytes} B`;
  }
  const kb = sizeBytes / 1024;
  if (kb < 1024) {
    return `${kb.toFixed(1)} KB`;
  }
  return `${(kb / 1024).toFixed(2)} MB`;
}

export function ReportArtifactCard({ artifacts }: ReportArtifactCardProps) {
  const [downloadingId, setDownloadingId] = useState<string | null>(null);
  const [downloadedId, setDownloadedId] = useState<string | null>(null);
  const [downloadError, setDownloadError] = useState<string | null>(null);

  if (!artifacts || artifacts.length === 0) {
    return null;
  }

  const handleDownload = async (artifact: ReportArtifactMetadata) => {
    setDownloadingId(artifact.artifact_id);
    setDownloadError(null);
    try {
      const { blob, filename } = await downloadReportArtifact(artifact);
      if (
        typeof window !== "undefined" &&
        typeof URL.createObjectURL === "function"
      ) {
        const objectUrl = URL.createObjectURL(blob);
        const anchor = document.createElement("a");
        anchor.href = objectUrl;
        anchor.download = filename;
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
        window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
      }
      setDownloadedId(artifact.artifact_id);
      window.setTimeout(() => setDownloadedId(null), 2200);
    } catch (err) {
      setDownloadError(
        err instanceof Error ? err.message : "Failed to download report.",
      );
    } finally {
      setDownloadingId(null);
    }
  };

  return (
    <section
      className="artifacts-section"
      aria-label="Generated downloadable reports"
    >
      <div className="panel-header-row">
        <span className="panel-title">
          Generated Reports ({artifacts.length})
        </span>
        <span className="pill pill--neutral">Synthetic Demo Artifact</span>
      </div>

      {downloadError ? (
        <p className="artifact-error" role="alert">
          {downloadError}
        </p>
      ) : null}

      <ul className="artifacts-list">
        {artifacts.map((artifact) => {
          const isBusy = downloadingId === artifact.artifact_id;
          const isDone = downloadedId === artifact.artifact_id;
          return (
            <li key={artifact.artifact_id} className="artifact-card">
              <div className="artifact-info">
                <div className="artifact-title-row">
                  <span className="pill pill--info pill--mono">
                    {artifact.report_format.toUpperCase()}
                  </span>
                  <strong className="artifact-title">{artifact.title}</strong>
                </div>
                <div className="artifact-meta">
                  <span className="pill--mono">{artifact.filename}</span>
                  <span>{formatBytes(artifact.size_bytes)}</span>
                  <span>{artifact.record_count} records</span>
                </div>
              </div>

              <button
                type="button"
                className="btn btn--sm btn--primary"
                disabled={isBusy}
                onClick={() => void handleDownload(artifact)}
              >
                {isBusy
                  ? "Downloading..."
                  : isDone
                    ? "Downloaded"
                    : `Download ${artifact.report_format.toUpperCase()}`}
              </button>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

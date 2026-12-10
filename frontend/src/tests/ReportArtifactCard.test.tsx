import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ReportArtifactCard } from "../components/ReportArtifactCard";
import { downloadReportArtifact } from "../api/agentApi";
import type { ReportArtifactMetadata } from "../schemas/apiSchemas";

const SAMPLE_ARTIFACT: ReportArtifactMetadata = {
  artifact_id: "rep_AbCdEfGhIjKlMnOpQrStUvWx",
  title: "Delayed Projects Risk & Recovery Report",
  filename: "delayed_projects_20261210.pdf",
  report_type: "delayed_projects",
  report_format: "pdf",
  content_type: "application/pdf",
  size_bytes: 12800,
  sha256: "a".repeat(64),
  record_count: 11,
  download_url: "/api/v1/reports/rep_AbCdEfGhIjKlMnOpQrStUvWx/download",
  created_at: "2026-12-10T08:00:00+00:00",
  is_synthetic: true,
};

describe("ReportArtifactCard & artifact download", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders report format, title, size, record count, and downloads securely", async () => {
    const user = userEvent.setup();
    const createUrlSpy = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:mock-report-url");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    const fetchSpy = vi.fn().mockResolvedValue(
      new Response(new Blob(["%PDF-1.4 sample"], { type: "application/pdf" }), {
        status: 200,
        headers: { "X-Request-ID": "req-dl-1" },
      }),
    );
    vi.stubGlobal("fetch", fetchSpy);

    render(<ReportArtifactCard artifacts={[SAMPLE_ARTIFACT]} />);

    expect(screen.getByText("Delayed Projects Risk & Recovery Report")).toBeInTheDocument();
    expect(screen.getByText("12.5 KB")).toBeInTheDocument();
    expect(screen.getByText("11 records")).toBeInTheDocument();

    const btn = screen.getByRole("button", { name: /Download PDF/i });
    await user.click(btn);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Downloaded/i })).toBeInTheDocument();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(createUrlSpy).toHaveBeenCalledTimes(1);
  });

  it("rejects tampered or traversal download URLs before fetching", async () => {
    const badArtifact: ReportArtifactMetadata = {
      ...SAMPLE_ARTIFACT,
      download_url: "/api/v1/reports/../../etc/passwd/download",
    };
    await expect(downloadReportArtifact(badArtifact)).rejects.toThrow(/Invalid report download path/i);
  });

  it("shows a readable error when download authorization fails", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: "Forbidden" }), { status: 403 }),
      ),
    );

    render(<ReportArtifactCard artifacts={[SAMPLE_ARTIFACT]} />);
    await user.click(screen.getByRole("button", { name: /Download PDF/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/HTTP 403/i);
  });
});

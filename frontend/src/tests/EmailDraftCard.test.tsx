import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { configureAccessTokenProvider } from "../api/client";
import { EmailDraftCard } from "../components/EmailDraftCard";

const artifactId = "rep_AttachmentId123456789012";
const draft = {
  id: "eml_test",
  recipient: "rohit@example.test",
  cc: [],
  bcc: [],
  subject: "Status",
  body: "Old body",
  tone: "professional" as const,
  attachments: [artifactId],
  status: "draft_created" as const,
  version: 1,
  created_at: "2026-12-10T00:00:00Z",
};

function response(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", "X-Request-ID": "req-test" },
  });
}

describe("EmailDraftCard", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    configureAccessTokenProvider(async () => "bearer-token-123");
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock-att");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  });

  afterEach(() => {
    configureAccessTokenProvider(null);
  });

  it("saves edits across fields, explicitly approves then mock-sends, and displays backend confirmation", async () => {
    const updated = {
      ...draft,
      recipient: "lead@example.test",
      cc: ["pm@example.test"],
      subject: "Updated Subject",
      tone: "formal" as const,
      body: "Edited body",
      version: 2,
    };
    const approved = { ...updated, status: "approved" as const };
    const sent = {
      ...approved,
      status: "sent" as const,
      result: { message: "Mock delivery successful — no real email was sent." },
    };
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(response(updated))
      .mockResolvedValueOnce(response(approved))
      .mockResolvedValueOnce(response(sent));

    render(<EmailDraftCard initialDraft={draft} />);
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Recipient"), { target: { value: "lead@example.test" } });
    fireEvent.change(screen.getByLabelText("CC"), { target: { value: "pm@example.test" } });
    fireEvent.change(screen.getByLabelText("Subject"), { target: { value: "Updated Subject" } });
    fireEvent.change(screen.getByLabelText("Tone"), { target: { value: "formal" } });
    fireEvent.change(screen.getByLabelText("Email body"), { target: { value: "Edited body" } });
    fireEvent.click(screen.getByRole("button", { name: "Save edit" }));
    await screen.findByText(/Draft updated/);

    fireEvent.click(screen.getByRole("button", { name: /Approve and send/ }));
    await screen.findByText("Mock delivery successful — no real email was sent.");
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("downloads attachments with Authorization header, shows history, and locks controls after delete", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(new Blob(["%PDF-1.4"], { type: "application/pdf" }), {
          status: 200,
          headers: {
            "Content-Type": "application/pdf",
            "Content-Disposition": 'attachment; filename="delayed_projects.pdf"',
          },
        }),
      )
      .mockResolvedValueOnce(response([draft]))
      .mockResolvedValueOnce(
        response([{ action: "created", version: 1, occurred_at: "2026-12-10T00:00:00Z", details: "{}" }]),
      )
      .mockResolvedValueOnce(new Response(null, { status: 204 }));

    render(<EmailDraftCard initialDraft={draft} />);

    fireEvent.click(screen.getByRole("button", { name: "Download attachment" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(fetchMock.mock.calls[0]?.[1]?.headers).toMatchObject({
      Authorization: "Bearer bearer-token-123",
    });

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText(/Versions \(1\)/);
    await screen.findByText(/Audit Trail \(1\)/);

    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await screen.findByText("Draft deleted.");
    expect(screen.getByRole("button", { name: "Edit" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
  });

  it("shows API errors without displaying a successful status", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response({ detail: "Permission denied" }, 403));
    render(<EmailDraftCard initialDraft={draft} />);
    fireEvent.click(screen.getByRole("button", { name: /Approve and send/ }));
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect(screen.queryByText(/Mock delivery successful/)).toBeNull();
  });
});

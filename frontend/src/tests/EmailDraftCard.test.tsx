import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { EmailDraftCard } from "../components/EmailDraftCard";

const draft = { id:"eml_test",recipient:"rohit@example.test",cc:[],bcc:[],subject:"Status",body:"Old body",tone:"professional",attachments:[],status:"draft_created" as const,version:1,created_at:"2026-12-10T00:00:00Z" };
function response(data: unknown, status=200) { return new Response(JSON.stringify(data), {status,headers:{"Content-Type":"application/json","X-Request-ID":"req-test"}}); }

describe("EmailDraftCard", () => {
  beforeEach(() => { vi.restoreAllMocks(); });
  it("saves edits, explicitly approves then mock-sends, and displays backend confirmation", async () => {
    const updated = {...draft,body:"Edited body",version:2};
    const approved = {...updated,status:"approved" as const};
    const sent = {...approved,status:"sent" as const,result:{message:"Mock delivery successful — no real email was sent."}};
    const fetchMock = vi.spyOn(globalThis,"fetch").mockResolvedValueOnce(response(updated)).mockResolvedValueOnce(response(approved)).mockResolvedValueOnce(response(sent));
    render(<EmailDraftCard initialDraft={draft} />);
    fireEvent.click(screen.getByRole("button",{name:"Edit"}));
    fireEvent.change(screen.getByLabelText("Email body"),{target:{value:"Edited body"}});
    fireEvent.click(screen.getByRole("button",{name:"Save edit"}));
    await screen.findByText(/Draft updated/);
    fireEvent.click(screen.getByRole("button",{name:/Approve and send/}));
    await screen.findByText("Mock delivery successful — no real email was sent.");
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });
  it("shows API errors without displaying a successful status", async () => {
    vi.spyOn(globalThis,"fetch").mockResolvedValueOnce(response({detail:"Permission denied"},403));
    render(<EmailDraftCard initialDraft={draft} />);
    fireEvent.click(screen.getByRole("button",{name:/Approve and send/}));
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect(screen.queryByText(/Mock delivery successful/)).toBeNull();
  });
});

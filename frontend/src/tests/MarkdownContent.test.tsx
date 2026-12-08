import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { MarkdownContent } from "../components/MarkdownContent";

describe("MarkdownContent", () => {
  it("formats bold text, inline code, and nested lists cleanly without HTML parsing", () => {
    const sample = [
      "Based on the retrieved data, here is the status of the projects:",
      "",
      "1. **MCP Gateway Rollout** (Project ID: `PRJ-201`)",
      "  * **Department:** AI Engineering",
      "  * **Status:** pending",
    ].join("\n");

    const { container } = render(<MarkdownContent content={sample} />);

    expect(container.querySelector("ol")).toBeInTheDocument();
    expect(container.querySelector("ul")).toBeInTheDocument();
    expect(container.querySelector("strong")).toHaveTextContent(
      "MCP Gateway Rollout",
    );
    expect(container.querySelector("code")).toHaveTextContent("PRJ-201");
    expect(screen.getByText(/Department:/i)).toBeInTheDocument();
    expect(screen.getByText("pending")).toBeInTheDocument();
  });

  it("keeps raw HTML and dangerous protocols strictly inert", () => {
    const payload =
      'Test <script>alert(1)</script> [bad](javascript:alert(1)) and [ok](https://example.com)';
    const { container } = render(<MarkdownContent content={payload} />);

    expect(container.querySelector("script")).toBeNull();
    expect(screen.getByText(/<script>alert\(1\)<\/script>/i)).toBeInTheDocument();
    expect(container.querySelector('a[href^="javascript:"]')).toBeNull();
    const safeLink = screen.getByRole("link", { name: "ok" });
    expect(safeLink).toHaveAttribute("href", "https://example.com");
  });
});

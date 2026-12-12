export interface QuickPromptItem {
  title: string;
  prompt: string;
  action: "query" | "drafts" | "timesheets";
  category: "Workplace & Projects" | "Reports & Email" | "Timesheet Management";
}

export const QUICK_PROMPTS: QuickPromptItem[] = [
  {
    category: "Workplace & Projects",
    title: "Ask the Workplace Assistant",
    prompt: "Show all active projects and their owners",
    action: "query",
  },
  {
    category: "Workplace & Projects",
    title: "Explore Project Performance",
    prompt: "Compare active projects with the project allocation policy",
    action: "query",
  },
  {
    category: "Workplace & Projects",
    title: "Check Delayed Projects",
    prompt: "Show all delayed projects and their deadlines",
    action: "query",
  },
  {
    category: "Reports & Email",
    title: "Generate a Report",
    prompt: "Generate a PDF report of delayed projects",
    action: "query",
  },
  {
    category: "Reports & Email",
    title: "Draft an Email",
    prompt: "Draft an email to Rohit Sharma about the delayed NextGen Gateway v2 project",
    action: "query",
  },
  {
    category: "Reports & Email",
    title: "Generate Report + Draft Email",
    prompt:
      "Generate a PDF report of delayed projects and draft an email to the AI Engineering department head summarizing the delays.",
    action: "query",
  },
  {
    category: "Reports & Email",
    title: "View and Edit Email Drafts",
    prompt: "Open saved email drafts, version history, approvals, and mock delivery",
    action: "drafts",
  },
  {
    category: "Timesheet Management",
    title: "Log Working Hours",
    prompt: "Log 8 hours for the MCP Gateway Rollout project yesterday",
    action: "query",
  },
  {
    category: "Timesheet Management",
    title: "View My Timesheet",
    prompt: "Show my timesheet entries for this week",
    action: "query",
  },
  {
    category: "Timesheet Management",
    title: "Update Timesheet",
    prompt: "Update my last timesheet entry to 6.5 hours",
    action: "query",
  },
  {
    category: "Timesheet Management",
    title: "Submit Timesheet",
    prompt: "Submit my draft timesheets for approval",
    action: "query",
  },
  {
    category: "Timesheet Management",
    title: "Approval Queue",
    prompt: "Open saved timesheets, simulated manager approvals, and audit history",
    action: "timesheets",
  },
  {
    category: "Timesheet Management",
    title: "Timesheet Reports",
    prompt: "Generate a PDF weekly timesheet summary report",
    action: "query",
  },
];

const CATEGORIES: QuickPromptItem["category"][] = [
  "Workplace & Projects",
  "Reports & Email",
  "Timesheet Management",
];

export interface QuickPromptsDrawerProps {
  disabled?: boolean;
  onSelectPrompt: (prompt: string) => void;
  onOpenDrafts?: () => void;
  onOpenTimesheets?: () => void;
  onClose: () => void;
}

export function QuickPromptsDrawer({
  disabled = false,
  onSelectPrompt,
  onOpenDrafts,
  onOpenTimesheets,
  onClose,
}: QuickPromptsDrawerProps) {
  return (
    <aside className="skills-sidebar" aria-label="Quick Prompts">
      <div className="drawer-header">
        <h2>Quick Prompts ({QUICK_PROMPTS.length})</h2>
        <button
          type="button"
          className="btn btn--sm btn--ghost"
          onClick={onClose}
        >
          Close
        </button>
      </div>
      <p className="header-subtitle">
        Select any sample query to run it or open a workspace drawer.
      </p>

      {CATEGORIES.map((category) => {
        const items = QUICK_PROMPTS.filter((item) => item.category === category);
        return (
          <section key={category} className="prompt-group">
            <h3 className="prompt-group-title">{category}</h3>
            <div className="prompt-group-list">
              {items.map((item) => (
                <button
                  key={item.title}
                  type="button"
                  className="prompt-item"
                  disabled={disabled}
                  onClick={() => {
                    onClose();
                    if (item.action === "drafts" && onOpenDrafts) {
                      onOpenDrafts();
                      return;
                    }
                    if (item.action === "timesheets" && onOpenTimesheets) {
                      onOpenTimesheets();
                      return;
                    }
                    onSelectPrompt(item.prompt);
                  }}
                >
                  <span className="starter-chip-title">{item.title}</span>
                  <span className="starter-chip-prompt">{item.prompt}</span>
                </button>
              ))}
            </div>
          </section>
        );
      })}
    </aside>
  );
}

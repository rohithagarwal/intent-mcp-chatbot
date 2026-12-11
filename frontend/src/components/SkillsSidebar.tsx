import type { IntentName } from "../schemas/apiSchemas";
import type { SkillsState } from "../state/chatContext";

const CAPABILITY_LABELS: Record<IntentName, string> = {
  get_employee_details: "Employee Lookup",
  get_projects: "Projects",
  get_tasks: "Tasks",
  get_customer_activity: "Customer Activity",
  search_documents: "Document Search",
  compare_projects_with_policy: "Policy Comparison",
  get_department_info: "Department Info",
  generate_report: "Report Generation",
  draft_email: "Email Drafting",
  generate_report_and_draft_email: "Report and Email Draft",
  log_timesheet: "Log Timesheet",
  view_timesheets: "View Timesheets",
  update_timesheet: "Update Timesheet",
  submit_timesheet: "Submit Timesheet",
  approve_timesheet: "Approve Timesheet",
  general_conversation: "General Chat",
  ambiguous: "Clarification",
  unsupported: "Out of Scope",
};

export interface SkillsSidebarProps {
  skills: SkillsState;
  onClose?: () => void;
}

/**
 * Read-only capabilities drawer displaying user-friendly skill metadata only.
 * Internal permissions, dependency graphs, operation schemas, and implementation
 * details are intentionally omitted from the UI.
 */
export function SkillsSidebar({ skills, onClose }: SkillsSidebarProps) {
  return (
    <aside className="skills-sidebar" aria-label="Available assistant skills">
      <div className="sidebar-heading-row">
        <div className="sidebar-heading-group">
          <h2 className="sidebar-heading">Available Skills</h2>
          <span className="pill pill--neutral pill--mono">
            {skills.items.length}
          </span>
        </div>
        {onClose ? (
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            onClick={onClose}
            aria-label="Close capabilities drawer"
          >
            Close
          </button>
        ) : null}
      </div>
      <p className="sidebar-note">
        Read-only catalog of active workspace capabilities. All routing and
        access checks run on the server.
      </p>

      {skills.status === "loading" ? (
        <p className="sidebar-note" role="status">
          Loading capabilities...
        </p>
      ) : null}

      {skills.status === "error" ? (
        <div className="error-banner tone--unavailable" role="alert">
          <p className="error-banner-title">Skills Unavailable</p>
          <p className="error-banner-detail">
            {skills.errorMessage || "Could not load registered skills."}
          </p>
        </div>
      ) : null}

      {skills.status === "ready" && skills.items.length === 0 ? (
        <p className="sidebar-note">No skills reported by backend.</p>
      ) : null}

      {skills.items.length > 0 ? (
        <ul className="skills-list">
          {skills.items.map((skill) => (
            <li key={skill.name} className="skill-card">
              <div className="skill-card-header">
                <span className="skill-name">{skill.name}</span>
                <span
                  className={`pill ${skill.enabled ? "pill--success" : "pill--warning"}`}
                >
                  {skill.enabled ? "Available" : "Unavailable"}
                </span>
              </div>
              <p className="skill-description">{skill.description}</p>
              <div className="skill-capabilities">
                {skill.capabilities.map((capability) => (
                  <span key={capability} className="capability-chip">
                    {CAPABILITY_LABELS[capability] ?? capability}
                  </span>
                ))}
              </div>
            </li>
          ))}
        </ul>
      ) : null}
    </aside>
  );
}

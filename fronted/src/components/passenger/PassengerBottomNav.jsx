import { Map, MapPin, ShieldAlert } from "lucide-react";

const navigationItems = [
  { id: "map", label: "Live map", Icon: Map },
  { id: "destination", label: "Destination", Icon: MapPin },
  { id: "issue", label: "Report issue", Icon: ShieldAlert },
];

export default function PassengerBottomNav({ activeView, onViewChange, emergencyIssueState }) {
  if (activeView !== "map") return null;

  return (
    <nav className="dock passenger-dock" aria-label="Passenger trip actions">
      {navigationItems.map(({ id, label, Icon }) => {
        const active = activeView === id;
        const issueStatus = id === "issue" && ["sent", "acknowledged"].includes(emergencyIssueState);

        return (
          <button
            className={`passenger-dock-item ${active ? "dock-active" : ""} ${id === "issue" ? "passenger-dock-issue" : ""}`}
            key={id}
            type="button"
            aria-current={active ? "page" : undefined}
            aria-haspopup={id === "map" ? undefined : "dialog"}
            aria-label={label}
            onClick={() => onViewChange(active && id !== "map" ? "map" : id)}
          >
            <span className="dock-icon-wrap">
              <Icon size={20} strokeWidth={2} aria-hidden="true" />
              {issueStatus && <span className="dock-status-dot" aria-hidden="true" />}
            </span>
            <span className="dock-label">{label}</span>
            {issueStatus && (
              <span className="sr-only">
                {emergencyIssueState === "acknowledged" ? "Conductor acknowledged" : "Issue sent"}
              </span>
            )}
          </button>
        );
      })}
    </nav>
  );
}
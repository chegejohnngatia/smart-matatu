import { useMemo } from "react";
import { Clock3, Map, MapPin } from "lucide-react";
import { calculateRouteProgress } from "./journeyProgress";

export default function PassengerSummary({ trip, location, journeyContext, journeyProgress, locationStatus, updatedLabel, error }) {
  const progress = useMemo(
    () => calculateRouteProgress(trip.stages, location),
    [trip.stages, location]
  );
  const eta = Number(journeyProgress?.eta);
  const etaLabel = journeyContext
    ? Number.isFinite(eta) ? `${Math.max(1, Math.round(eta))} min` : "Unavailable"
    : "Set a destination";
  const locationLabel = locationStatus === "live"
    ? "Live location"
    : locationStatus === "offline"
      ? "Last reported location"
      : "Connecting to vehicle";

  return (
    <section className="passenger-summary" aria-label="Current trip summary">
      <div className="summary-route-line">
        <span className="summary-route-icon" aria-hidden="true"><Map size={16} /></span>
        <strong className="summary-route-name">{trip.route || "Route details loading"}</strong>
        <span className={`summary-location-state summary-location-${locationStatus}`}>
          <span className="summary-location-dot" aria-hidden="true" />
          {locationLabel}
        </span>
      </div>
      <div className="summary-details">
        <div className="summary-next-stop">
          <MapPin size={16} aria-hidden="true" />
          <span className="summary-detail-copy">
            <span className="summary-detail-label">Next stage</span>
            <strong>{progress?.to?.name || (location ? "Route stage unavailable" : "Waiting for location")}</strong>
          </span>
        </div>
        <div className="summary-eta">
          <Clock3 size={16} aria-hidden="true" />
          <span className="summary-detail-copy">
            <span className="summary-detail-label">Your ETA</span>
            <strong className="tabular-nums">{etaLabel}</strong>
          </span>
        </div>
      </div>
      <div className="summary-updated">
        <span>{updatedLabel}</span>
        {error && <span className="summary-error" role="status">{error}</span>}
      </div>
    </section>
  );
}
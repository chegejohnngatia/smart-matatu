import { useMemo, useState } from "react";
import { AlertCircle, Check, Clock3, MapPin, RefreshCw, X } from "lucide-react";
import JourneyProgress from "./JourneyProgress";
import LocationStats from "./LocationStats";

function estimateEta(stage, location) {
  const values = [stage?.latitude, stage?.longitude, location?.latitude, location?.longitude, location?.speed];
  if (values.some((value) => value == null || !Number.isFinite(Number(value)))) return null;

  const speed = Number(location.speed);
  if (speed <= 0) return null;

  const radians = (degrees) => degrees * Math.PI / 180;
  const latitudeDelta = radians(Number(stage.latitude) - Number(location.latitude));
  const longitudeDelta = radians(Number(stage.longitude) - Number(location.longitude));
  const startLatitude = radians(Number(location.latitude));
  const endLatitude = radians(Number(stage.latitude));
  const a = Math.sin(latitudeDelta / 2) ** 2
    + Math.cos(startLatitude) * Math.cos(endLatitude) * Math.sin(longitudeDelta / 2) ** 2;
  const boundedA = Math.max(0, Math.min(1, a));
  const distanceKm = 6371 * 2 * Math.atan2(Math.sqrt(boundedA), Math.sqrt(1 - boundedA));
  return distanceKm / speed * 60;
}

function formatMinutes(value) {
  return Number.isFinite(value) ? `${Math.max(1, Math.round(value))} min` : "Unavailable";
}

function StateMessage({ state, destinationName }) {
  if (state === "pending") {
    return (
      <div className="workflow-state workflow-state-pending" role="status">
        <Clock3 size={18} aria-hidden="true" />
        <p>{destinationName ? `Waiting for the conductor to approve ${destinationName}.` : "Your destination request is waiting for the conductor."}</p>
      </div>
    );
  }
  if (state === "approved") {
    return (
      <div className="workflow-state workflow-state-approved" role="status">
        <Check size={18} aria-hidden="true" />
        <p>Your new destination is approved: {destinationName || "the selected stop"}.</p>
      </div>
    );
  }
  if (state === "rejected") {
    return (
      <div className="workflow-state workflow-state-rejected" role="status">
        <X size={18} aria-hidden="true" />
        <p>{destinationName ? `${destinationName} was declined. Your current destination is unchanged.` : "Your request was declined. Your current destination is unchanged."}</p>
      </div>
    );
  }
  return null;
}

export default function DestinationChangePanel({
  trip,
  journeyContext,
  journeyStatus,
  journeyAccessState,
  journeyStatusError,
  journeyStatusFetching,
  onRetryJourneyStatus,
  destination,
  setDestination,
  onRegister,
  submitting,
  connected,
  destinationChangeState,
  requestedDestinationName,
  destinationChangeError,
  onRequestDestinationChange,
  location,
  locationStatus,
  journeyProgress,
  heading,
  history,
  isOnline,
}) {
  const [newDestinationStageId, setNewDestinationStageId] = useState("");
  const currentDestination = journeyStatus?.journey?.destination;
  const currentDestinationStageId = journeyStatus?.journey?.destination_stage_id;
  const selectedStage = useMemo(
    () => trip.stages?.find((stage) => String(stage.id) === String(newDestinationStageId)),
    [newDestinationStageId, trip.stages]
  );
  const previewEta = isOnline && locationStatus === "live"
    ? estimateEta(selectedStage, location)
    : null;
  const currentEta = journeyProgress?.eta == null ? null : Number(journeyProgress.eta);
  const etaImpact = Number.isFinite(previewEta) && Number.isFinite(currentEta)
    ? previewEta - currentEta
    : null;
  const blocked = (
    !journeyContext
    || !journeyStatus?.journey
    || journeyAccessState === "invalid"
    || journeyAccessState === "inactive"
    || !isOnline
    || destinationChangeState === "pending"
    || destinationChangeState === "submitting"
  );

  const submitDestinationChange = async (event) => {
    event.preventDefault();
    if (!newDestinationStageId || blocked) return;
    const accepted = await onRequestDestinationChange(newDestinationStageId);
    if (accepted) setNewDestinationStageId("");
  };

  return (
    <div className="sheet-panel-content">
      {journeyStatusError && (
        <div className="journey-status-message" role="alert">
          <p>{journeyStatusError}</p>
          {journeyAccessState !== "invalid" && journeyAccessState !== "inactive" && (
            <button
              className="btn btn-ghost min-h-11 shrink-0"
              type="button"
              onClick={() => { void onRetryJourneyStatus(); }}
              disabled={!isOnline || journeyStatusFetching}
            >
              <RefreshCw size={16} aria-hidden="true" />
              {journeyStatusFetching ? "Checking" : "Retry"}
            </button>
          )}
        </div>
      )}

      {!journeyContext ? (
        <form className="destination-registration" onSubmit={onRegister}>
          <div className="sheet-intro">
            <h3>Where are you heading?</h3>
            <p>Choose your drop-off point to start following this trip.</p>
          </div>
          <label className="form-control gap-2" htmlFor="passenger-destination">
            <span className="label-text font-medium">Drop-off stage</span>
            <select
              className="select select-bordered min-h-12 w-full"
              id="passenger-destination"
              value={destination}
              onChange={(event) => setDestination(event.target.value)}
              disabled={!connected}
              required
            >
              <option value="" disabled>{connected ? "Choose a route stage" : "Route stages are loading"}</option>
              {trip.stages?.map((stage) => <option key={stage.id} value={stage.id}>{stage.name}</option>)}
            </select>
          </label>
          <button className="btn btn-primary min-h-12 w-full" type="submit" disabled={!connected || submitting || !destination}>
            {submitting ? "Starting your trip…" : "Start trip"}
          </button>
          {!isOnline && <p className="panel-helper" role="status">Reconnect to start your trip.</p>}
        </form>
      ) : (
        <>
          <div className="current-destination-row">
            <span className="destination-icon" aria-hidden="true"><MapPin size={19} /></span>
            <div className="min-w-0">
              <span className="summary-detail-label">Current drop-off</span>
              <strong className="block truncate">{currentDestination || "Loading your destination"}</strong>
            </div>
          </div>

          <StateMessage state={destinationChangeState} destinationName={requestedDestinationName} />

          {destinationChangeError && (
            <div className="journey-status-message" role="alert">
              <AlertCircle size={18} aria-hidden="true" />
              <p>{destinationChangeError}</p>
            </div>
          )}

          <form className="destination-change-form" onSubmit={submitDestinationChange}>
            <label className="form-control gap-2" htmlFor="new-destination-stage">
              <span className="label-text font-medium">New drop-off point</span>
              <select
                className="select select-bordered min-h-12 w-full"
                id="new-destination-stage"
                value={newDestinationStageId}
                onChange={(event) => setNewDestinationStageId(event.target.value)}
                disabled={blocked}
                required
              >
                <option value="" disabled>{journeyStatus?.journey ? "Choose another stage" : "Checking trip status"}</option>
                {trip.stages
                  ?.filter((stage) => String(stage.id) !== String(currentDestinationStageId))
                  .map((stage) => <option key={stage.id} value={stage.id}>{stage.name}</option>)}
              </select>
            </label>

            {selectedStage && (
              <div className="destination-preview">
                <div className="preview-value">
                  <span>Approx. arrival</span>
                  <strong className="tabular-nums">{previewEta == null ? "Unavailable" : `~${formatMinutes(previewEta)}`}</strong>
                </div>
                <div className="preview-value">
                  <span>ETA change</span>
                  <strong className="tabular-nums">
                    {etaImpact == null
                      ? "Unavailable"
                      : Math.abs(etaImpact) < 0.5
                        ? "About the same"
                        : `${Math.round(Math.abs(etaImpact))} min ${etaImpact > 0 ? "later" : "sooner"}`}
                  </strong>
                </div>
                <div className="preview-value">
                  <span>Fare impact</span>
                  <strong>Not available</strong>
                </div>
                <p>ETA is a straight-line estimate using the current location and speed; traffic and stops can change it.</p>
                <p>Fare details aren’t included in this route information.</p>
              </div>
            )}

            <button
              className="btn btn-primary min-h-12 w-full"
              type="submit"
              disabled={blocked || !newDestinationStageId}
            >
              {destinationChangeState === "submitting" ? "Sending request…" : "Request this destination"}
            </button>
            {!isOnline && <p className="panel-helper" role="status">Reconnect to request a destination change.</p>}
          </form>

          <details className="journey-more-details">
            <summary>Trip details</summary>
            <div className="journey-more-content">
              <JourneyProgress stages={trip.stages} location={location} />
              <LocationStats
                speed={location?.speed == null ? null : Number(location.speed).toFixed(0)}
                heading={heading}
                accuracy={location?.accuracy == null ? null : Number(location.accuracy).toFixed(0)}
              />
              <div className="journey-history">
                <h3>Recent journeys</h3>
                {history.length === 0
                  ? <p className="panel-helper">No recent journeys.</p>
                  : (
                    <ul>
                      {history.slice(0, 5).map((item) => (
                        <li key={item.id}>
                          <span>{item.destination}</span>
                          <span className="badge badge-ghost">{item.status}</span>
                        </li>
                      ))}
                    </ul>
                  )}
              </div>
            </div>
          </details>
        </>
      )}
    </div>
  );
}
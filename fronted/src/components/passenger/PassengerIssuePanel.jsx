import { useState } from "react";
import { AlertCircle, Bus, Check, CircleHelp, HeartPulse, ShieldAlert } from "lucide-react";

const issueCategories = [
  { label: "Safety concern", Icon: ShieldAlert },
  { label: "Vehicle problem", Icon: Bus },
  { label: "Feeling unwell", Icon: HeartPulse },
  { label: "Need assistance", Icon: CircleHelp },
];

function formatDate(value) {
  if (!value) return "Time unavailable";
  const timestamp = /(?:Z|[+-]\d{2}:\d{2})$/i.test(value)
    ? value
    : `${value.replace(" ", "T")}Z`;
  const date = new Date(timestamp);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function IssueTracker({ acknowledged, createdAt, acknowledgedAt }) {
  return (
    <div className="issue-tracker" aria-label={acknowledged ? "Issue acknowledged by the conductor" : "Issue sent; awaiting conductor acknowledgment"}>
      <ol className={`issue-tracker-steps ${acknowledged ? "issue-tracker-acknowledged" : ""}`}>
        <li className="issue-tracker-step issue-tracker-step-complete">
          <span className="issue-step-marker"><Check size={14} aria-hidden="true" /></span>
          <span><strong>Sent</strong><small>{formatDate(createdAt)}</small></span>
        </li>
        <li className={`issue-tracker-step ${acknowledged ? "issue-tracker-step-complete" : "issue-tracker-step-waiting"}`}>
          <span className="issue-step-marker">{acknowledged ? <Check size={14} aria-hidden="true" /> : <span aria-hidden="true" />}</span>
          <span>
            <strong>{acknowledged ? "Conductor acknowledged" : "Waiting for conductor"}</strong>
            <small>{acknowledged ? formatDate(acknowledgedAt) : "We’ll update this when they’ve seen it."}</small>
          </span>
        </li>
      </ol>
      {acknowledged && (
        <p className="issue-acknowledgment-note" role="status">
          Acknowledged means the conductor saw your alert; it does not mean the issue is resolved.
        </p>
      )}
    </div>
  );
}

export default function PassengerIssuePanel({
  journeyContext,
  journeyStatus,
  journeyAccessState,
  journeyStatusError,
  journeyStatusFetching,
  onRetryJourneyStatus,
  isOnline,
  emergencyIssueState,
  emergencyIssueDescription,
  setEmergencyIssueDescription,
  emergencyIssueError,
  emergencyIssueSubmitting,
  emergencyIssueUnavailable,
  onBeginEmergencyConfirmation,
  onCancelEmergencyConfirmation,
  onSubmitEmergencyIssue,
  onGoToDestination,
}) {
  const [selectedCategory, setSelectedCategory] = useState("");
  const [quickNote, setQuickNote] = useState("");
  const message = selectedCategory
    ? `${selectedCategory}${quickNote.trim() ? `: ${quickNote.trim()}` : ""}`
    : "";
  const blocked = (
    !journeyContext
    || !journeyStatus?.journey
    || journeyAccessState === "invalid"
    || journeyAccessState === "inactive"
    || journeyStatus.journey.status !== "waiting"
    || !isOnline
    || emergencyIssueSubmitting
    || emergencyIssueUnavailable
    || emergencyIssueState === "sent"
    || emergencyIssueState === "acknowledged"
  );

  const beginConfirmation = (event) => {
    event.preventDefault();
    if (!selectedCategory || blocked) return;
    setEmergencyIssueDescription(message);
    onBeginEmergencyConfirmation(message);
  };

  return (
    <div className="sheet-panel-content issue-panel-content">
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
              {journeyStatusFetching ? "Checking" : "Retry"}
            </button>
          )}
        </div>
      )}

      {emergencyIssueError && (
        <div className="journey-status-message issue-error-message" role="alert">
          <AlertCircle size={18} aria-hidden="true" />
          <p>{emergencyIssueError}</p>
        </div>
      )}

      {!journeyContext && (
        <div className="issue-registration-needed">
          <p>Set a drop-off point before sending an issue report.</p>
          <button className="btn btn-outline min-h-12 w-full" type="button" onClick={onGoToDestination}>
            Choose a destination
          </button>
        </div>
      )}

      {journeyContext && ["idle", "confirming"].includes(emergencyIssueState) && (
        <>
          {emergencyIssueState === "idle" && (
            <form className="issue-report-form" onSubmit={beginConfirmation}>
              <fieldset disabled={blocked}>
                <legend className="issue-prompt">What do you need help with?</legend>
                <div className="issue-category-list" role="group" aria-label="Choose an issue category">
                  {issueCategories.map(({ label, Icon }) => (
                    <button
                      className={`issue-category ${selectedCategory === label ? "issue-category-selected" : ""}`}
                      key={label}
                      type="button"
                      aria-pressed={selectedCategory === label}
                      onClick={() => {
                        setSelectedCategory(label);
                        setEmergencyIssueDescription(label);
                      }}
                    >
                      <Icon size={18} strokeWidth={2} aria-hidden="true" />
                      <span>{label}</span>
                    </button>
                  ))}
                </div>
              </fieldset>

              <label className="form-control gap-2" htmlFor="passenger-issue-note">
                <span className="label-text font-medium">Quick note <span className="text-base-content/60">(optional)</span></span>
                <textarea
                  className="textarea textarea-bordered min-h-24 w-full"
                  id="passenger-issue-note"
                  value={quickNote}
                  onChange={(event) => {
                    setQuickNote(event.target.value);
                    setEmergencyIssueDescription(selectedCategory
                      ? `${selectedCategory}${event.target.value.trim() ? `: ${event.target.value.trim()}` : ""}`
                      : "");
                  }}
                  maxLength={400}
                  rows={3}
                  disabled={blocked}
                  aria-describedby="passenger-issue-help"
                />
              </label>
              <div className="issue-form-footer">
                <p className="panel-helper" id="passenger-issue-help">Choose a category; add a note if useful.</p>
                <span className="issue-character-count tabular-nums">{quickNote.length}/400</span>
              </div>

              <button className="btn btn-error min-h-12 w-full" type="submit" disabled={blocked || !selectedCategory}>
                Review issue report
              </button>
              {!isOnline && <p className="panel-helper" role="status">Reconnect to send an issue report.</p>}
              {emergencyIssueUnavailable && <p className="panel-helper" role="status">Another alert already exists for this journey, so a separate issue report can’t be sent.</p>}
            </form>
          )}

          {emergencyIssueState === "confirming" && (
            <div className="issue-confirmation">
              <div className="issue-confirmation-copy">
                <span className="issue-confirmation-icon"><ShieldAlert size={20} aria-hidden="true" /></span>
                <div>
                  <h3>Send this issue to the conductor?</h3>
                  <p>{emergencyIssueDescription}</p>
                </div>
              </div>
              <p className="issue-confirmation-hint">This will alert the conductor for your current journey.</p>
              <div className="issue-confirmation-actions">
                <button className="btn btn-outline min-h-12" type="button" onClick={onCancelEmergencyConfirmation} disabled={emergencyIssueSubmitting}>
                  Edit report
                </button>
                <button
                  className="btn btn-error min-h-12"
                  type="button"
                  onClick={() => { void onSubmitEmergencyIssue(emergencyIssueDescription); }}
                  disabled={blocked || !emergencyIssueDescription.trim()}
                >
                  {emergencyIssueSubmitting ? "Sending alert…" : "Confirm and send"}
                </button>
              </div>
              {!isOnline && <p className="panel-helper" role="status">Your report is saved here. Reconnect before sending it.</p>}
            </div>
          )}
        </>
      )}

      {journeyContext && ["sent", "acknowledged"].includes(emergencyIssueState) && (
        <>
          <div className="issue-sent-heading" role="status">
            <span className="issue-sent-icon"><Check size={19} aria-hidden="true" /></span>
            <div>
              <h3>{emergencyIssueState === "acknowledged" ? "The conductor has seen your alert" : "Your alert was sent"}</h3>
              <p>{emergencyIssueState === "acknowledged" ? "Acknowledged by the conductor." : "Waiting for the conductor to acknowledge it."}</p>
            </div>
          </div>
          <IssueTracker
            acknowledged={emergencyIssueState === "acknowledged"}
            createdAt={journeyStatus?.emergency_alert?.created_at}
            acknowledgedAt={journeyStatus?.emergency_alert?.acknowledged_at}
          />
        </>
      )}
    </div>
  );
}
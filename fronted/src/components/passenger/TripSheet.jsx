import { useEffect, useRef, useState } from "react";
import { MapPin, ShieldAlert, X } from "lucide-react";
import DestinationChangePanel from "./DestinationChangePanel";
import PassengerBottomNav from "./PassengerBottomNav";
import PassengerIssuePanel from "./PassengerIssuePanel";

export default function TripSheet(props) {
  const [activeView, setActiveView] = useState("map");
  const dialogRef = useRef(null);
  const isOpen = activeView !== "map";

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (isOpen && !dialog.open) dialog.showModal();
    else if (!isOpen && dialog.open) dialog.close();
  }, [isOpen]);

  const closeSheet = () => setActiveView("map");
  const handleRegister = async (event) => {
    const registered = await props.onRegister(event);
    if (registered) closeSheet();
  };

  return (
    <>
      <PassengerBottomNav
        activeView={activeView}
        onViewChange={setActiveView}
        emergencyIssueState={props.emergencyIssueState}
      />
      <dialog
        aria-labelledby="passenger-action-title"
        className={`passenger-action-dialog ${activeView === "issue" ? "passenger-action-dialog-issue" : ""}`}
        ref={dialogRef}
        onCancel={(event) => {
          event.preventDefault();
          closeSheet();
        }}
        onClose={closeSheet}
        onClick={(event) => {
          if (event.target === event.currentTarget) closeSheet();
        }}
      >
        <div className="sheet-handle" aria-hidden="true" />
        <header className="passenger-sheet-header">
          <span className={`sheet-heading-icon ${activeView === "issue" ? "sheet-heading-icon-issue" : ""}`} aria-hidden="true">
            {activeView === "issue" ? <ShieldAlert size={20} /> : <MapPin size={20} />}
          </span>
          <div className="min-w-0">
            <h2 id="passenger-action-title">
              {activeView === "issue" ? "Report an issue" : "Your destination"}
            </h2>
            <p>{props.trip.route || "Live passenger journey"}</p>
          </div>
          <button className="btn btn-ghost btn-square sheet-close-button" type="button" onClick={closeSheet} aria-label="Close panel">
            <X size={20} aria-hidden="true" />
          </button>
        </header>

        <div className="passenger-sheet-scroll">
          {activeView === "destination" ? (
            <DestinationChangePanel {...props} onRegister={handleRegister} />
          ) : activeView === "issue" ? (
            <PassengerIssuePanel
              {...props}
              onBeginEmergencyConfirmation={props.onBeginEmergencyConfirmation}
              onGoToDestination={() => setActiveView("destination")}
            />
          ) : null}
        </div>
      </dialog>
    </>
  );
}

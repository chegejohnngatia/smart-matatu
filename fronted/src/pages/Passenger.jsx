import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { BusFront, Moon, QrCode, Sun, X } from "lucide-react";
import { Html5Qrcode } from "html5-qrcode";
import { api, ApiError } from "../api/client";
import PassengerMap from "../components/passenger/PassengerMap";
import PassengerSummary from "../components/passenger/PassengerSummary";
import TripSheet from "../components/passenger/TripSheet";
import "../components/passenger/passenger.css";

const initialTrip = { plate: "", route: "", code: "", stages: [] };
const PASSENGER_JOURNEY_STORAGE_KEY = "passenger-active-journey";

function restoreJourneyContext(matatuId) {
  try {
    const saved = JSON.parse(
      sessionStorage.getItem(PASSENGER_JOURNEY_STORAGE_KEY) || "null"
    );
    if (
      saved?.matatuId === String(matatuId)
      && saved.journeyId
      && saved.accessToken
    ) {
      return saved;
    }
  } catch {
    return null;
  }
  return null;
}

function directionBetween(previous, next) {
  const toRadians = (degrees) => (degrees * Math.PI) / 180;
  const lat1 = toRadians(Number(previous.latitude));
  const lat2 = toRadians(Number(next.latitude));
  const deltaLon = toRadians(Number(next.longitude) - Number(previous.longitude));
  const y = Math.sin(deltaLon) * Math.cos(lat2);
  const x =
    Math.cos(lat1) * Math.sin(lat2) -
    Math.sin(lat1) * Math.cos(lat2) * Math.cos(deltaLon);
  const degrees = ((Math.atan2(y, x) * 180) / Math.PI + 360) % 360;
  return `${(Math.round(degrees / 45) * 45) % 360}°`;
}

function updatedAgo(location, now) {
  if (!location?.last_updated_at) return "Waiting for update";
  const timestamp = Date.parse(location.last_updated_at);
  if (!Number.isFinite(timestamp)) return "Waiting for update";
  const seconds = Math.max(0, Math.floor((now - timestamp) / 1000));
  if (seconds < 60) return `Updated ${seconds}s ago`;
  if (seconds < 3600) return `Updated ${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `Updated ${Math.floor(seconds / 3600)}h ago`;
  return `Updated ${Math.floor(seconds / 86400)}d ago`;
}

function PassengerDashboard({ matatuId }) {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [trip, setTrip] = useState(initialTrip);
  const [history, setHistory] = useState([]);
  const [matatus, setMatatus] = useState([]);
  const [loading, setLoading] = useState(true);
  const [connected, setConnected] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [location, setLocation] = useState(null);
  const [locationStatus, setLocationStatus] = useState("reconnecting");
  const [locationError, setLocationError] = useState("");
  const [statusResponse, setStatusResponse] = useState(null);
  const [now, setNow] = useState(() => Date.now());
  const [heading, setHeading] = useState(null);
  const [destination, setDestination] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [scanOpen, setScanOpen] = useState(
    () => !matatuId && searchParams.get("scan") === "1"
  );
  const [scanError, setScanError] = useState("");
  const [journeyContext, setJourneyContext] = useState(
    () => restoreJourneyContext(matatuId)
  );
  const [journeyStatus, setJourneyStatus] = useState(null);
  const [journeyStatusError, setJourneyStatusError] = useState("");
  const [journeyStatusLoaded, setJourneyStatusLoaded] = useState(false);
  const [journeyStatusAttempted, setJourneyStatusAttempted] = useState(false);
  const [journeyStatusFetching, setJourneyStatusFetching] = useState(false);
  const [journeyAccessState, setJourneyAccessState] = useState("ready");
  const [journeyRetryDelay, setJourneyRetryDelay] = useState(5000);
  const [destinationChangeState, setDestinationChangeState] = useState("idle");
  const [requestedDestinationName, setRequestedDestinationName] = useState("");
  const [destinationChangeError, setDestinationChangeError] = useState("");
  const [emergencyIssueState, setEmergencyIssueState] = useState("idle");
  const [emergencyIssueDescription, setEmergencyIssueDescription] = useState("");
  const [emergencyIssueError, setEmergencyIssueError] = useState("");
  const [emergencyIssueSubmitting, setEmergencyIssueSubmitting] = useState(false);
  const [emergencyIssueUnavailable, setEmergencyIssueUnavailable] = useState(false);
  const [theme, setTheme] = useState(() => {
    try {
      return (
        localStorage.getItem("passenger-theme") ||
        (window.matchMedia("(prefers-color-scheme: dark)").matches
          ? "passenger-dark"
          : "passenger-light")
      );
    } catch {
      return "passenger-light";
    }
  });
  const locationRef = useRef(null);
  const journeyStatusInFlight = useRef(false);
  const journeyStatusRefreshQueued = useRef(false);
  const journeyStatusRefreshCallback = useRef(null);
  const [isOnline, setIsOnline] = useState(() => navigator.onLine);

  // Load matatus list for vehicle switching and selection
  useEffect(() => {
    let active = true;
    api.listMatatus().then((data) => {
      if (active) setMatatus(data || []);
    }).catch(() => {});
    return () => { active = false; };
  }, []);

  // Load trip info and history for current matatu
  useEffect(() => {
    if (!matatuId) {
      setLoading(false);
      return;
    }

    let active = true;
    setLoading(true);
    setLoadError("");

    Promise.all([
      api.getPassengerTrip(matatuId),
      api.getPassengerHistory(matatuId),
    ])
      .then(([tripData, historyData]) => {
        if (!active) return;
        setTrip(tripData);
        setHistory(historyData || []);
        setConnected(true);
        if (tripData.location) {
          setLocation(tripData.location);
          locationRef.current = tripData.location;
          setLocationStatus("live");
        }
      })
      .catch((error) => {
        if (active) setLoadError(error.message || "Could not connect to vehicle trip data.");
      })
      .finally(() => {
        if (active) setLoading(false);
      });

    return () => {
      active = false;
    };
  }, [matatuId]);

  // QR Scanner for vehicle selection
  useEffect(() => {
    if (matatuId || !scanOpen) return undefined;
    const scanner = new Html5Qrcode("passenger-qr-reader");
    let disposed = false;
    let scanHandled = false;
    let cleanupPromise;
    let startPromise;
    let permissionStream;

    const stopPermissionStream = () => {
      permissionStream?.getTracks().forEach((track) => track.stop());
      permissionStream = null;
    };

    const stopAndClear = () => {
      cleanupPromise ||= (async () => {
        try {
          await startPromise;
        } catch {
          /* Startup can fail before the camera opens. */
        }
        stopPermissionStream();
        try {
          if (scanner.isScanning) await scanner.stop();
        } catch {
          /* Continue cleanup if browser stopped camera. */
        }
        try {
          await scanner.clear();
        } catch {
          /* Already cleared. */
        }
      })();
      return cleanupPromise;
    };

    const handleScan = async (value) => {
      if (disposed || scanHandled) return;
      const match = value.match(/\/passenger\/(\d+)(?:[/?#]|$)/);
      const scannedId = match?.[1] || value.trim().match(/^\d+$/)?.[0];
      if (!scannedId) {
        setScanError("This QR code is not a Smart Matatu vehicle code.");
        return;
      }
      scanHandled = true;
      await stopAndClear();
      if (disposed) return;
      setScanError("");
      setScanOpen(false);
      navigate(`/passenger/${scannedId}`, { replace: true });
    };

    startPromise = (async () => {
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error("Camera access requires HTTPS or localhost.");
      }

      permissionStream = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { facingMode: { ideal: "environment" } },
      });
      if (disposed) {
        stopPermissionStream();
        return;
      }

      // The QR reader opens the camera itself after permission is granted.
      stopPermissionStream();
      await scanner.start(
        { facingMode: "environment" },
        { fps: 10, qrbox: { width: 240, height: 240 } },
        (value) => {
          void handleScan(value);
        },
        () => {}
      );
    })();
    startPromise.catch((error) => {
      if (disposed) return;
      if (!navigator.mediaDevices?.getUserMedia || !window.isSecureContext) {
        setScanError("Camera access requires a secure connection (HTTPS or localhost).");
      } else if (error?.name === "NotFoundError") {
        setScanError("No camera was found. Choose your vehicle from the list below.");
      } else if (["NotAllowedError", "PermissionDeniedError"].includes(error?.name)) {
        setScanError("Allow camera access in your browser settings, then try scanning again.");
      } else {
        setScanError("Camera access is unavailable. Check your browser permissions and try again.");
      }
    });

    return () => {
      disposed = true;
      void stopAndClear();
    };
  }, [matatuId, navigate, scanOpen]);

  // Update vehicle location and passenger statuses
  const updateLocation = useCallback(async () => {
    if (!matatuId) return;
    try {
      const data = await api.getVehicleStatus(matatuId);
      const next = data.location || null;
      if (!next) {
        setStatusResponse(data);
        setLocationStatus("offline");
        setLocationError("No vehicle location has been reported yet.");
        return;
      }
      const previous = locationRef.current;
      if (
        previous &&
        (previous.latitude !== next.latitude ||
          previous.longitude !== next.longitude)
      ) {
        setHeading(directionBetween(previous, next));
      }
      locationRef.current = next;
      setLocation(next);
      setLocationError("");
      const age = Date.now() - Date.parse(next.last_updated_at || 0);
      setLocationStatus(next.stale || age > 60_000 ? "offline" : "live");
      setTrip((current) => ({
        ...current,
        plate: data.matatu || current.plate,
        route: data.route || current.route,
      }));
      setStatusResponse(data);
    } catch (error) {
      setLocationStatus(navigator.onLine ? "reconnecting" : "offline");
      setLocationError(
        error instanceof ApiError && error.status === 404
          ? "Vehicle location pending initialization."
          : "Could not refresh vehicle location."
      );
    }
  }, [matatuId]);

  const refreshJourneyStatus = useCallback(async () => {
    if (
      !journeyContext?.journeyId
      || !journeyContext?.accessToken
      || journeyAccessState === "invalid"
      || journeyAccessState === "inactive"
      || !navigator.onLine
      || document.visibilityState !== "visible"
    ) {
      return null;
    }
    if (journeyStatusInFlight.current) {
      journeyStatusRefreshQueued.current = true;
      return null;
    }

    journeyStatusInFlight.current = true;
    setJourneyStatusFetching(true);
    try {
      const data = await api.getPassengerJourneyStatus(
        journeyContext.journeyId,
        journeyContext.accessToken
      );
      setJourneyStatus(data);
      setDestinationChangeState(
        data.destination_change_request?.status || "idle"
      );
      setRequestedDestinationName(
        data.destination_change_request?.requested_destination || ""
      );
      if (data.destination_change_request?.status === "pending") {
        setDestinationChangeError("");
      }
      if (data.emergency_alert) {
        setEmergencyIssueState(
          data.emergency_alert.status === "acknowledged"
            ? "acknowledged"
            : "sent"
        );
        setEmergencyIssueDescription(data.emergency_alert.message || "");
        setEmergencyIssueError("");
        setEmergencyIssueUnavailable(false);
      } else {
        setEmergencyIssueState((state) => (
          state === "confirming" ? "confirming" : "idle"
        ));
      }
      setJourneyStatusLoaded(true);
      setJourneyStatusAttempted(true);
      setJourneyStatusError("");
      setJourneyAccessState("active");
      setJourneyRetryDelay(5000);
      return data;
    } catch (error) {
      setJourneyStatusAttempted(true);
      if (error instanceof ApiError && error.status === 401) {
        journeyStatusRefreshQueued.current = false;
        try {
          sessionStorage.removeItem(PASSENGER_JOURNEY_STORAGE_KEY);
        } catch { /* Storage can be disabled by the browser. */ }
        setJourneyContext(null);
        setJourneyAccessState("invalid");
        setJourneyStatusError(
          "Journey access expired. Register again to continue."
        );
      } else if (error instanceof ApiError && error.status === 403) {
        journeyStatusRefreshQueued.current = false;
        try {
          sessionStorage.removeItem(PASSENGER_JOURNEY_STORAGE_KEY);
        } catch { /* Storage can be disabled by the browser. */ }
        setJourneyContext(null);
        setJourneyAccessState("inactive");
        setJourneyStatusError("This journey is no longer active.");
      } else {
        setJourneyStatusError(
          "Journey updates could not be refreshed. Showing the last known status."
        );
        setJourneyRetryDelay((delay) => Math.min(delay * 2, 60_000));
      }
      return null;
    } finally {
      const refreshQueued = journeyStatusRefreshQueued.current;
      journeyStatusRefreshQueued.current = false;
      journeyStatusInFlight.current = false;
      setJourneyStatusFetching(false);
      if (refreshQueued) {
        window.setTimeout(() => {
          void journeyStatusRefreshCallback.current?.();
        }, 0);
      }
    }
  }, [journeyAccessState, journeyContext]);

  useEffect(() => {
    journeyStatusRefreshCallback.current = refreshJourneyStatus;
  }, [refreshJourneyStatus]);

  // Polling loop
  useEffect(() => {
    if (!matatuId) return undefined;
    let active = true;
    let timeout;

    const poll = async () => {
      if (!active) return;
      if (navigator.onLine && document.visibilityState === "visible") {
        await updateLocation();
      } else {
        setLocationStatus("offline");
      }
      if (active) timeout = window.setTimeout(poll, 2500);
    };

    poll();
    return () => {
      active = false;
      window.clearTimeout(timeout);
    };
  }, [matatuId, updateLocation]);

  useEffect(() => {
    if (!journeyContext) return undefined;
    if (journeyAccessState === "invalid" || journeyAccessState === "inactive") {
      return undefined;
    }
    if (!navigator.onLine || document.visibilityState !== "visible") {
      return undefined;
    }

    const unresolvedRequest = (
      journeyStatus?.destination_change_request?.status === "pending"
    );
    const unresolvedAlert = journeyStatus?.emergency_alert?.status === "active";
    const shouldRefresh = (
      !journeyStatusLoaded
      || unresolvedRequest
      || unresolvedAlert
      || Boolean(journeyStatusError)
    );

    if (!journeyStatusAttempted) {
      const initialRefresh = window.setTimeout(
        () => { void refreshJourneyStatus(); },
        0
      );
      return () => window.clearTimeout(initialRefresh);
    }
    if (!shouldRefresh) return undefined;

    const timeout = window.setTimeout(
      () => { void refreshJourneyStatus(); },
      journeyStatusError ? journeyRetryDelay : 5000
    );
    return () => window.clearTimeout(timeout);
  }, [
    journeyAccessState,
    journeyContext,
    journeyRetryDelay,
    journeyStatus,
    journeyStatusAttempted,
    journeyStatusError,
    journeyStatusLoaded,
    refreshJourneyStatus,
  ]);

  useEffect(() => {
    const refreshWhenAvailable = () => {
      if (navigator.onLine && document.visibilityState === "visible") {
        void refreshJourneyStatus();
      }
    };
    window.addEventListener("online", refreshWhenAvailable);
    document.addEventListener("visibilitychange", refreshWhenAvailable);
    return () => {
      window.removeEventListener("online", refreshWhenAvailable);
      document.removeEventListener("visibilitychange", refreshWhenAvailable);
    };
  }, [refreshJourneyStatus]);

  useEffect(() => {
    if (!journeyContext) return;
    try {
      sessionStorage.setItem(
        PASSENGER_JOURNEY_STORAGE_KEY,
        JSON.stringify(journeyContext)
      );
    } catch { /* Storage can be disabled by the browser. */ }
  }, [journeyContext]);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    const online = () => setIsOnline(true);
    const offline = () => setIsOnline(false);
    window.addEventListener("online", online);
    window.addEventListener("offline", offline);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("online", online);
      window.removeEventListener("offline", offline);
    };
  }, []);

  useEffect(() => {
    try {
      localStorage.setItem("passenger-theme", theme);
    } catch {
      /* Storage can be disabled by browser. */
    }
  }, [theme]);

  // Compute active journey
  const activeJourney = useMemo(() => {
    const journey = journeyStatus?.journey;
    if (!journeyContext || !journey) return null;
    const publicProgress = statusResponse?.passengers?.find(
      (passenger) => String(passenger.id) === String(journey.id)
    );
    return {
      ...publicProgress,
      id: journey.id,
      status: journey.status,
      destination: journey.destination,
      destination_stage_id: journey.destination_stage_id,
    };
  }, [journeyContext, journeyStatus, statusResponse]);

  const visibleLocationStatus =
    !isOnline ||
    (location &&
      (location.stale || now - Date.parse(location.last_updated_at || 0) > 60_000))
      ? "offline"
      : locationStatus;

  // Register destination and start journey
  const register = async (event) => {
    event.preventDefault();
    if (!destination || !matatuId || submitting) return;
    setSubmitting(true);
    setLoadError("");
    try {
      const item = await api.registerPassenger(matatuId, destination);
      if (!item.access_token || !(item.journey_id || item.id)) {
        throw new Error("Registration did not return secure journey access.");
      }
      setJourneyStatus(null);
      setJourneyStatusError("");
      setJourneyStatusLoaded(false);
      setJourneyStatusAttempted(false);
      setJourneyRetryDelay(5000);
      setJourneyAccessState("ready");
      setDestinationChangeState("idle");
      setRequestedDestinationName("");
      setDestinationChangeError("");
      setEmergencyIssueState("idle");
      setEmergencyIssueDescription("");
      setEmergencyIssueError("");
      setEmergencyIssueUnavailable(false);
      setJourneyContext({
        matatuId: String(matatuId),
        journeyId: item.journey_id || item.id,
        accessToken: item.access_token,
      });
      setHistory((items) => [item, ...items]);
      setDestination("");
      return true;
    } catch (error) {
      setLoadError(error instanceof ApiError ? error.message : "Could not register this journey.");
      return false;
    } finally {
      setSubmitting(false);
    }
  };

  const requestDestinationChange = async (stageId) => {
    if (
      !journeyContext
      || journeyAccessState === "invalid"
      || journeyAccessState === "inactive"
      || destinationChangeState === "pending"
      || destinationChangeState === "submitting"
      || journeyStatus?.journey?.status !== "waiting"
    ) {
      return false;
    }

    const selectedStage = trip.stages.find(
      (stage) => String(stage.id) === String(stageId)
    );
    if (!selectedStage) return false;

    const previousState = destinationChangeState;
    setDestinationChangeState("submitting");
    setDestinationChangeError("");
    try {
      await api.requestPassengerDestinationChange(
        journeyContext.journeyId,
        journeyContext.accessToken,
        stageId
      );
      setRequestedDestinationName(selectedStage.name);
      setDestinationChangeState("pending");
      await refreshJourneyStatus();
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        setDestinationChangeState("pending");
        setRequestedDestinationName("");
        const status = await refreshJourneyStatus();
        if (!status) {
          setDestinationChangeError(
            "A destination request is already pending. Refresh status to see its details."
          );
        }
        return true;
      }

      if (error instanceof ApiError && error.status === 401) {
        try {
          sessionStorage.removeItem(PASSENGER_JOURNEY_STORAGE_KEY);
        } catch { /* Storage can be disabled by the browser. */ }
        setJourneyContext(null);
        setJourneyAccessState("invalid");
        setJourneyStatusError(
          "Journey access expired. Register again to continue."
        );
      } else if (error instanceof ApiError && error.status === 403) {
        try {
          sessionStorage.removeItem(PASSENGER_JOURNEY_STORAGE_KEY);
        } catch { /* Storage can be disabled by the browser. */ }
        setJourneyContext(null);
        setJourneyAccessState("inactive");
        setJourneyStatusError("This journey is no longer active.");
      }

      setDestinationChangeState(previousState);
      setDestinationChangeError(
        error.message || "Could not submit the destination request."
      );
      return false;
    }
  };

  const reportEmergencyIssue = async (issueDescription = emergencyIssueDescription) => {
    const description = String(issueDescription || "").trim();
    if (
      !journeyContext
      || journeyAccessState === "invalid"
      || journeyAccessState === "inactive"
      || journeyStatus?.journey?.status !== "waiting"
      || emergencyIssueState !== "confirming"
      || emergencyIssueSubmitting
      || emergencyIssueUnavailable
      || !description
    ) {
      return false;
    }

    setEmergencyIssueSubmitting(true);
    setEmergencyIssueError("");
    try {
      await api.createPassengerEmergencyIssue(
        journeyContext.journeyId,
        journeyContext.accessToken,
        description
      );
      setEmergencyIssueDescription(description);
      setEmergencyIssueState("sent");
      await refreshJourneyStatus();
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        const isExistingIssue = Boolean(error.details?.status);
        const status = await refreshJourneyStatus();
        if (isExistingIssue) {
          setEmergencyIssueUnavailable(false);
          setEmergencyIssueState(
            error.details.status === "acknowledged" ? "acknowledged" : "sent"
          );
          if (!status?.emergency_alert) {
            setEmergencyIssueError(
              "An issue alert already exists for this journey. Its status could not be refreshed yet."
            );
          }
          return true;
        }

        setEmergencyIssueUnavailable(true);
        setEmergencyIssueState("idle");
        setEmergencyIssueError(error.message);
        return false;
      }

      if (error instanceof ApiError && error.status === 401) {
        try {
          sessionStorage.removeItem(PASSENGER_JOURNEY_STORAGE_KEY);
        } catch { /* Storage can be disabled by the browser. */ }
        setJourneyContext(null);
        setJourneyAccessState("invalid");
        setJourneyStatusError(
          "Journey access expired. Register again to continue."
        );
      } else if (error instanceof ApiError && error.status === 403) {
        try {
          sessionStorage.removeItem(PASSENGER_JOURNEY_STORAGE_KEY);
        } catch { /* Storage can be disabled by the browser. */ }
        setJourneyContext(null);
        setJourneyAccessState("inactive");
        setJourneyStatusError("This journey is no longer active.");
      }

      setEmergencyIssueState("confirming");
      setEmergencyIssueError(
        error.message || "Could not report this issue. Check your connection and retry."
      );
      return false;
    } finally {
      setEmergencyIssueSubmitting(false);
    }
  };

  if (!matatuId) {
    return (
      <main className="passenger-root selection-page" data-theme={theme}>
        <div className="selection-shell">
          <header className="selection-header">
            <span className="brand-mark">
              <BusFront size={20} />
            </span>
            <span className="font-bold text-lg">Matatu Smart</span>
          </header>
          <section className="selection-card">
            <p className="eyebrow">PASSENGER PORTAL</p>
            <h1 className="text-2xl font-black tracking-tight">Choose your matatu</h1>
            <p className="text-base-content/65 text-sm">
              Select your vehicle to view its assigned route, choose your destination stage, and track your journey live.
            </p>

            <button
              className="btn btn-primary w-full gap-2 font-bold shadow-md shadow-primary/20"
              type="button"
              onClick={() => {
                setScanError("");
                setScanOpen(true);
              }}
            >
              <QrCode size={18} />
              Scan vehicle QR code
            </button>

            {scanOpen && (
              <div className="scanner-panel">
                <div className="mb-2 flex items-center justify-between">
                  <h2 className="font-semibold text-sm">Scan Vehicle QR Code</h2>
                  <button
                    className="btn btn-ghost btn-circle btn-sm"
                    type="button"
                    onClick={() => setScanOpen(false)}
                    aria-label="Close QR scanner"
                  >
                    <X size={18} />
                  </button>
                </div>
                <div id="passenger-qr-reader" className="overflow-hidden rounded-md" />
                {scanError && (
                  <p className="mt-2 text-sm text-error" role="alert">
                    {scanError}
                  </p>
                )}
              </div>
            )}

            {loading && (
              <div className="space-y-3" aria-label="Loading vehicles">
                <div className="skeleton h-16 w-full" />
                <div className="skeleton h-16 w-full" />
              </div>
            )}

            {loadError && (
              <p className="alert alert-error text-sm" role="alert">
                {loadError}
              </p>
            )}

            {!loading && !loadError && !matatus.length && (
              <p className="py-4 text-sm text-base-content/60 text-center">
                No active vehicles registered in system.
              </p>
            )}

            <div className="space-y-2 pt-2">
              <div className="flex items-center justify-between">
                <h3 className="text-xs font-bold uppercase tracking-wider text-base-content/60">
                  Available Fleet & Routes
                </h3>
                <span className="badge badge-sm badge-ghost">{matatus.length} Vehicles</span>
              </div>
              {matatus.map((m) => (
                <button
                  className="vehicle-choice w-full flex items-center justify-between p-3.5 rounded-xl border border-base-300 bg-base-100 hover:bg-base-200 transition-all text-left"
                  key={m.id}
                  type="button"
                  onClick={() => navigate(`/passenger/${m.id}`)}
                >
                  <div className="flex items-center gap-3">
                    <span className="p-2 rounded-xl bg-primary/10 text-primary">
                      <BusFront size={20} />
                    </span>
                    <div>
                      <strong className="block text-base font-bold text-base-content">
                        {m.registration_number}
                      </strong>
                      <span className="block text-xs text-base-content/65 font-medium">
                        Route: {m.route_name}
                      </span>
                    </div>
                  </div>
                  <span className="text-base-content/40 font-bold text-lg">›</span>
                </button>
              ))}
            </div>
          </section>
        </div>
      </main>
    );
  }

  // Passenger Live Journey Dashboard
  return (
    <main className="passenger-root passenger-dashboard" data-theme={theme}>
      <header className="map-topbar">
        <button className="map-back" type="button" onClick={() => navigate("/passenger")} aria-label="Choose another vehicle">
          <span className="brand-mark"><BusFront size={18} aria-hidden="true" /></span>
          <span className="topbar-copy"><strong>Matatu Smart</strong><span>Passenger trip</span></span>
        </button>
        <div className="topbar-actions">
          <div className="topbar-vehicle"><span className="topbar-plate">{trip.plate || "Vehicle"}</span><span className="topbar-code">{trip.code || "Route"}</span></div>
          <button
            className="btn btn-ghost btn-square theme-toggle"
            type="button"
            onClick={() => setTheme(theme === "passenger-dark" ? "passenger-light" : "passenger-dark")}
            aria-label={`Switch to ${theme === "passenger-dark" ? "light" : "dark"} theme`}
          >
            {theme === "passenger-dark" ? <Sun size={19} aria-hidden="true" /> : <Moon size={19} aria-hidden="true" />}
          </button>
        </div>
      </header>

      <div className="passenger-content">
        {loading ? (
          <div className="dashboard-skeleton" aria-label="Loading live journey"><div className="skeleton map-skeleton" /></div>
        ) : (
          <>
            <PassengerMap
              stages={trip.stages}
              location={location}
              registration={trip.plate}
              status={visibleLocationStatus}
              destinationStageId={activeJourney?.destination_stage_id}
            />
            <PassengerSummary
              trip={trip}
              location={location}
              journeyContext={journeyContext}
              journeyProgress={activeJourney}
              locationStatus={visibleLocationStatus}
              updatedLabel={updatedAgo(location, now)}
              error={loadError || locationError}
            />
            <TripSheet
              trip={trip}
              history={history}
              location={location}
              journeyProgress={activeJourney}
              locationStatus={visibleLocationStatus}
              heading={heading}
              updatedLabel={updatedAgo(location, now)}
              error={loadError || locationError}
              destination={destination}
              setDestination={setDestination}
              onRegister={register}
              submitting={submitting}
              connected={connected}
              isOnline={isOnline}
              journeyContext={journeyContext}
              journeyStatus={journeyStatus}
              journeyAccessState={journeyAccessState}
              journeyStatusError={journeyStatusError}
              journeyStatusFetching={journeyStatusFetching}
              onRetryJourneyStatus={refreshJourneyStatus}
              destinationChangeState={destinationChangeState}
              requestedDestinationName={requestedDestinationName}
              destinationChangeError={destinationChangeError}
              onRequestDestinationChange={requestDestinationChange}
              emergencyIssueState={emergencyIssueState}
              emergencyIssueDescription={emergencyIssueDescription}
              setEmergencyIssueDescription={setEmergencyIssueDescription}
              emergencyIssueError={emergencyIssueError}
              emergencyIssueSubmitting={emergencyIssueSubmitting}
              emergencyIssueUnavailable={emergencyIssueUnavailable}
              onBeginEmergencyConfirmation={() => setEmergencyIssueState("confirming")}
              onCancelEmergencyConfirmation={() => setEmergencyIssueState("idle")}
              onSubmitEmergencyIssue={reportEmergencyIssue}
            />
          </>
        )}
      </div>
    </main>
  );
}

export default function Passenger() {
  const { matatuId } = useParams();
  return (
    <PassengerDashboard
      key={matatuId || "vehicle-selection"}
      matatuId={matatuId}
    />
  );
}

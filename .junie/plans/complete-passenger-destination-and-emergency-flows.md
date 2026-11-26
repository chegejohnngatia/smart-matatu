---
sessionId: session-261126-194011-1t6o
---

# Current State

### Destination changes today

1. `POST /api/passenger/register` in `app.py:500-549` accepts `{matatu_id, destination_stage_id}`, inserts a `passenger_destinations` row with `status='waiting'`, and returns `id`, a display `passenger_token` such as `P001`, destination, and status. It does not create an access token or set `access_token_hash`.
2. A destination request is created through `POST /api/passenger/journeys/:journeyId/destination-change-requests` with `{requested_destination_stage_id}` (`app.py:5888-5998`). It validates the route stage, rejects the current destination and an already-pending request, then inserts a `destination_change_requests` row in `pending` state. **This route currently does not authenticate the caller or verify the journey is active.**
3. `ConductorRequests.jsx:28-54` polls `GET /api/conductor/destination-change-requests/:matatuId` every second. The backend query in `app.py:6000-6065` returns only pending requests and includes request/journey IDs, passenger display ID, current/requested destination, status, and creation time. The UI displays those details and offers Approve/Reject (`ConductorRequests.jsx:174-245`); `conductorApi.js:22-65` sends `{action}` with the session CSRF token.
4. The decision route (`app.py:6067-6180`) checks the conductor's assigned matatu and that the request remains pending. Approval updates `passenger_destinations.destination_stage_id`; both outcomes set request status to `approved` or `rejected` and set `resolved_at` in the same transaction. Rejection leaves the active destination unchanged. No Passenger endpoint returns the decision; the existing history endpoint returns journey destination/status only (`app.py:481-498`).

### Emergency notifications today

1. The Passenger issue route is `POST /api/passenger/journeys/:journeyId/emergency-issues` (plural `emergency-issues`), with `{issue_description}` (`app.py:4891-5026`). It calls `get_authenticated_passenger` (`app.py:827-859`), which requires `Authorization: Bearer <token>`, hashes the raw token with SHA-256, and finds the matching `passenger_destinations.access_token_hash`. The authenticated journey must match the URL ID and have `status='waiting'`.
2. The endpoint prevents a passenger issue if one already exists for the journey (and also blocks an existing proximity alert), then creates an `emergency_alerts` row linked to both `journey[\"matatu_id\"]` and `passenger_destination_id`; it returns an active alert ID. Linking the issue to the vehicle is therefore server-derived from the authenticated journey, not a Passenger-supplied `matatuId`.
3. `GET /api/conductor/emergency-alerts/:matatuId` (`app.py:4733-4805`) is conductor-session protected and returns vehicle alerts joined to their journeys, split into active alerts and history. `ConductorEmergencyAlerts.jsx:101-134` polls each second; `conductorApi.js:68-83` performs the read. The Conductor acknowledges via `POST /api/conductor/emergency-alerts/:alertId/acknowledge`, using CSRF (`conductorApi.js:85-115`). The backend sets `status='acknowledged'`, `acknowledged_at`, and `acknowledged_by_conductor_id` (`app.py:4807-4889`). The UI explicitly explains that acknowledgement means seen, not resolved (`ConductorEmergencyAlerts.jsx:179-191`).

### Passenger-side gaps

- The Passenger React flow in `Passenger.jsx:31-82, 198-222` stores public vehicle history and location response state. It infers `activeJourney` by matching the latest public history row against `GET /api/vehicle-status/:id`; it does not hold a secure journey credential. `api/client.js:67-79` only exposes trip info, vehicle status, public history, and registration.
- The registration response's `passenger_token` is a public display identifier, not the bearer credential required by `get_authenticated_passenger`. The existing migration `migrate_passenger_access_tokens.py:15-45` adds the hashed-token column and unique index but does not issue tokens; `database.py:116-175` also needs to account for the field on fresh databases.
- `TripSheet.jsx:75-95` only supports journey registration and generic history; it has no destination-change request or emergency-issue controls. No Passenger code reads request decisions or alert acknowledgments. `PassengerMap.jsx` is for map/progress controls and should not become an alternative tracking implementation.
- Existing location refresh in `Passenger.jsx:135-179` polls every three seconds with online/visibility checks. Keep this live tracking behavior unchanged. The public vehicle status/history data is not a safe substitute for a bearer-authenticated read of the current Passenger's own workflow state.

# Technical Design

### Decision and contracts

Use one new journey-scoped read, `GET /api/passenger/journeys/:journeyId/status`, authenticated with the existing bearer-token mechanism. It must match the URL journey ID to the journey returned by `get_authenticated_passenger` and return only that Passenger's data. Reuse existing database state rather than adding notification tables or status fields:

- Journey status and active destination (`passenger_destinations` joined to `stages`).
- The latest destination-change request, including `request_id`, `status`, current/requested destination names, `created_at`, and `resolved_at`.
- The Passenger issue alert, if any, including `alert_id`, `status`, message, `created_at`, and `acknowledged_at`.

Registration should issue a cryptographically random, opaque bearer token, store only its SHA-256 hash in `passenger_destinations.access_token_hash`, and return the raw token once alongside the journey ID. Keep `passenger_token` only as the display identifier. Ensure `database.py` creates the hash column for fresh databases and retain/use the idempotent existing migration for deployed databases. Require the bearer token and matching active journey on destination-change creation, just as emergency reporting already does. Preserve existing duplicate-pending and duplicate-issue rules.

### Passenger state, storage, and polling

- `Passenger.jsx` owns the authenticated journey context, using the registration response's journey ID and token. Keep the token out of URLs; retain the journey ID/token pair in `sessionStorage` so a same-tab reload can restore the active journey without indefinite browser persistence. Continue to show public history separately from the securely selected journey.
- Extend `fronted/src/api/client.js` with token-bearing wrappers for destination-change submission, emergency issue submission, and the unified status read. Improve its error parsing for the existing mixed API envelopes (`error.message`, string `error`, or `message`).
- Fetch status once when restoring/registering an active journey. While a request is pending or an issue is active, poll this endpoint about every five seconds, only while online and visible, with an in-flight guard. Refresh immediately after submission, on tab visibility/online return, and stop frequent polling after decisions are final. On failures preserve the last known state, show a stale/retry message, and back off rather than modifying the existing three-second vehicle-location poll.
- A 401 invalid/missing credential disables protected actions and prompts re-registration; a 403 inactive/expired journey disables submissions and polling. A 409 duplicate response triggers a status refresh so an ambiguous retry recovers the existing request/alert instead of presenting it as a new one.

### UI flow and boundaries

- Add destination-change request controls to `TripSheet.jsx`, using route stages and excluding the currently active destination. States: `idle` (choose a new stop), `submitting` (disable repeat submission), `pending` (show requested stop and wait for status), then `approved` or `rejected`. On approval, take the destination from the authenticated status response and update the existing journey/progress display; on rejection retain the previous destination and permit another request. A pending request cannot be duplicated; network errors preserve input and offer retry.
- Add an emergency issue action to `TripSheet.jsx`, with a short description and explicit confirmation before sending. States: `idle`, `confirming`, `sent` after API acceptance, and `acknowledged` when the status read observes conductor acknowledgment. Prevent repeated submissions after an issue exists; treat duplicate `409` as a status reconciliation. Use copy that makes clear acknowledgment means the conductor saw the alert, not that the issue was resolved.
- Keep `PassengerMap.jsx` and its Leaflet/OpenStreetMap, location watcher, vehicle-status polling, and map controls unchanged. It may continue rendering route progress from the updated approved destination supplied by `Passenger.jsx`; workflow forms and state labels belong in the trip sheet.

### Architecture

```mermaid
graph LR
  T[TripSheet actions] --> P[Passenger page state]
  P -->|bearer token| A[Passenger API]
  A --> D[(Journey request and alert records)]
  D --> A
  A --> P
  P -->|approved destination| M[Existing Leaflet map and progress]
  C[Conductor request and alert pages] -->|session and CSRF| A
```

`C` represents the existing Conductor decision/acknowledgment APIs; the Passenger's new status read observes the stored outcomes. No WebSocket/SSE or map/location tracking redesign is proposed.

# Validation

### Backend and authorization scenarios

- Registration returns a journey ID and a one-time opaque token, persists only its hash, and leaves the public display identifier distinct; fresh-schema and existing-database migration paths both work.
- A missing, invalid, or mismatched bearer token cannot create a destination request, create an emergency issue, or read another journey's status. An inactive journey cannot submit either action.
- Destination request payload validation, same-destination rejection, route validation, one-pending-request conflict, and conductor approval/rejection remain correct. Approval changes the journey destination; rejection does not; the status endpoint reports both outcomes and resolution time.
- Emergency submission links the alert to the authenticated journey's matatu, duplicate reporting returns a conflict, and the unified read changes from active/sent to acknowledged with the stored timestamp after conductor acknowledgment.

### Passenger behavior and regression scenarios

- Restored journey credentials survive a same-tab reload; no credential is placed in the route URL. Expired/missing credentials and network failures produce recoverable, non-misleading states.
- Destination UI transitions through idle, submitting, pending, approved/rejected; pending duplicates are blocked, rejected requests can be retried, and the map/progress destination changes only after approval.
- Emergency UI transitions through idle, confirming, sent, acknowledged; duplicate/conflict responses reconcile with server state, and acknowledgment is not presented as issue resolution.
- Status polling is in-flight guarded and pauses while offline or hidden; existing `Passenger.jsx` vehicle-location polling and `PassengerMap.jsx` Leaflet behavior are unchanged.
- Extend the existing backend coverage in `tests/test_destination_change_security.py` and `tests/test_proximity_alerts.py`; add/update Passenger API or component tests using the frontend's existing test setup where available. Run relevant backend tests plus frontend lint/build when implementation is requested.

# Delivery Steps

### ✓ Step 1: Secure Passenger journey identity and status API
Passenger journeys receive a usable bearer credential, and one authenticated endpoint returns that journey’s workflow outcomes.
- Update `app.py` registration to generate an opaque access token, persist only its SHA-256 hash, and return the raw token once with the journey ID.
- Ensure `database.py` includes `access_token_hash` in fresh databases and use `migrate_passenger_access_tokens.py` for existing databases.
- Add bearer authentication and active-journey validation to destination-change submission; preserve existing request uniqueness and emergency duplicate constraints.
- Add `GET /api/passenger/journeys/:journeyId/status`, returning only the matching journey, latest destination request, and Passenger issue acknowledgment fields.
- Extend `tests/test_destination_change_security.py` and `tests/test_proximity_alerts.py` for token lifecycle, unauthorized access, duplicate requests, and decision/acknowledgment status.

### ✓ Step 2: Connect Passenger journey credentials and status polling
The Passenger page restores secure journey state and reads workflow status without altering live location tracking.
- Extend `fronted/src/api/client.js` with bearer-authenticated wrappers for destination requests, emergency issues, and unified status reads; correctly parse string and object error envelopes.
- Update `fronted/src/pages/Passenger.jsx` to store the active journey ID/token pair in `sessionStorage`, restore it on reload, and keep it distinct from public vehicle history.
- Add an online/visible, in-flight-guarded status poll at approximately five-second intervals only while a destination request or issue is unresolved; refresh after actions and when connectivity/visibility resumes.
- Preserve the existing three-second location poll and its behavior; add focused tests for token restoration, status transitions, and polling gates where the current frontend test setup supports them.

### ✓ Step 3: Add destination-change Passenger flow
Passengers can request a destination change and see the conductor’s decision in the trip sheet.
- Add the destination selector and `idle`, `submitting`, `pending`, `approved`, and `rejected` states to `fronted/src/components/passenger/TripSheet.jsx`.
- Disable the active stop and repeat submissions while pending; refresh status after submission and retain the prior destination on rejection.
- Feed the approved destination into existing journey/progress props in `Passenger.jsx`; do not add destination controls to the map.
- Cover route validation errors, duplicate conflicts, retry behavior, and approval/rejection rendering with available frontend tests.

### ✓ Step 4: Add emergency issue and acknowledgment flow
Passengers can report an issue and see when the conductor has acknowledged it.
- Add issue description and explicit confirmation UI to `TripSheet.jsx`, implementing `idle`, `confirming`, `sent`, and `acknowledged` states.
- Submit using the active journey bearer token, prevent duplicate reporting, and reconcile duplicate/conflict responses through the unified status read.
- Display the acknowledgment timestamp/status without claiming the issue has been resolved; leave conductor acknowledgment behavior unchanged.
- Cover successful submission, duplicate reports, expired journeys, network recovery, and acknowledged-state rendering with available frontend tests.

### ✓ Step 5: Redesign the Passenger mobile transit experience
Passengers can use the live map by default and reach journey actions through a tactile three-item bottom navigation.
- Keep `PassengerMap.jsx` and its tracking behavior unchanged; place a concise route, next-stage, and ETA summary over the full-bleed map.
- Replace the always-visible expandable trip sheet with a custom bottom dock and separate destination and issue sheets, retaining registration and recent history access.
- Keep destination request status and emergency issue confirmation/acknowledgment states connected to the existing authenticated flows.
- Preview destination ETA only when supported by current location and route data; do not invent fares because no fare data is supplied by the Passenger API.
- Verify mobile/desktop layout, focus and touch targets, theme behavior, reduced motion, lint, and build.
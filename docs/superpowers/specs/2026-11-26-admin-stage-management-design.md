# Admin route and stage management

## Intent

Make the current admin route workflow practical end to end: after creating a route, the admin can add its first stage immediately, and stage coordinates can be captured from the browser's current location while remaining editable manually.

## Goals

- Connect successful route creation to the new route's stage panel and open the add-stage form.
- Offer an accessible “Use current location” action that fills latitude and longitude, reports permission/availability errors, and preserves manual entry.
- Prevent the legacy `/add-stage` flow from creating stages without the route association required by the admin route manager.
- Add focused regression coverage for stage association and validate the frontend build/lint.

## Non-goals and constraints

- Do not add a map library or change passenger location tracking.
- Keep the existing route/stage API contracts, CSRF requirements, stage ordering, and archive behavior.
- Geolocation is optional and requires browser permission and a secure context; coordinate fields remain usable without it.

## Approaches considered

1. **UI-only:** Add the first-stage handoff and geolocation button. Smallest change, but legacy stage creation can still produce records the route manager cannot display.
2. **End-to-end (selected):** Add the UI improvements and route-aware handling for the legacy stage entry point, with tests. This closes the observed association gap without redesigning the route/stage model.
3. **Replace stage management with a map-based editor:** Adds dependencies and changes the operational workflow; unnecessary for the requested coordinate capture.

## Design

After the create-route API succeeds, retain its returned route ID, refresh the list, expand that route, and open its add-stage form. The coordinate inputs stay editable; a separate location button requests one high-accuracy browser position and fills both values. Loading state prevents duplicate requests, and browser-denied/unavailable/timeout cases show a concise inline message.

The legacy `/add-stage` entry point must resolve a submitted stage to an existing route and persist both `route_id` and the matching canonical `route_name`; reject unknown routes rather than silently creating unlinked stage rows. Keep this compatibility behavior narrowly scoped and preserve the existing admin API as the primary route-management flow.

## Validation

Run focused route/stage API tests, add a regression test for legacy route association, then run frontend lint and production build. Verify no unrelated working-tree changes are overwritten.

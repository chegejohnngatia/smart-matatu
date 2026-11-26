---
name: dashboard-gap-analysis
description: Analyze the Conductor and Passenger dashboards, map their shared workflows and event flows, and report missing features or asymmetric interactions without writing or modifying code.
---

# Conductor–Passenger Dashboard Gap Analysis

## Constraints
- **Read-only analysis:** Do NOT write, edit, or generate code files.
- **Evidence-based:** Cite exact file paths, route names, components, API endpoints, or state/event handlers for every claim.

## Step 1: Inventory Both Dashboards
1. Locate all routes, pages, components, state stores, and API/realtime handlers belonging to the **Conductor Dashboard**.
2. Locate all routes, pages, components, state stores, and API/realtime handlers belonging to the **Passenger Dashboard**.
3. List every user action, status display, and incoming/outgoing notification or event each dashboard currently supports.

## Step 2: Trace Cross-Dashboard Workflows
For each shared domain lifecycle (e.g., trip start/end, boarding, destination change, fare/payment updates, capacity/seat status, cancellations, alerts), trace the end-to-end flow:
- **Trigger:** Which dashboard initiates the action?
- **Transport/State:** How does the change propagate (API call, WebSocket/realtime event, database update, polling)?
- **Reaction:** How does the receiving dashboard surface or handle that change?

## Step 3: Identify Gaps & Asymmetries
Compare both sides against expected two-way interactions and flag:
1. **Orphaned Handlers:** One dashboard listens for or handles an event/state (e.g., Conductor handles destination-change alerts), while the other lacks the UI or trigger to initiate or view it.
2. **Silent State Changes:** One dashboard mutates shared state (e.g., Passenger updates drop-off point or Conductor marks a stop skipped), while the other lacks a notification, badge, or UI refresh.
3. **Missing Reciprocal Controls:** Actions available to one role that require a matching confirmation, override, or visibility state on the other role's screen.

## Step 4: Output Report Format
Present findings strictly in this structure:
1. **Capability Matrix:** Side-by-side table comparing Conductor vs. Passenger features across shared workflows.
2. **Broken or One-Sided Flows:** Bullet list of specific interactions where one side has logic/UI and the other is missing its counterpart (citing file paths).
3. **Prioritized Missing Features:** Actionable list of what needs to be added to the Conductor Dashboard and what needs to be added to the Passenger Dashboard, ranked by operational impact.
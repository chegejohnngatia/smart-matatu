
import os
import hashlib
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app as smart_matatu_app
import database
import migrate_passenger_access_tokens


class DestinationChangeSecurityTests(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(
            self.temp_dir.name,
            "test_destination_changes.db"
        )

        self.create_test_database()

        self.database_patch = patch.object(
            smart_matatu_app,
            "get_db_connection",
            self.get_test_connection
        )
        self.database_patch.start()
        self.addCleanup(self.database_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)

        self.client = smart_matatu_app.app.test_client()
        self.csrf_token = "test-conductor-csrf-token"
        self.passenger_access_token = "test-passenger-access-token"
        self.set_passenger_access_token(1, self.passenger_access_token)

        self.login_as_conductor()

    def get_test_connection(self):
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        return connection

    def create_test_database(self):
        connection = sqlite3.connect(self.db_path)

        connection.executescript("""
            CREATE TABLE matatus (
                id INTEGER PRIMARY KEY,
                registration_number TEXT,
                route_name TEXT
            );

            CREATE TABLE conductors (
                id INTEGER PRIMARY KEY,
                full_name TEXT,
                email TEXT,
                password_hash TEXT,
                is_active INTEGER DEFAULT 1
            );

            CREATE TABLE matatu_assignments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conductor_id INTEGER NOT NULL,
                matatu_id INTEGER NOT NULL,
                assigned_at TEXT DEFAULT CURRENT_TIMESTAMP,
                ended_at TEXT
            );

            CREATE TABLE passengers (
                id INTEGER PRIMARY KEY,
                passenger_code TEXT
            );

            CREATE TABLE stages (
                id INTEGER PRIMARY KEY,
                route_name TEXT,
                name TEXT,
                latitude REAL,
                longitude REAL,
                sequence_number INTEGER
            );

            CREATE TABLE passenger_destinations (
                id INTEGER PRIMARY KEY,
                matatu_id INTEGER,
                passenger_id INTEGER,
                passenger_token TEXT,
                access_token_hash TEXT,
                destination_stage_id INTEGER,
                status TEXT DEFAULT 'waiting'
            );

            CREATE TABLE destination_change_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                matatu_id INTEGER NOT NULL,
                passenger_destination_id INTEGER NOT NULL,
                current_destination_stage_id INTEGER NOT NULL,
                requested_destination_stage_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (
                        status IN ('pending', 'approved', 'rejected')
                    ),
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                resolved_at TEXT
            );

            CREATE TABLE emergency_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                matatu_id INTEGER NOT NULL,
                passenger_destination_id INTEGER NOT NULL,
                alert_type TEXT NOT NULL,
                message TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                acknowledged_at TEXT,
                acknowledged_by_conductor_id INTEGER
            );

            INSERT INTO matatus VALUES
                (1, 'KAA123A', 'Kisii-Nairobi'),
                (2, 'KBB456B', 'Kisii-Keroka');

            INSERT INTO conductors (
                id, full_name, email, password_hash, is_active
            )
            VALUES (
                1, 'Test Conductor', 'conductor@test.com',
                'test-password', 1
            );

            INSERT INTO matatu_assignments (
                conductor_id, matatu_id
            )
            VALUES (1, 1);

            INSERT INTO passengers VALUES (1, 'P001');

            INSERT INTO stages VALUES
                (1, 'Kisii-Nairobi', 'Stage One', NULL, NULL, 1),
                (2, 'Kisii-Nairobi', 'Stage Two', NULL, NULL, 2),
                (3, 'Kisii-Keroka', 'Stage Three', NULL, NULL, 1);

            INSERT INTO passenger_destinations (
                id, matatu_id, passenger_id,
                passenger_token, destination_stage_id, status
            )
            VALUES
                (1, 1, 1, 'P001', 1, 'waiting'),
                (2, 2, 1, 'P002', 3, 'waiting');
        """)

        connection.commit()
        connection.close()

    def set_passenger_access_token(self, journey_id, token):
        connection = self.get_test_connection()
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        connection.execute(
            "UPDATE passenger_destinations SET access_token_hash = ? WHERE id = ?",
            (token_hash, journey_id)
        )
        connection.commit()
        connection.close()

    def login_as_conductor(self):
        with self.client.session_transaction() as session:
            session["user_id"] = 1
            session["full_name"] = "Test Conductor"
            session["email"] = "conductor@test.com"
            session["role"] = "conductor"
            session["matatu_id"] = 1
            session["csrf_token"] = self.csrf_token

    def add_request(
        self,
        request_id=1,
        journey_id=1,
        matatu_id=1,
        current_stage=1,
        requested_stage=2
    ):
        connection = self.get_test_connection()

        connection.execute(
            """
            INSERT INTO destination_change_requests (
                id, matatu_id, passenger_destination_id,
                current_destination_stage_id,
                requested_destination_stage_id,
                status
            )
            VALUES (?, ?, ?, ?, ?, 'pending')
            """,
            (
                request_id,
                matatu_id,
                journey_id,
                current_stage,
                requested_stage
            )
        )

        connection.commit()
        connection.close()

    def get_request(self, request_id):
        connection = self.get_test_connection()

        row = connection.execute(
            """
            SELECT status
            FROM destination_change_requests
            WHERE id = ?
            """,
            (request_id,)
        ).fetchone()

        connection.close()
        return row["status"] if row else None

    def get_journey_destination(self, journey_id):
        connection = self.get_test_connection()

        row = connection.execute(
            """
            SELECT destination_stage_id
            FROM passenger_destinations
            WHERE id = ?
            """,
            (journey_id,)
        ).fetchone()

        connection.close()
        return row["destination_stage_id"]

    def get_journey_status(self, journey_id):
            connection = self.get_test_connection()

            row = connection.execute(
                """
                SELECT status
                FROM passenger_destinations
                WHERE id = ?
                """,
                (journey_id,)
            ).fetchone()

            connection.close()
            return row["status"] if row else None

    def passenger_headers(self, token=None):
        return {
            "Authorization": f"Bearer {token or self.passenger_access_token}"
        }

    def submit_destination_change(self, journey_id=1, stage_id=2, token=None):
        return self.client.post(
            f"/api/passenger/journeys/{journey_id}/destination-change-requests",
            json={"requested_destination_stage_id": stage_id},
            headers=self.passenger_headers(token)
        )

    def decision_headers(self):
        return {
            "X-CSRF-Token": self.csrf_token,
            "Content-Type": "application/json"
        }

    def test_registration_returns_one_time_access_token_stored_only_as_hash(self):
        response = self.client.post(
            "/api/passenger/register",
            json={"matatu_id": 1, "destination_stage_id": 2}
        )

        self.assertEqual(response.status_code, 201)
        data = response.get_json()
        self.assertEqual(data["journey_id"], data["id"])
        self.assertNotEqual(data["passenger_token"], data["access_token"])

        connection = self.get_test_connection()
        stored = connection.execute(
            "SELECT access_token_hash FROM passenger_destinations WHERE id = ?",
            (data["journey_id"],)
        ).fetchone()
        connection.close()

        self.assertEqual(
            stored["access_token_hash"],
            hashlib.sha256(data["access_token"].encode("utf-8")).hexdigest()
        )
        self.assertNotEqual(stored["access_token_hash"], data["access_token"])

    def test_fresh_database_schema_includes_passenger_access_token_hash(self):
        fresh_db_path = os.path.join(self.temp_dir.name, "fresh.db")

        with patch.object(database, "DATABASE", fresh_db_path):
            database.init_db()

        connection = sqlite3.connect(fresh_db_path)
        columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(passenger_destinations)"
            )
        }
        indexes = {
            row[1]
            for row in connection.execute(
                "PRAGMA index_list(passenger_destinations)"
            )
        }
        connection.close()

        self.assertIn("access_token_hash", columns)
        self.assertIn("one_unique_passenger_access_token", indexes)

    def test_existing_database_token_migration_is_idempotent(self):
        legacy_db_path = os.path.join(self.temp_dir.name, "legacy.db")
        connection = sqlite3.connect(legacy_db_path)
        connection.execute(
            "CREATE TABLE passenger_destinations (id INTEGER PRIMARY KEY)"
        )
        connection.commit()
        connection.close()

        with patch.object(migrate_passenger_access_tokens, "DATABASE", legacy_db_path):
            migrate_passenger_access_tokens.migrate()
            migrate_passenger_access_tokens.migrate()

        connection = sqlite3.connect(legacy_db_path)
        columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(passenger_destinations)"
            )
        }
        indexes = {
            row[1]
            for row in connection.execute(
                "PRAGMA index_list(passenger_destinations)"
            )
        }
        connection.close()

        self.assertIn("access_token_hash", columns)
        self.assertIn("one_unique_passenger_access_token", indexes)

    def test_destination_change_requires_a_matching_active_passenger(self):
        unauthenticated = self.client.post(
            "/api/passenger/journeys/1/destination-change-requests",
            json={"requested_destination_stage_id": 2}
        )
        invalid_token = self.submit_destination_change(token="not-a-valid-token")
        mismatched_journey = self.submit_destination_change(journey_id=2)

        self.assertEqual(unauthenticated.status_code, 401)
        self.assertEqual(invalid_token.status_code, 401)
        self.assertEqual(mismatched_journey.status_code, 401)

    def test_inactive_journey_cannot_request_destination_change(self):
        connection = self.get_test_connection()
        connection.execute(
            "UPDATE passenger_destinations SET status = 'notified' WHERE id = 1"
        )
        connection.commit()
        connection.close()

        response = self.submit_destination_change()

        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.get_request(1))

    def test_authenticated_destination_change_preserves_pending_uniqueness(self):
        first = self.submit_destination_change()
        second = self.submit_destination_change()

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)

    def test_status_endpoint_requires_the_matching_passenger_token(self):
        unauthenticated = self.client.get("/api/passenger/journeys/1/status")
        mismatched_journey = self.client.get(
            "/api/passenger/journeys/2/status",
            headers=self.passenger_headers()
        )

        self.assertEqual(unauthenticated.status_code, 401)
        self.assertEqual(mismatched_journey.status_code, 401)

    def test_passenger_bearer_header_is_allowed_by_api_cors(self):
        response = self.client.options(
            "/api/passenger/journeys/1/status",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Headers": "authorization",
            }
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["Access-Control-Allow-Origin"],
            "http://localhost:5173"
        )
        self.assertEqual(
            response.headers["Access-Control-Allow-Credentials"],
            "true"
        )
        self.assertIn(
            "Authorization",
            response.headers["Access-Control-Allow-Headers"]
        )

    def test_status_reports_destination_decision_and_current_destination(self):
        self.add_request()

        pending = self.client.get(
            "/api/passenger/journeys/1/status",
            headers=self.passenger_headers()
        )

        self.assertEqual(pending.status_code, 200)
        pending_data = pending.get_json()
        self.assertEqual(pending_data["journey"]["destination"], "Stage One")
        self.assertEqual(
            pending_data["destination_change_request"]["status"],
            "pending"
        )
        self.assertEqual(
            pending_data["destination_change_request"]["requested_destination"],
            "Stage Two"
        )

        decision = self.client.post(
            "/api/conductor/destination-change-requests/1/decision",
            json={"action": "approve"},
            headers=self.decision_headers()
        )
        resolved = self.client.get(
            "/api/passenger/journeys/1/status",
            headers=self.passenger_headers()
        )

        self.assertEqual(decision.status_code, 200)
        self.assertEqual(resolved.status_code, 200)
        resolved_data = resolved.get_json()
        self.assertEqual(resolved_data["journey"]["destination"], "Stage Two")
        self.assertEqual(
            resolved_data["destination_change_request"]["status"],
            "approved"
        )
        self.assertIsNotNone(
            resolved_data["destination_change_request"]["resolved_at"]
        )

    def test_inactive_journey_status_read_is_rejected(self):
        connection = self.get_test_connection()
        connection.execute(
            "UPDATE passenger_destinations SET status = 'notified' WHERE id = 1"
        )
        connection.commit()
        connection.close()

        response = self.client.get(
            "/api/passenger/journeys/1/status",
            headers=self.passenger_headers()
        )

        self.assertEqual(response.status_code, 403)

    def test_unauthenticated_listing_is_rejected(self):
        with self.client.session_transaction() as session:
            session.clear()

        response = self.client.get(
            "/api/conductor/destination-change-requests/1"
        )

        self.assertEqual(response.status_code, 401)

    def test_wrong_role_cannot_list_requests(self):
        with self.client.session_transaction() as session:
            session["role"] = "admin"

        response = self.client.get(
            "/api/conductor/destination-change-requests/1"
        )

        self.assertEqual(response.status_code, 403)

    def test_conductor_cannot_list_another_matatus_requests(self):
        response = self.client.get(
            "/api/conductor/destination-change-requests/2"
        )

        self.assertEqual(response.status_code, 403)

    def test_conductor_cannot_resolve_another_matatus_request(self):
        self.add_request(
            request_id=2,
            journey_id=2,
            matatu_id=2,
            current_stage=3,
            requested_stage=3
        )

        response = self.client.post(
            "/api/conductor/destination-change-requests/2/decision",
            json={"action": "approve"},
            headers=self.decision_headers()
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.get_request(2), "pending")

    def test_decision_without_csrf_token_is_rejected(self):
        self.add_request()

        response = self.client.post(
            "/api/conductor/destination-change-requests/1/decision",
            json={"action": "approve"}
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.get_request(1), "pending")

    def test_approval_updates_journey_and_request(self):
        self.add_request()

        response = self.client.post(
            "/api/conductor/destination-change-requests/1/decision",
            json={"action": "approve"},
            headers=self.decision_headers()
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.get_request(1), "approved")
        self.assertEqual(self.get_journey_destination(1), 2)

    def test_rejection_preserves_existing_destination(self):
        self.add_request()

        response = self.client.post(
            "/api/conductor/destination-change-requests/1/decision",
            json={"action": "reject"},
            headers=self.decision_headers()
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.get_request(1), "rejected")
        self.assertEqual(self.get_journey_destination(1), 1)



    def test_unauthenticated_user_cannot_access_conductor_page(self):
        with self.client.session_transaction() as session:
            session.clear()
        response = self.client.get("/conductor/1")
        self.assertEqual(response.status_code, 401)

    def test_admin_cannot_access_conductor_page(self):
        with self.client.session_transaction() as session:
            session["role"] = "admin"
        response = self.client.get("/conductor/1")
        self.assertEqual(response.status_code, 403)

    def test_conductor_cannot_access_unassigned_matatu_page(self):
        response = self.client.get("/conductor/2")
        self.assertEqual(response.status_code, 403)

    def test_conductor_can_access_assigned_matatu_page(self):
        response = self.client.get("/conductor/1")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"CONDUCTOR DASHBOARD", response.data)
        self.assertIn(b"KAA123A", response.data)
        self.assertIn(b"P001", response.data)

        def test_unauthenticated_user_cannot_notify_passenger(self):
            with self.client.session_transaction() as session:
                session.clear()

            response = self.client.post("/notify-passenger/1")

            self.assertEqual(response.status_code, 401)
            self.assertEqual(self.get_journey_status(1), "waiting")

    def test_admin_cannot_notify_passenger(self):
        with self.client.session_transaction() as session:
            session["role"] = "admin"

        response = self.client.post(
            "/notify-passenger/1",
            headers=self.decision_headers()
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.get_journey_status(1), "waiting")

    def test_notification_without_csrf_is_rejected(self):
        response = self.client.post("/notify-passenger/1")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.get_journey_status(1), "waiting")

    def test_conductor_cannot_notify_another_matatus_passenger(self):
        response = self.client.post(
            "/notify-passenger/2",
            headers=self.decision_headers()
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.get_journey_status(2), "waiting")

    def test_conductor_can_notify_own_passenger(self):
        response = self.client.post(
            "/notify-passenger/1",
            headers=self.decision_headers()
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.get_journey_status(1), "notified")

    def test_notification_rejects_nonexistent_journey(self):
        response = self.client.post(
            "/notify-passenger/999",
            headers=self.decision_headers()
        )

        self.assertEqual(response.status_code, 404)

if __name__ == "__main__":
    unittest.main()


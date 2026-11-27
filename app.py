from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    send_from_directory,
    jsonify,
    session
)

import secrets
import hashlib
import re
import sqlite3
import uuid
from PIL import Image, UnidentifiedImageError
import warnings
from functools import wraps
from werkzeug.security import (
    check_password_hash,
    generate_password_hash
)

from database import init_db, get_db_connection
from gps import calculate_distance
from location_service import LocationUpdateError, update_matatu_location
from datetime import datetime, timezone
import ipaddress
from urllib.parse import urlsplit, urlunsplit

import socket
import qrcode
import io
import base64
import os

from dotenv import load_dotenv

# Load environment variables from .env
load_dotenv()

FRONTEND_DIST = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "fronted",
    "dist"
)

app = Flask(
    __name__,
    static_folder=os.path.join(FRONTEND_DIST, "assets"),
    static_url_path="/assets"
)

# Conductor passport photo storage
CONDUCTOR_UPLOAD_FOLDER = os.path.join(
    app.instance_path,
    "conductor_uploads"
)

os.makedirs(CONDUCTOR_UPLOAD_FOLDER, exist_ok=True)

# Maximum upload size: 5 MB
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024

# Flask session security configuration
app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET_KEY")

if not app.config["SECRET_KEY"]:
    raise RuntimeError(
        "FLASK_SECRET_KEY is missing. Check your .env file."
    )

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = False  # Local development only


init_db()

FRONTEND_ORIGINS = {
    origin.strip()
    for origin in os.getenv(
        "FRONTEND_ORIGINS", "http://127.0.0.1:5173,http://localhost:5173"
    ).split(",")
    if origin.strip()
}

FRONTEND_URL = os.getenv("FRONTEND_URL", "").strip().rstrip("/")

LOCATION_SOURCE = os.getenv("LOCATION_SOURCE", "simulation").strip().lower()

CONDUCTOR_LOCATION_TOKEN = os.getenv("CONDUCTOR_LOCATION_TOKEN", "").strip()

@app.after_request
def add_api_cors_headers(response):
    origin = request.headers.get("Origin")
    if request.path.startswith("/api/") and is_allowed_frontend_origin(origin):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Headers"] = (
            "Content-Type, Authorization"
        )
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Vary"] = "Origin"
    return response

def is_loopback_host(host):
    if not host:
        return True
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False

def is_allowed_frontend_origin(origin):
    if not origin:
        return False
    if origin in FRONTEND_ORIGINS:
        return True
    origin_parts = urlsplit(origin)
    request_parts = urlsplit(f"//{request.host}")
    return (
        origin_parts.scheme == "http"
        and origin_parts.port == 5173
        and origin_parts.hostname
        and origin_parts.hostname == request_parts.hostname
    )

def passenger_frontend_url():
    configured_url = FRONTEND_URL
    if configured_url:
        configured_parts = urlsplit(configured_url)
        if not is_loopback_host(configured_parts.hostname):
            return configured_url

    origin = request.headers.get("Origin")
    if origin and is_allowed_frontend_origin(origin):
        origin_parts = urlsplit(origin)
        if not is_loopback_host(origin_parts.hostname):
            return origin.rstrip("/")
        if configured_url:
            configured_parts = urlsplit(configured_url)
            if configured_parts.port:
                netloc = f"{get_local_ip()}:{configured_parts.port}"
                return urlunsplit((configured_parts.scheme, netloc, "", "", ""))
        return f"{origin_parts.scheme}://{get_local_ip()}:{origin_parts.port or 5173}"

    if configured_url:
        configured_parts = urlsplit(configured_url)
        if configured_parts.port:
            netloc = f"{get_local_ip()}:{configured_parts.port}"
            return urlunsplit((configured_parts.scheme, netloc, "", "", ""))
    return f"http://{get_local_ip()}:5173"

@app.errorhandler(404)
def handle_not_found(error):
    if request.path.startswith("/api/"):
        return jsonify({"error": {"message": "Resource not found"}}), 404
    return error

def row_to_dict(row):
    return dict(row) if row else None

def location_age_seconds(last_updated_at):
    if not last_updated_at:
        return None
    updated_at = datetime.fromisoformat(last_updated_at.replace("Z", "+00:00"))
    return max(0, (datetime.now(timezone.utc) - updated_at).total_seconds())

def location_payload(location):
    age_seconds = location_age_seconds(location["last_updated_at"])
    return {
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "speed": location["speed"],
        "accuracy": location["accuracy"],
        "source": location["location_source"] or "simulation",
        "last_updated_at": location["last_updated_at"],
        "age_seconds": age_seconds,
        "stale": age_seconds is None or age_seconds > 60,
    }

def require_location_update_authorization(matatu_id):
    if not CONDUCTOR_LOCATION_TOKEN:
        return jsonify({"error": {"message": "Location update authorization is not configured"}}), 503
    if request.headers.get("X-Conductor-Token") != CONDUCTOR_LOCATION_TOKEN:
        return jsonify({"error": {"message": "Unauthorized location update"}}), 403
    assigned_matatu_header = request.headers.get("X-Conductor-Matatu-Id")
    try:
        assigned_matatu_id = int(assigned_matatu_header) if assigned_matatu_header else None
    except ValueError:
        return jsonify({"error": {"message": "Invalid assigned matatu"}}), 403
    if assigned_matatu_id is not None and assigned_matatu_id != matatu_id:
        return jsonify({"error": {"message": "Conductor is not assigned to this matatu"}}), 403
    return None

@app.route("/api/matatus", methods=["GET"])
def api_matatus():
    connection = get_db_connection()
    matatus = connection.execute(
        "SELECT id, registration_number, route_name FROM matatus ORDER BY id"
    ).fetchall()
    connection.close()
    return jsonify([row_to_dict(matatu) for matatu in matatus])

def admin_matatus_payload(connection):
    matatus = connection.execute(
        "SELECT id, registration_number, route_name FROM matatus ORDER BY id"
    ).fetchall()
    locations = {
        location["matatu_id"]: location
        for location in connection.execute("SELECT * FROM matatu_locations")
    }
    passenger_counts = {
        row["matatu_id"]: row["count"]
        for row in connection.execute(
            """
            SELECT matatu_id, COUNT(*) AS count
            FROM passenger_destinations
            GROUP BY matatu_id
            """
        )
    }
    return [
        {
            "id": matatu["id"],
            "registration": matatu["registration_number"],
            "route": matatu["route_name"],
            "passenger_count": passenger_counts.get(matatu["id"], 0),
            "status": (
                "On trip"
                if matatu["id"] in locations and locations[matatu["id"]]["speed"] > 0
                else "Stopped"
                if matatu["id"] in locations
                else "Not initialized"
            ),
            "location": location_payload(locations[matatu["id"]])
            if matatu["id"] in locations
            else None,
        }
        for matatu in matatus
    ]

def admin_routes_payload(connection):
    routes = connection.execute(
        """
        SELECT route_name, COUNT(*) AS stage_count
        FROM stages
        GROUP BY route_name
        ORDER BY route_name
        """
    ).fetchall()
    vehicle_counts = {
        row["route_name"]: row["count"]
        for row in connection.execute(
            """
            SELECT route_name, COUNT(*) AS count
            FROM matatus
            GROUP BY route_name
            """
        )
    }
    result = []
    for route in routes:
        stages = connection.execute(
            """
            SELECT id, name, latitude, longitude, sequence_number
            FROM stages
            WHERE route_name = ?
            ORDER BY sequence_number
            """,
            (route["route_name"],),
        ).fetchall()
        first_stage = stages[0] if stages else None
        last_stage = stages[-1] if stages else None
        distance_km = None
        if (
            first_stage
            and last_stage
            and first_stage["latitude"] is not None
            and first_stage["longitude"] is not None
            and last_stage["latitude"] is not None
            and last_stage["longitude"] is not None
        ):
            distance_km = round(
                calculate_distance(
                    first_stage["latitude"],
                    first_stage["longitude"],
                    last_stage["latitude"],
                    last_stage["longitude"],
                )
                / 1000,
                1,
            )
        result.append(
            {
                "name": route["route_name"],
                "origin": first_stage["name"] if first_stage else None,
                "destination": last_stage["name"] if last_stage else None,
                "distance_km": distance_km,
                "stage_count": route["stage_count"],
                "vehicle_count": vehicle_counts.get(route["route_name"], 0),
                "status": "Active",
                "stages": [row_to_dict(stage) for stage in stages],
            }
        )
    return result

def admin_trips_payload(connection):
    trips = []
    matatus = connection.execute(
        "SELECT id, registration_number, route_name FROM matatus ORDER BY id"
    ).fetchall()
    for matatu in matatus:
        location = connection.execute(
            "SELECT * FROM matatu_locations WHERE matatu_id = ?",
            (matatu["id"],),
        ).fetchone()
        passenger_count = connection.execute(
            "SELECT COUNT(*) AS count FROM passenger_destinations WHERE matatu_id = ?",
            (matatu["id"],),
        ).fetchone()["count"]
        status = "Scheduled"
        if location:
            status = "In progress" if location["speed"] > 0 else "Stopped"
        trips.append(
            {
                "id": f"MATATU-{matatu['id']:03d}",
                "matatu_id": matatu["id"],
                "registration": matatu["registration_number"],
                "route": matatu["route_name"],
                "passenger_count": passenger_count,
                "status": status,
                "location": location_payload(location) if location else None,
            }
        )
    return trips

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({
                "success": False,
                "message": "Authentication required."
            }), 401

        if session.get("role") != "admin":
            return jsonify({
                "success": False,
                "message": "Administrator access required."
            }), 403

        connection = None

        try:
            connection = get_db_connection()

            admin = connection.execute(
                """
                SELECT is_active
                FROM admins
                WHERE id = ?
                """
                , (session["user_id"],)
            ).fetchone()

            if admin is None or admin["is_active"] != 1:
                session.clear()

                return jsonify({
                    "success": False,
                    "message": "Your administrator account is inactive. Please log in again."
                }), 401

        except Exception:
            app.logger.exception("Failed to validate administrator session.")

            return jsonify({
                "success": False,
                "message": "Unable to verify administrator access."
            }), 500

        finally:
            if connection is not None:
                connection.close()

        return f(*args, **kwargs)

    return decorated_function


@app.route("/api/admin/trips", methods=["GET"])
@admin_required
def api_admin_trips():
    connection = get_db_connection()
    payload = admin_trips_payload(connection)
    connection.close()
    return jsonify(payload)

@app.route("/api/admin/dashboard", methods=["GET"])
@admin_required
def api_admin_dashboard():
    connection = get_db_connection()
    matatus = admin_matatus_payload(connection)
    routes = admin_routes_payload(connection)
    trips = admin_trips_payload(connection)
    connection.close()
    active_trips = sum(trip["status"] == "In progress" for trip in trips)
    return jsonify({
        "stats": {
            "matatus": len(matatus),
            "active_trips": active_trips,
            "available_vehicles": sum(item["status"] == "Not initialized" for item in matatus),
            "maintenance_vehicles": 0,
            "users": None,
        },
        "matatus": matatus,
        "routes": routes,
        "trips": trips,
        "alerts": [],
    })

@app.route("/api/admin/matatus/<int:matatu_id>/qr", methods=["GET"])
@admin_required
def api_admin_matatu_qr(matatu_id):
    connection = get_db_connection()
    matatu = connection.execute(
        "SELECT id, registration_number, route_name FROM matatus WHERE id = ?",
        (matatu_id,),
    ).fetchone()
    connection.close()
    if matatu is None:
        return jsonify({"error": {"message": "Matatu not found"}}), 404

    qr_url = f"{passenger_frontend_url()}/passenger/{matatu_id}"
    image_buffer = io.BytesIO()
    qrcode.make(qr_url).save(image_buffer, format="PNG")
    qr_data = base64.b64encode(image_buffer.getvalue()).decode("utf-8")
    return jsonify({
        "matatu_id": matatu_id,
        "registration": matatu["registration_number"],
        "route": matatu["route_name"],
        "qr_url": qr_url,
        "qr_data_url": f"data:image/png;base64,{qr_data}",
    })

@app.route("/api/passenger/trip-info", methods=["GET"])
def api_passenger_trip_info():
    matatu_id = request.args.get("matatu_id", type=int)
    if matatu_id is None:
        return jsonify({"error": {"message": "matatu_id is required"}}), 400

    connection = get_db_connection()
    matatu = connection.execute(
        "SELECT id, registration_number, route_name, route_id FROM matatus WHERE id = ?",
        (matatu_id,),
    ).fetchone()
    if matatu is None:
        connection.close()
        return jsonify({"error": {"message": "Matatu not found"}}), 404

    route = None
    if matatu["route_id"]:
        route = connection.execute(
            "SELECT id, name, description FROM routes WHERE id = ?",
            (matatu["route_id"],),
        ).fetchone()

    route_name = route["name"] if route else matatu["route_name"]

    stages = connection.execute(
        """
        SELECT id, name, latitude, longitude, sequence_number
        FROM stages
        WHERE (route_id = ? OR route_name = ? OR route_name = ?) AND is_archived = 0
        ORDER BY sequence_number
        """,
        (matatu["route_id"], matatu["route_name"], route_name),
    ).fetchall()

    location = connection.execute(
        "SELECT * FROM matatu_locations WHERE matatu_id = ?",
        (matatu_id,),
    ).fetchone()

    if location is None and stages:
        first_stage = stages[0]
        now_iso = datetime.now(timezone.utc).isoformat()
        connection.execute(
            """
            INSERT OR REPLACE INTO matatu_locations
            (matatu_id, latitude, longitude, current_stage_sequence, speed, accuracy, last_updated_at, location_source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                matatu_id,
                first_stage["latitude"],
                first_stage["longitude"],
                first_stage["sequence_number"],
                20.0,
                10.0,
                now_iso,
                "simulation",
            ),
        )
        connection.commit()
        location = connection.execute(
            "SELECT * FROM matatu_locations WHERE matatu_id = ?", (matatu_id,)
        ).fetchone()

    connection.close()
    return jsonify({
        "id": matatu["id"],
        "plate": matatu["registration_number"],
        "route": route_name,
        "route_description": route["description"] if route else None,
        "code": f"MATATU-{matatu['id']:03d}",
        "stages": [row_to_dict(stage) for stage in stages],
        "location": location_payload(location) if location else None,
    })

@app.route("/api/passenger/history", methods=["GET"])
def api_passenger_history():
    matatu_id = request.args.get("matatu_id", type=int)
    connection = get_db_connection()
    query = """
        SELECT passenger_destinations.id, passenger_destinations.passenger_token,
               passenger_destinations.status, passenger_destinations.destination_stage_id,
               stages.name AS destination, stages.sequence_number AS destination_sequence
        FROM passenger_destinations
        JOIN stages ON stages.id = passenger_destinations.destination_stage_id
    """
    parameters = ()
    if matatu_id is not None:
        query += " WHERE passenger_destinations.matatu_id = ?"
        parameters = (matatu_id,)
    query += " ORDER BY passenger_destinations.id DESC"
    history = connection.execute(query, parameters).fetchall()
    connection.close()
    return jsonify([row_to_dict(item) for item in history])

@app.route("/api/passenger/register", methods=["POST"])
def api_passenger_register():
    payload = request.get_json(silent=True) or {}
    matatu_id = payload.get("matatu_id")
    destination_stage_id = payload.get("destination_stage_id")
    if not isinstance(matatu_id, int) or not isinstance(destination_stage_id, int):
        return jsonify({
            "error": {
                "message": "matatu_id and destination_stage_id are required",
                "fields": {
                    "matatu_id": "Enter a valid vehicle.",
                    "destination_stage_id": "Choose a valid destination.",
                },
            }
        }), 422

    connection = get_db_connection()
    matatu = connection.execute(
        "SELECT id, route_name, route_id FROM matatus WHERE id = ?", (matatu_id,)
    ).fetchone()
    if matatu is None:
        connection.close()
        return jsonify({"error": {"message": "Matatu not found"}}), 404

    stage = connection.execute(
        """
        SELECT id, name, sequence_number FROM stages
        WHERE id = ? AND (route_id = ? OR route_name = ?) AND is_archived = 0
        """,
        (destination_stage_id, matatu["route_id"], matatu["route_name"]),
    ).fetchone()
    if stage is None:
        connection.close()
        return jsonify({"error": {"message": "Destination is not on this route"}}), 422

    access_token = secrets.token_urlsafe(32)
    access_token_hash = hashlib.sha256(
        access_token.encode("utf-8")
    ).hexdigest()

    cursor = connection.execute(
        """
        INSERT INTO passenger_destinations
            (
                matatu_id,
                passenger_token,
                destination_stage_id,
                access_token_hash
            )
        VALUES (?, ?, ?, ?)
        """,
        (matatu_id, "TEMP", destination_stage_id, access_token_hash),
    )
    passenger_id = cursor.lastrowid
    passenger_token = f"P{passenger_id:03d}"
    connection.execute(
        "UPDATE passenger_destinations SET passenger_token = ? WHERE id = ?",
        (passenger_token, passenger_id),
    )
    connection.commit()
    connection.close()
    return jsonify({
        "id": passenger_id,
        "journey_id": passenger_id,
        "passenger_token": passenger_token,
        "access_token": access_token,
        "destination": stage["name"],
        "destination_stage_id": stage["id"],
        "destination_sequence": stage["sequence_number"],
        "status": "waiting",
    }), 201

@app.route("/api/matatus/<int:matatu_id>/location", methods=["POST", "OPTIONS"])
def api_update_matatu_location(matatu_id):
    if request.method == "OPTIONS":
        return "", 204

    authorization_error = require_location_update_authorization(matatu_id)
    if authorization_error:
        return authorization_error
    if LOCATION_SOURCE != "gps":
        return jsonify({
            "error": {"message": "GPS location updates are disabled by configuration"}
        }), 409

    payload = request.get_json(silent=True) or {}
    try:
        connection = get_db_connection()
        result = update_matatu_location(
            connection,
            matatu_id,
            payload.get("latitude"),
            payload.get("longitude"),
            payload.get("speed"),
            payload.get("accuracy"),
            payload.get("recorded_at"),
            "gps",
        )
        connection.commit()
        connection.close()
    except LocationUpdateError as error:
        if "connection" in locals():
            connection.rollback()
            connection.close()
        return jsonify({"error": {"message": str(error)}}), error.status_code

    return jsonify(result), 200

# =====================================================
# AUTHORIZATION: ADMINISTRATOR ACCESS
# =====================================================


# =====================================================
# AUTHENTICATION: LOGIN
# =====================================================

@app.route("/api/auth/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}

    email = data.get("email", "").strip().lower()
    password = data.get("password", "")

    if not email or not password:
        return jsonify({
            "success": False,
            "message": "Email and password are required."
        }), 400

    connection = get_db_connection()

    try:
        # Check administrator accounts first.
        user = connection.execute(
            """
            SELECT id, full_name, email, password_hash
            FROM admins
            WHERE email = ? AND is_active = 1
            """,
            (email,)
        ).fetchone()

        role = "admin"

        # If no administrator was found, check conductors.
        if user is None:
            user = connection.execute(
                """
                SELECT id, full_name, email, password_hash
                FROM conductors
                WHERE email = ? AND is_active = 1
                """,
                (email,)
            ).fetchone()

            role = "conductor"

        # Verify account and password.
        if user is None or not check_password_hash(
            user["password_hash"], password
        ):
            return jsonify({
                "success": False,
                "message": "Invalid email or password."
            }), 401

        assigned_matatu = None

        # Every conductor must have an active matatu assignment.
        if role == "conductor":
            assigned_matatu = connection.execute(
                """
                SELECT
                    m.id AS matatu_id,
                    m.registration_number,
                    m.route_name
                FROM matatu_assignments ma
                JOIN matatus m ON m.id = ma.matatu_id
                WHERE ma.conductor_id = ?
                  AND ma.ended_at IS NULL
                """,
                (user["id"],)
            ).fetchone()

            if assigned_matatu is None:
                return jsonify({
                    "success": False,
                    "message": "You do not have an active matatu assignment."
                }), 403

        # Start a fresh authenticated session.
        session.clear()

        session["user_id"] = user["id"]
        session["full_name"] = user["full_name"]
        session["email"] = user["email"]
        session["role"] = role

        session["csrf_token"] = secrets.token_urlsafe(32)

        if assigned_matatu is not None:
            session["matatu_id"] = assigned_matatu["matatu_id"]

        response_user = {
            "id": user["id"],
            "full_name": user["full_name"],
            "email": user["email"],
            "role": role
        }

        if assigned_matatu is not None:
            response_user["matatu"] = {
                "id": assigned_matatu["matatu_id"],
                "registration_number": assigned_matatu["registration_number"],
                "route_name": assigned_matatu["route_name"]
            }

        return jsonify({
                "success": True,
                "message": "Login successful.",
                "csrf_token": session["csrf_token"],
                "user": response_user
            }), 200

    finally:
        connection.close()

# =====================================================
# SECURITY: CSRF PROTECTION
# =====================================================

def csrf_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        session_token = session.get("csrf_token")
        request_token = request.headers.get("X-CSRF-Token")

        if (
            not session_token
            or not request_token
            or not secrets.compare_digest(
                session_token,
                request_token
            )
        ):
            return jsonify({
                "success": False,
                "message": "Invalid or missing CSRF token."
            }), 403

        return f(*args, **kwargs)

    return decorated_function

# =====================================================
# ADMIN: CREATE CONDUCTOR AND ASSIGN MATATU
# =====================================================

# =====================================================
# AUTHORIZATION: CONDUCTOR ACCESS
# =====================================================

def conductor_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):

        # Confirm that a user is logged in.
        if "user_id" not in session:
            return jsonify({
                "success": False,
                "message": "Authentication required."
            }), 401

        # Only conductors may access conductor endpoints.
        if session.get("role") != "conductor":
            return jsonify({
                "success": False,
                "message": "Conductor access required."
            }), 403

        connection = get_db_connection()

        try:
            # Verify that the conductor account still exists and is active.
            conductor = connection.execute(
                """
                SELECT is_active
                FROM conductors
                WHERE id = ?
                """,
                (session["user_id"],)
            ).fetchone()

            # Reject archived, suspended, or deleted conductor accounts.
            if conductor is None or conductor["is_active"] != 1:
                session.clear()

                return jsonify({
                    "success": False,
                    "message": "Your conductor account is inactive. Please contact the administrator."
                }), 401

            # Retrieve the conductor's current active matatu assignment.
            assignment = connection.execute(
                """
                SELECT matatu_id
                FROM matatu_assignments
                WHERE conductor_id = ?
                  AND ended_at IS NULL
                """,
                (session["user_id"],)
            ).fetchone()

        finally:
            connection.close()

        # A conductor must have an active assignment.
        if assignment is None:
            session.pop("matatu_id", None)

            return jsonify({
                "success": False,
                "message": "You do not have an active matatu assignment."
            }), 403

        assigned_matatu_id = assignment["matatu_id"]

        # If the URL contains a matatu ID, verify ownership.
        requested_matatu_id = kwargs.get("matatu_id")

        if requested_matatu_id is not None and requested_matatu_id != 0:
            if requested_matatu_id != assigned_matatu_id:
                return jsonify({
                    "success": False,
                    "message": "You are not authorized to access this matatu."
                }), 403
        elif "matatu_id" in kwargs:
            kwargs["matatu_id"] = assigned_matatu_id

        # Keep the current assignment in the session.
        session["matatu_id"] = assigned_matatu_id

        return f(*args, **kwargs)

    return decorated_function
    # =====================================================
# AUTHORIZATION: PASSENGER ACCESS
# =====================================================

def get_authenticated_passenger(connection):
    auth_header = request.headers.get("Authorization", "")

    scheme, separator, token = auth_header.partition(" ")

    if (
        not separator
        or scheme.lower() != "bearer"
        or not token.strip()
    ):
        return None

    token = token.strip()

    token_hash = hashlib.sha256(
        token.encode("utf-8")
    ).hexdigest()

    journey = connection.execute(
        """
        SELECT
            id,
            matatu_id,
            passenger_token,
            destination_stage_id,
            status
        FROM passenger_destinations
        WHERE access_token_hash = ?
        """,
        (token_hash,)
    ).fetchone()

    return journey

# =====================================================
# AUTH: GET CURRENT USER
# =====================================================

@app.route("/api/auth/me", methods=["GET"])
def api_current_user():
    # Confirm that a user is logged in.
    if "user_id" not in session:
        return jsonify({
            "success": False,
            "message": "Not authenticated."
        }), 401

    user = {
        "id": session["user_id"],
        "full_name": session["full_name"],
        "email": session["email"],
        "role": session["role"]
    }

    if session["role"] == "conductor":
        connection = get_db_connection()

        try:
            # Verify that the conductor account still exists and is active.
            conductor = connection.execute(
                """
                SELECT is_active
                FROM conductors
                WHERE id = ?
                """,
                (session["user_id"],)
            ).fetchone()

            # Reject archived or deleted conductor accounts.
            if conductor is None or conductor["is_active"] != 1:
                session.clear()

                return jsonify({
                    "success": False,
                    "message": "Your conductor account is inactive. Please contact the administrator."
                }), 401

            # Retrieve the conductor's current active matatu assignment.
            assigned_matatu = connection.execute(
                """
                SELECT
                    m.id AS matatu_id,
                    m.registration_number,
                    m.route_name
                FROM matatu_assignments ma
                JOIN matatus m ON m.id = ma.matatu_id
                WHERE ma.conductor_id = ?
                  AND ma.ended_at IS NULL
                """,
                (session["user_id"],)
            ).fetchone()

            # A conductor without an active assignment cannot operate.
            if assigned_matatu is None:
                session.clear()

                return jsonify({
                    "success": False,
                    "message": "No active matatu assignment found."
                }), 403

            user["matatu"] = {
                "id": assigned_matatu["matatu_id"],
                "registration_number": assigned_matatu["registration_number"],
                "route_name": assigned_matatu["route_name"]
            }

        finally:
            connection.close()

    return jsonify({
        "success": True,
        "user": user,
        "csrf_token": session.get("csrf_token")
    }), 200
# =====================================================
# AUTH: LOGOUT
# =====================================================

@app.route("/api/auth/logout", methods=["POST"])
@csrf_required
def api_logout():
    session.clear()

    return jsonify({
        "success": True,
        "message": "Logout successful."
    }), 200

# =====================================================
# ADMIN: ROUTE MANAGEMENT
# =====================================================

@app.route("/api/admin/routes", methods=["GET"])
@admin_required
def get_admin_routes():
    connection = get_db_connection()

    try:
        routes = connection.execute("""
            SELECT
                r.id,
                r.name,
                r.description,
                r.is_active,
                r.created_at,
                r.updated_at,
                COUNT(s.id) AS stage_count
            FROM routes AS r
            LEFT JOIN stages AS s
                ON s.route_id = r.id
            GROUP BY
                r.id,
                r.name,
                r.description,
                r.is_active,
                r.created_at,
                r.updated_at
            ORDER BY r.name ASC
        """).fetchall()

        return jsonify({
            "success": True,
            "routes": [
                {
                    "id": route["id"],
                    "name": route["name"],
                    "description": route["description"],
                    "is_active": bool(route["is_active"]),
                    "created_at": route["created_at"],
                    "updated_at": route["updated_at"],
                    "stage_count": route["stage_count"]
                }
                for route in routes
            ]
        }), 200

    except sqlite3.Error:
        app.logger.exception("Failed to retrieve routes.")

        return jsonify({
            "success": False,
            "message": "Unable to retrieve routes."
        }), 500

    finally:
        connection.close()

@app.route("/api/admin/routes", methods=["POST"])
@admin_required
@csrf_required
def create_admin_route():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "success": False,
            "message": "A valid JSON request is required."
        }), 400

    name = data.get("name")
    description = data.get("description")

    if not isinstance(name, str) or not name.strip():
        return jsonify({
            "success": False,
            "message": "Route name is required."
        }), 400

    name = name.strip()

    if description is not None and not isinstance(description, str):
        return jsonify({
            "success": False,
            "message": "Route description must be text."
        }), 400

    description = description.strip() if description else None

    connection = get_db_connection()

    try:
        cursor = connection.execute("""
            INSERT INTO routes (name, description)
            VALUES (?, ?)
        """, (name, description))

        route_id = cursor.lastrowid
        connection.commit()

        return jsonify({
            "success": True,
            "message": "Route created successfully.",
            "route": {
                "id": route_id,
                "name": name,
                "description": description,
                "is_active": True,
                "stage_count": 0
            }
        }), 201

    except sqlite3.IntegrityError:
        connection.rollback()

        return jsonify({
            "success": False,
            "message": "A route with this name already exists."
        }), 409

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception("Failed to create route.")

        return jsonify({
            "success": False,
            "message": "Unable to create route."
        }), 500

    finally:
        connection.close()


@app.route("/api/admin/routes/<int:route_id>", methods=["PUT"])
@admin_required
@csrf_required
def update_admin_route(route_id):
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "success": False,
            "message": "A valid JSON request is required."
        }), 400

    if "name" not in data and "description" not in data:
        return jsonify({
            "success": False,
            "message": "No route details provided."
        }), 400

    name = data.get("name")
    description = data.get("description")

    if "name" in data:
        if not isinstance(name, str) or not name.strip():
            return jsonify({
                "success": False,
                "message": "Route name cannot be empty."
            }), 400

        name = name.strip()

    if "description" in data:
        if description is not None and not isinstance(description, str):
            return jsonify({
                "success": False,
                "message": "Route description must be text."
            }), 400

        description = description.strip() if description else None

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        route = connection.execute("""
            SELECT id, name, description
            FROM routes
            WHERE id = ?
        """, (route_id,)).fetchone()

        if route is None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Route not found."
            }), 404

        new_name = name if "name" in data else route["name"]

        new_description = (
            description
            if "description" in data
            else route["description"]
        )

        connection.execute("""
            UPDATE routes
            SET name = ?,
                description = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (new_name, new_description, route_id))

        # Synchronize legacy route names while preserving IDs.
        if new_name != route["name"]:
            connection.execute("""
                UPDATE stages
                SET route_name = ?
                WHERE route_id = ?
            """, (new_name, route_id))

            connection.execute("""
                UPDATE matatus
                SET route_name = ?
                WHERE route_id = ?
            """, (new_name, route_id))

        stage_count = connection.execute("""
            SELECT COUNT(*)
            FROM stages
            WHERE route_id = ?
        """, (route_id,)).fetchone()[0]

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Route updated successfully.",
            "route": {
                "id": route_id,
                "name": new_name,
                "description": new_description,
                "stage_count": stage_count
            }
        }), 200

    except sqlite3.IntegrityError:
        connection.rollback()

        return jsonify({
            "success": False,
            "message": "A route with this name already exists."
        }), 409

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to update route %s.", route_id
        )

        return jsonify({
            "success": False,
            "message": "Unable to update route."
        }), 500

    finally:
        connection.close()


@app.route(
    "/api/admin/routes/<int:route_id>/deactivate",
    methods=["POST"]
)
@admin_required
@csrf_required
def deactivate_admin_route(route_id):
    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        route = connection.execute("""
            SELECT id, name, is_active
            FROM routes
            WHERE id = ?
        """, (route_id,)).fetchone()

        if route is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Route not found."
            }), 404

        if route["is_active"] == 0:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Route is already inactive."
            }), 409

        connection.execute("""
            UPDATE routes
            SET is_active = 0,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (route_id,))

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Route deactivated successfully.",
            "route": {
                "id": route_id,
                "name": route["name"],
                "is_active": False
            }
        }), 200

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to deactivate route %s.", route_id
        )

        return jsonify({
            "success": False,
            "message": "Unable to deactivate route."
        }), 500

    finally:
        connection.close()


@app.route(
    "/api/admin/routes/<int:route_id>/activate",
    methods=["POST"]
)
@admin_required
@csrf_required
def activate_admin_route(route_id):
    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        route = connection.execute("""
            SELECT id, name, is_active
            FROM routes
            WHERE id = ?
        """, (route_id,)).fetchone()

        if route is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Route not found."
            }), 404

        if route["is_active"] == 1:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Route is already active."
            }), 409

        connection.execute("""
            UPDATE routes
            SET is_active = 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (route_id,))

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Route activated successfully.",
            "route": {
                "id": route_id,
                "name": route["name"],
                "is_active": True
            }
        }), 200

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to activate route %s.", route_id
        )

        return jsonify({
            "success": False,
            "message": "Unable to activate route."
        }), 500

    finally:
        connection.close()

@app.route(
    "/api/admin/routes/<int:route_id>",
    methods=["DELETE"]
)
@admin_required
@csrf_required
def delete_admin_route(route_id):
    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        route = connection.execute("""
            SELECT id, name
            FROM routes
            WHERE id = ?
        """, (route_id,)).fetchone()

        if route is None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Route not found."
            }), 404

        stage_count = connection.execute("""
            SELECT COUNT(*)
            FROM stages
            WHERE route_id = ?
        """, (route_id,)).fetchone()[0]

        matatu_count = connection.execute("""
            SELECT COUNT(*)
            FROM matatus
            WHERE route_id = ?
        """, (route_id,)).fetchone()[0]

        if stage_count > 0 or matatu_count > 0:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": (
                    "Route cannot be deleted while dependent "
                    "stages or matatus exist."
                ),
                "dependencies": {
                    "stages": stage_count,
                    "matatus": matatu_count
                }
            }), 409

        connection.execute("""
            DELETE FROM routes
            WHERE id = ?
        """, (route_id,))

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Route deleted successfully.",
            "route": {
                "id": route_id,
                "name": route["name"]
            }
        }), 200

    except sqlite3.IntegrityError:
        connection.rollback()
        app.logger.exception(
            "Route %s deletion blocked by database constraints.",
            route_id
        )

        return jsonify({
            "success": False,
            "message": (
                "Route cannot be deleted because dependent "
                "records still exist."
            )
        }), 409

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to delete route %s.", route_id
        )

        return jsonify({
            "success": False,
            "message": "Unable to delete route."
        }), 500

    finally:
        connection.close()



def insert_route_stage_at_position(
    connection,
    route,
    active_stages,
    name,
    latitude,
    longitude,
    position,
):
    """Insert a stage and keep active route positions contiguous."""
    active_count = len(active_stages)
    max_sequence = max(
        (stage["sequence_number"] for stage in active_stages),
        default=0,
    )
    offset = max_sequence + active_count + 2

    for stage in active_stages:
        connection.execute(
            "UPDATE stages SET sequence_number = ? WHERE id = ?",
            (stage["sequence_number"] + offset, stage["id"]),
        )

    cursor = connection.execute(
        """
        INSERT INTO stages (
            route_name,
            name,
            latitude,
            longitude,
            sequence_number,
            route_id,
            is_archived,
            archived_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 0, NULL)
        """,
        (
            route["name"],
            name.strip(),
            latitude,
            longitude,
            max_sequence + (2 * offset) + 1,
            route["id"],
        ),
    )
    new_stage_id = cursor.lastrowid

    ordered_ids = [stage["id"] for stage in active_stages]
    ordered_ids.insert(position - 1, new_stage_id)

    for sequence, stage_id in enumerate(ordered_ids, start=1):
        connection.execute(
            "UPDATE stages SET sequence_number = ? WHERE id = ?",
            (sequence, stage_id),
        )

    return new_stage_id


@app.route("/api/admin/routes/<int:route_id>/stages", methods=["POST"])
@admin_required
@csrf_required
def create_admin_route_stage(route_id):
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "success": False,
            "message": "A valid JSON object is required."
        }), 400

    name = data.get("name")
    latitude = data.get("latitude")
    longitude = data.get("longitude")
    position = data.get("position")

    if not isinstance(name, str) or not name.strip():
        return jsonify({
            "success": False,
            "message": "Stage name is required."
        }), 400

    if (
        isinstance(latitude, bool)
        or not isinstance(latitude, (int, float))
        or not -90 <= latitude <= 90
    ):
        return jsonify({
            "success": False,
            "message": "Latitude must be a number between -90 and 90."
        }), 400

    if (
        isinstance(longitude, bool)
        or not isinstance(longitude, (int, float))
        or not -180 <= longitude <= 180
    ):
        return jsonify({
            "success": False,
            "message": "Longitude must be a number between -180 and 180."
        }), 400

    if (
        isinstance(position, bool)
        or not isinstance(position, int)
        or position < 1
    ):
        return jsonify({
            "success": False,
            "message": "Position must be a positive integer."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        route = connection.execute("""
            SELECT id, name
            FROM routes
            WHERE id = ?
        """, (route_id,)).fetchone()

        if route is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Route not found."
            }), 404

        active_stages = connection.execute("""
            SELECT id, sequence_number
            FROM stages
            WHERE route_id = ?
              AND is_archived = 0
            ORDER BY sequence_number ASC, id ASC
        """, (route_id,)).fetchall()

        if position > len(active_stages) + 1:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Position is outside the valid stage range."
            }), 400

        new_stage_id = insert_route_stage_at_position(
            connection,
            route,
            active_stages,
            name,
            latitude,
            longitude,
            position,
        )

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Stage created successfully.",
            "stage": {
                "id": new_stage_id,
                "route_id": route_id,
                "route_name": route["name"],
                "name": name.strip(),
                "latitude": latitude,
                "longitude": longitude,
                "sequence_number": position,
                "is_archived": False,
                "archived_at": None
            }
        }), 201

    except sqlite3.IntegrityError:
        connection.rollback()
        app.logger.exception(
            "Stage creation integrity error for route %s.", route_id
        )
        return jsonify({
            "success": False,
            "message": "Stage creation conflicts with existing data."
        }), 409

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to create stage for route %s.", route_id
        )
        return jsonify({
            "success": False,
            "message": "Unable to create stage."
        }), 500

    finally:
        connection.close()


@app.route("/api/admin/stages/<int:stage_id>", methods=["PUT"])
@admin_required
@csrf_required
def update_admin_stage(stage_id):
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "success": False,
            "message": "A valid JSON object is required."
        }), 400

    name = data.get("name")
    latitude = data.get("latitude")
    longitude = data.get("longitude")

    if not isinstance(name, str) or not name.strip():
        return jsonify({
            "success": False,
            "message": "Stage name is required."
        }), 400

    if (
        isinstance(latitude, bool)
        or not isinstance(latitude, (int, float))
        or not -90 <= latitude <= 90
    ):
        return jsonify({
            "success": False,
            "message": "Latitude must be a number between -90 and 90."
        }), 400

    if (
        isinstance(longitude, bool)
        or not isinstance(longitude, (int, float))
        or not -180 <= longitude <= 180
    ):
        return jsonify({
            "success": False,
            "message": "Longitude must be a number between -180 and 180."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        stage = connection.execute("""
            SELECT id, route_id, route_name, name,
                   latitude, longitude, sequence_number,
                   is_archived, archived_at
            FROM stages
            WHERE id = ?
        """, (stage_id,)).fetchone()

        if stage is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Stage not found."
            }), 404


        connection.execute("""
            UPDATE stages
            SET name = ?,
                latitude = ?,
                longitude = ?
            WHERE id = ?
        """, (
            name.strip(),
            latitude,
            longitude,
            stage_id
        ))

        updated_stage = connection.execute("""
            SELECT id, route_id, route_name, name,
                   latitude, longitude, sequence_number,
                   is_archived, archived_at
            FROM stages
            WHERE id = ?
        """, (stage_id,)).fetchone()

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Stage updated successfully.",
            "stage": {
                "id": updated_stage["id"],
                "route_id": updated_stage["route_id"],
                "route_name": updated_stage["route_name"],
                "name": updated_stage["name"],
                "latitude": updated_stage["latitude"],
                "longitude": updated_stage["longitude"],
                "sequence_number": updated_stage["sequence_number"],
                "is_archived": bool(updated_stage["is_archived"]),
                "archived_at": updated_stage["archived_at"]
            }
        }), 200

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to update stage %s.", stage_id
        )
        return jsonify({
            "success": False,
            "message": "Unable to update stage."
        }), 500

    finally:
        connection.close()



@app.route("/api/admin/stages/<int:stage_id>/archive", methods=["POST"])
@admin_required
@csrf_required
def archive_admin_stage(stage_id):
    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        stage = connection.execute("""
            SELECT id, route_id, name, sequence_number,
                   is_archived, archived_at
            FROM stages
            WHERE id = ?
        """, (stage_id,)).fetchone()

        if stage is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Stage not found."
            }), 404


        if stage["is_archived"]:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Stage is already archived."
            }), 409

        route_id = stage["route_id"]

        # Archive first so the partial unique index excludes this stage.
        connection.execute("""
            UPDATE stages
            SET is_archived = 1,
                archived_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (stage_id,))

        # Retrieve the remaining active stages in their current order.
        active_stages = connection.execute("""
            SELECT id, sequence_number
            FROM stages
            WHERE route_id IS ?
              AND is_archived = 0
            ORDER BY sequence_number ASC, id ASC
        """, (route_id,)).fetchall()

        # Move all remaining stages to temporary positions first.
        # This avoids collisions with the unique active-stage index.
        max_sequence = max(
            (row["sequence_number"] for row in active_stages),
            default=0
        )
        temporary_base = max_sequence + len(active_stages) + 1

        for offset, active_stage in enumerate(active_stages, start=1):
            connection.execute("""
                UPDATE stages
                SET sequence_number = ?
                WHERE id = ?
            """, (
                temporary_base + offset,
                active_stage["id"]
            ))

        # Assign consecutive active positions starting at 1.
        for position, active_stage in enumerate(active_stages, start=1):
            connection.execute("""
                UPDATE stages
                SET sequence_number = ?
                WHERE id = ?
            """, (
                position,
                active_stage["id"]
            ))

        archived_stage = connection.execute("""
            SELECT id, route_id, route_name, name,
                   latitude, longitude, sequence_number,
                   is_archived, archived_at
            FROM stages
            WHERE id = ?
        """, (stage_id,)).fetchone()

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Stage archived successfully.",
            "stage": {
                "id": archived_stage["id"],
                "route_id": archived_stage["route_id"],
                "route_name": archived_stage["route_name"],
                "name": archived_stage["name"],
                "latitude": archived_stage["latitude"],
                "longitude": archived_stage["longitude"],
                "sequence_number": archived_stage["sequence_number"],
                "is_archived": bool(archived_stage["is_archived"]),
                "archived_at": archived_stage["archived_at"]
            }
        }), 200

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to archive stage %s.", stage_id
        )
        return jsonify({
            "success": False,
            "message": "Unable to archive stage."
        }), 500

    finally:
        connection.close()


@app.route("/api/admin/stages/<int:stage_id>/restore", methods=["POST"])
@admin_required
@csrf_required
def restore_admin_stage(stage_id):
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "success": False,
            "message": "A valid JSON object is required."
        }), 400

    position = data.get("position")

    if (
        isinstance(position, bool)
        or not isinstance(position, int)
        or position < 1
    ):
        return jsonify({
            "success": False,
            "message": "Position must be a positive integer."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        stage = connection.execute("""
            SELECT id, route_id, route_name, name,
                   latitude, longitude, sequence_number,
                   is_archived, archived_at
            FROM stages
            WHERE id = ?
        """, (stage_id,)).fetchone()

        if stage is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Stage not found."
            }), 404


        if not stage["is_archived"]:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Stage is already active."
            }), 409

        route_id = stage["route_id"]

        if route_id is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Stage is not assigned to a route."
            }), 409

        active_stages = connection.execute("""
            SELECT id, sequence_number
            FROM stages
            WHERE route_id = ?
              AND is_archived = 0
            ORDER BY sequence_number ASC, id ASC
        """, (route_id,)).fetchall()

        active_count = len(active_stages)

        if position > active_count + 1:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": (
                    f"Position must be between 1 and {active_count + 1}."
                )
            }), 400

        # Move existing active stages to temporary positions.
        # This prevents collisions with the partial unique index.
        max_sequence = max(
            (row["sequence_number"] for row in active_stages),
            default=0
        )
        temporary_base = max_sequence + active_count + 1

        for offset, active_stage in enumerate(active_stages, start=1):
            connection.execute("""
                UPDATE stages
                SET sequence_number = ?
                WHERE id = ?
            """, (
                temporary_base + offset,
                active_stage["id"]
            ))

        # Restore the stage at a temporary position.
        restored_temp_position = temporary_base + active_count + 1

        connection.execute("""
            UPDATE stages
            SET is_archived = 0,
                archived_at = NULL,
                sequence_number = ?
            WHERE id = ?
        """, (restored_temp_position, stage_id))

        # Insert the restored stage into the requested position.
        ordered_stage_ids = [
            row["id"] for row in active_stages
        ]
        ordered_stage_ids.insert(position - 1, stage_id)

        # Assign final consecutive positions.
        for new_position, ordered_stage_id in enumerate(
            ordered_stage_ids, start=1
        ):
            connection.execute("""
                UPDATE stages
                SET sequence_number = ?
                WHERE id = ?
            """, (new_position, ordered_stage_id))

        restored_stage = connection.execute("""
            SELECT id, route_id, route_name, name,
                   latitude, longitude, sequence_number,
                   is_archived, archived_at
            FROM stages
            WHERE id = ?
        """, (stage_id,)).fetchone()

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Stage restored successfully.",
            "stage": {
                "id": restored_stage["id"],
                "route_id": restored_stage["route_id"],
                "route_name": restored_stage["route_name"],
                "name": restored_stage["name"],
                "latitude": restored_stage["latitude"],
                "longitude": restored_stage["longitude"],
                "sequence_number": restored_stage["sequence_number"],
                "is_archived": bool(restored_stage["is_archived"]),
                "archived_at": restored_stage["archived_at"]
            }
        }), 200

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to restore stage %s.", stage_id
        )
        return jsonify({
            "success": False,
            "message": "Unable to restore stage."
        }), 500

    finally:
        connection.close()


@app.route("/api/admin/stages/<int:stage_id>", methods=["DELETE"])
@admin_required
@csrf_required
def delete_admin_stage(stage_id):
    data = request.get_json(silent=True)

    if not isinstance(data, dict) or data.get("confirm") is not True:
        return jsonify({
            "success": False,
            "message": "Explicit confirmation is required."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        stage = connection.execute("""
            SELECT id, route_id, name, is_archived
            FROM stages
            WHERE id = ?
        """, (stage_id,)).fetchone()

        if stage is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Stage not found."
            }), 404


        if not stage["is_archived"]:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Only archived stages can be permanently deleted."
            }), 409

        # Check every historical reference, regardless of request status.
        reference_checks = [
            (
                "passenger_destinations",
                "destination_stage_id"
            ),
            (
                "destination_change_requests",
                "current_destination_stage_id"
            ),
            (
                "destination_change_requests",
                "requested_destination_stage_id"
            )
        ]

        for table_name, column_name in reference_checks:
            reference = connection.execute(
                f"""
                SELECT 1
                FROM {table_name}
                WHERE {column_name} = ?
                LIMIT 1
                """,
                (stage_id,)
            ).fetchone()

            if reference is not None:
                connection.rollback()
                return jsonify({
                    "success": False,
                    "error": "STAGE_HAS_HISTORICAL_REFERENCES",
                    "message": (
                        "Stage cannot be deleted because historical "
                        "passenger or journey records reference it."
                    )
                }), 409

        connection.execute("""
            DELETE FROM stages
            WHERE id = ?
        """, (stage_id,))

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Stage permanently deleted.",
            "stage_id": stage_id
        }), 200

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to permanently delete stage %s.", stage_id
        )
        return jsonify({
            "success": False,
            "message": "Unable to permanently delete stage."
        }), 500

    finally:
        connection.close()



@app.route("/api/admin/routes/<int:route_id>/stages/reorder", methods=["PUT"])
@admin_required
@csrf_required
def reorder_admin_route_stages(route_id):
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "success": False,
            "message": "Invalid request data."
        }), 400

    stage_ids = data.get("stage_ids")

    if not isinstance(stage_ids, list):
        return jsonify({
            "success": False,
            "message": "stage_ids must be a list."
        }), 400

    if any(
        type(stage_id) is not int or stage_id <= 0
        for stage_id in stage_ids
    ):
        return jsonify({
            "success": False,
            "message": "Every stage ID must be a positive integer."
        }), 400

    if len(stage_ids) != len(set(stage_ids)):
        return jsonify({
            "success": False,
            "message": "Duplicate stage IDs are not allowed."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        route = connection.execute("""
            SELECT id
            FROM routes
            WHERE id = ?
        """, (route_id,)).fetchone()

        if route is None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Route not found."
            }), 404

        active_stages = connection.execute("""
            SELECT id, sequence_number
            FROM stages
            WHERE route_id = ?
              AND is_archived = 0
            ORDER BY sequence_number ASC, id ASC
        """, (route_id,)).fetchall()

        existing_ids = {
            stage["id"] for stage in active_stages
        }

        if (
            len(stage_ids) != len(active_stages)
            or set(stage_ids) != existing_ids
        ):
            connection.rollback()

            return jsonify({
                "success": False,
                "message": (
                    "The submitted stage IDs must contain every "
                    "active stage belonging to this route exactly once."
                )
            }), 400

        max_sequence = max(
            (
                stage["sequence_number"]
                for stage in active_stages
            ),
            default=0
        )

        temporary_offset = (
            max_sequence + len(active_stages) + 1000
        )

        # Move active stages to temporary sequence numbers.
        connection.execute("""
            UPDATE stages
            SET sequence_number = sequence_number + ?
            WHERE route_id = ?
              AND is_archived = 0
        """, (temporary_offset, route_id))

        # Apply the requested final ordering.
        for position, stage_id in enumerate(stage_ids, start=1):
            connection.execute("""
                UPDATE stages
                SET sequence_number = ?
                WHERE id = ?
                  AND route_id = ?
                  AND is_archived = 0
            """, (position, stage_id, route_id))

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Route stages reordered successfully.",
            "stage_ids": stage_ids
        }), 200

    except sqlite3.Error:
        if connection.in_transaction:
            connection.rollback()

        app.logger.exception(
            "Failed to reorder stages for route %s.",
            route_id
        )

        return jsonify({
            "success": False,
            "message": "Unable to reorder route stages."
        }), 500

    finally:
        connection.close()


@app.route("/api/admin/routes/<int:route_id>/stages", methods=["GET"])
@admin_required
def get_admin_route_stages(route_id):
    connection = get_db_connection()

    try:
        route = connection.execute("""
            SELECT id, name, description, is_active
            FROM routes
            WHERE id = ?
        """, (route_id,)).fetchone()

        if route is None:


            return jsonify({
                "success": False,
                "message": "Route not found."
            }), 404

        stages = connection.execute("""
            SELECT
                id,
                route_id,
                route_name,
                name,
                latitude,
                longitude,
                sequence_number,
                is_archived,
                archived_at
            FROM stages
            WHERE route_id = ?
            ORDER BY sequence_number ASC, id ASC
        """, (route_id,)).fetchall()

        return jsonify({
            "success": True,
            "route": {
                "id": route["id"],
                "name": route["name"],
                "description": route["description"],
                "is_active": route["is_active"]
            },
            "stages": [
                {
                    "id": stage["id"],
                    "route_id": stage["route_id"],
                    "route_name": stage["route_name"],
                    "name": stage["name"],
                    "latitude": stage["latitude"],
                    "longitude": stage["longitude"],
                    "sequence_number": stage["sequence_number"],
                    "is_archived": bool(stage["is_archived"]),
                    "archived_at": stage["archived_at"]
                }
                for stage in stages
            ]
        }), 200

    except sqlite3.Error:
        app.logger.exception(
            "Failed to retrieve stages for route %s.",
            route_id
        )
        return jsonify({
            "success": False,
            "message": "Unable to retrieve route stages."
        }), 500

    finally:
        connection.close()


@app.route("/api/admin/matatus", methods=["POST"])
@admin_required
@csrf_required
def create_admin_matatu():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "success": False,
            "message": "A valid JSON request is required."
        }), 400

    registration_number = data.get("registration_number")
    route_id = data.get("route_id")

    if not isinstance(registration_number, str):
        return jsonify({
            "success": False,
            "message": "Registration number is required."
        }), 400

    registration_number = registration_number.strip()

    if not registration_number:
        return jsonify({
            "success": False,
            "message": "Registration number cannot be empty."
        }), 400

    if (
        isinstance(route_id, bool)
        or not isinstance(route_id, int)
        or route_id <= 0
    ):
        return jsonify({
            "success": False,
            "message": "A valid route ID is required."
        }), 400

    normalized_registration = registration_number.upper()

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        # Registration numbers remain reserved permanently.
        existing_registration = connection.execute("""
            SELECT id
            FROM matatu_registration_registry
            WHERE normalized_registration_number = ?
        """, (normalized_registration,)).fetchone()

        if existing_registration:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "This registration number has already been used."
            }), 409

        # New matatus must use an active route.
        route = connection.execute("""
            SELECT id, name
            FROM routes
            WHERE id = ?
              AND is_active = 1
        """, (route_id,)).fetchone()

        if route is None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Selected route does not exist or is inactive."
            }), 400

        # Create the matatu and preserve legacy route_name.
        cursor = connection.execute("""
            INSERT INTO matatus (
                registration_number,
                route_name,
                route_id
            )
            VALUES (?, ?, ?)
        """, (
            registration_number,
            route["name"],
            route["id"]
        ))

        matatu_id = cursor.lastrowid

        # Permanently reserve the registration number.
        connection.execute("""
            INSERT INTO matatu_registration_registry (
                normalized_registration_number,
                registration_number,
                original_matatu_id
            )
            VALUES (?, ?, ?)
        """, (
            normalized_registration,
            registration_number,
            matatu_id
        ))

        # Create the initial registration-history entry using the
        # exact timestamp recorded in the permanent registration registry.
        history_cursor = connection.execute("""
            INSERT INTO matatu_registration_history (
                matatu_id,
                registration_number,
                normalized_registration_number,
                effective_start
            )
            SELECT ?, ?, ?, registered_at
            FROM matatu_registration_registry
            WHERE normalized_registration_number = ?
        """, (
            matatu_id,
            registration_number,
            normalized_registration,
            normalized_registration
        ))

        if history_cursor.rowcount != 1:
            raise sqlite3.IntegrityError(
                "Initial registration history could not be created."
            )

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Matatu registered successfully.",
            "matatu": {
                "id": matatu_id,
                "registration_number": registration_number,
                "route_id": route["id"],
                "route_name": route["name"],
                "is_archived": False,
                "archived_at": None
            }
        }), 201

    except sqlite3.IntegrityError:
        connection.rollback()

        # A genuine registration conflict returns 409.
        existing_registration = connection.execute("""
            SELECT id
            FROM matatu_registration_registry
            WHERE normalized_registration_number = ?
        """, (normalized_registration,)).fetchone()

        if existing_registration:
            return jsonify({
                "success": False,
                "message": "This registration number has already been used."
            }), 409

        # Unexpected integrity failures return 500.
        app.logger.exception(
            "Database constraint prevented matatu registration."
        )

        return jsonify({
            "success": False,
            "message": "Unable to register matatu."
        }), 500

    except sqlite3.Error:
        connection.rollback()

        app.logger.exception("Failed to register matatu.")

        return jsonify({
            "success": False,
            "message": "Unable to register matatu."
        }), 500

    finally:
        connection.close()




@app.route("/api/admin/matatus/<int:matatu_id>", methods=["PUT"])
@admin_required
@csrf_required
def update_admin_matatu(matatu_id):
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "success": False,
            "message": "A valid JSON request is required."
        }), 400

    allowed_fields = {"registration_number", "route_id"}

    if not data or not set(data).issubset(allowed_fields):
        return jsonify({
            "success": False,
            "message": "Provide at least one valid editable field."
        }), 400

    registration_number = None
    normalized_registration = None

    if "registration_number" in data:
        registration_number = data["registration_number"]

        if not isinstance(registration_number, str):
            return jsonify({
                "success": False,
                "message": "Registration number must be text."
            }), 400

        registration_number = registration_number.strip()

        if not registration_number:
            return jsonify({
                "success": False,
                "message": "Registration number cannot be empty."
            }), 400

        normalized_registration = registration_number.upper()

    route_id = data.get("route_id")

    if "route_id" in data and (
        isinstance(route_id, bool)
        or not isinstance(route_id, int)
        or route_id <= 0
    ):
        return jsonify({
            "success": False,
            "message": "A valid route ID is required."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        matatu = connection.execute("""
            SELECT
                id,
                registration_number,
                route_id,
                route_name,
                is_archived,
                archived_at
            FROM matatus
            WHERE id = ?
        """, (matatu_id,)).fetchone()

        if matatu is None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Matatu not found."
            }), 404

        if matatu["is_archived"]:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Archived matatus cannot be edited."
            }), 409

        final_registration = matatu["registration_number"]
        registration_changed = False

        if normalized_registration is not None:
            current_normalized = matatu["registration_number"].strip().upper()

            if normalized_registration != current_normalized:
                existing_registration = connection.execute("""
                    SELECT id
                    FROM matatu_registration_registry
                    WHERE normalized_registration_number = ?
                """, (normalized_registration,)).fetchone()

                if existing_registration:
                    connection.rollback()

                    return jsonify({
                        "success": False,
                        "message": (
                            "This registration number has already been used."
                        )
                    }), 409

                registration_changed = True
                final_registration = registration_number

        final_route_id = matatu["route_id"]
        final_route_name = matatu["route_name"]

        if "route_id" in data:
            route = connection.execute("""
                SELECT id, name
                FROM routes
                WHERE id = ?
                  AND is_active = 1
            """, (route_id,)).fetchone()

            if route is None:
                connection.rollback()

                return jsonify({
                    "success": False,
                    "message": (
                        "Selected route does not exist or is inactive."
                    )
                }), 400

            final_route_id = route["id"]
            final_route_name = route["name"]

        if registration_changed:
            # Close the current registration-history interval.
            history_update = connection.execute("""
                UPDATE matatu_registration_history
                SET effective_end = CURRENT_TIMESTAMP
                WHERE matatu_id = ?
                  AND effective_end IS NULL
            """, (matatu_id,))

            if history_update.rowcount != 1:
                raise sqlite3.IntegrityError(
                    "Expected exactly one current registration-history entry."
                )

            # Permanently reserve the new registration number.
            registry_cursor = connection.execute("""
                INSERT INTO matatu_registration_registry (
                    normalized_registration_number,
                    registration_number,
                    original_matatu_id
                )
                VALUES (?, ?, ?)
            """, (
                normalized_registration,
                final_registration,
                matatu_id
            ))

            if registry_cursor.rowcount != 1:
                raise sqlite3.IntegrityError(
                    "New registration reservation could not be created."
                )

            # Start the new history interval using the registry timestamp.
            history_cursor = connection.execute("""
                INSERT INTO matatu_registration_history (
                    matatu_id,
                    registration_number,
                    normalized_registration_number,
                    effective_start
                )
                SELECT ?, ?, ?, registered_at
                FROM matatu_registration_registry
                WHERE normalized_registration_number = ?
                  AND original_matatu_id = ?
                  AND permanently_deleted_at IS NULL
            """, (
                matatu_id,
                final_registration,
                normalized_registration,
                normalized_registration,
                matatu_id
            ))

            if history_cursor.rowcount != 1:
                raise sqlite3.IntegrityError(
                    "New registration history could not be created."
                )

        # Update the Matatu while keeping legacy route_name synchronized.
        connection.execute("""
            UPDATE matatus
            SET registration_number = ?,
                route_id = ?,
                route_name = ?
            WHERE id = ?
        """, (
            final_registration,
            final_route_id,
            final_route_name,
            matatu_id
        ))

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Matatu updated successfully.",
            "matatu": {
                "id": matatu_id,
                "registration_number": final_registration,
                "route_id": final_route_id,
                "route_name": final_route_name,
                "is_archived": False,
                "archived_at": matatu["archived_at"]
            }
        }), 200

    except sqlite3.IntegrityError:
        connection.rollback()

        app.logger.exception(
            "Database constraint prevented matatu update."
        )

        return jsonify({
            "success": False,
            "message": "Unable to update matatu."
        }), 500

    except sqlite3.Error:
        connection.rollback()

        app.logger.exception("Failed to update matatu.")

        return jsonify({
            "success": False,
            "message": "Unable to update matatu."
        }), 500

    finally:
        connection.close()



@app.route(
    "/api/admin/matatus/<int:matatu_id>/archive",
    methods=["POST"]
)
@admin_required
@csrf_required
def archive_admin_matatu(matatu_id):
    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        matatu = connection.execute("""
            SELECT id, registration_number, route_id, route_name,
                   is_archived, archived_at
            FROM matatus
            WHERE id = ?
        """, (matatu_id,)).fetchone()

        if matatu is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Matatu not found."
            }), 404

        if matatu["is_archived"]:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Matatu is already archived."
            }), 409

        # End active conductor assignments in the same transaction.
        connection.execute("""
            UPDATE matatu_assignments
            SET ended_at = CURRENT_TIMESTAMP
            WHERE matatu_id = ?
              AND ended_at IS NULL
        """, (matatu_id,))

        connection.execute("""
            UPDATE matatus
            SET is_archived = 1,
                archived_at = CURRENT_TIMESTAMP
            WHERE id = ?
              AND is_archived = 0
        """, (matatu_id,))

        archived_matatu = connection.execute("""
            SELECT id, registration_number, route_id, route_name,
                   is_archived, archived_at
            FROM matatus
            WHERE id = ?
        """, (matatu_id,)).fetchone()

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Matatu archived successfully.",
            "matatu": {
                "id": archived_matatu["id"],
                "registration_number": archived_matatu["registration_number"],
                "route_id": archived_matatu["route_id"],
                "route_name": archived_matatu["route_name"],
                "is_archived": bool(archived_matatu["is_archived"]),
                "archived_at": archived_matatu["archived_at"]
            }
        }), 200

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to archive Matatu %s.", matatu_id
        )
        return jsonify({
            "success": False,
            "message": "Unable to archive Matatu."
        }), 500

    finally:
        connection.close()


@app.route(
    "/api/admin/matatus/<int:matatu_id>/restore",
    methods=["POST"]
)
@admin_required
@csrf_required
def restore_admin_matatu(matatu_id):
    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        matatu = connection.execute("""
            SELECT id, registration_number, route_id, route_name,
                   is_archived, archived_at
            FROM matatus
            WHERE id = ?
        """, (matatu_id,)).fetchone()

        if matatu is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Matatu not found."
            }), 404

        if not matatu["is_archived"]:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Matatu is not archived."
            }), 409

        route = connection.execute("""
            SELECT id, is_active
            FROM routes
            WHERE id = ?
        """, (matatu["route_id"],)).fetchone()

        if route is None or route["is_active"] != 1:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": (
                    "The matatu cannot be restored because its "
                    "assigned route is inactive or unavailable."
                )
            }), 409

        connection.execute("""
            UPDATE matatus
            SET is_archived = 0,
                archived_at = NULL
            WHERE id = ?
              AND is_archived = 1
        """, (matatu_id,))

        restored_matatu = connection.execute("""
            SELECT id, registration_number, route_id, route_name,
                   is_archived, archived_at
            FROM matatus
            WHERE id = ?
        """, (matatu_id,)).fetchone()

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Matatu restored successfully.",
            "matatu": {
                "id": restored_matatu["id"],
                "registration_number": restored_matatu["registration_number"],
                "route_id": restored_matatu["route_id"],
                "route_name": restored_matatu["route_name"],
                "is_archived": bool(restored_matatu["is_archived"]),
                "archived_at": restored_matatu["archived_at"]
            }
        }), 200

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to restore Matatu %s.", matatu_id
        )
        return jsonify({
            "success": False,
            "message": "Unable to restore Matatu."
        }), 500

    finally:
        connection.close()


@app.route(
    "/api/admin/matatus/<int:matatu_id>",
    methods=["DELETE"]
)
@admin_required
@csrf_required
def permanently_delete_admin_matatu(matatu_id):
    data = request.get_json(silent=True)

    if not isinstance(data, dict) or data.get("confirm") is not True:
        return jsonify({
            "success": False,
            "message": "Explicit confirmation is required."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        matatu = connection.execute("""
            SELECT id, registration_number, is_archived
            FROM matatus
            WHERE id = ?
        """, (matatu_id,)).fetchone()

        if matatu is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Matatu not found."
            }), 404

        if not matatu["is_archived"]:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Only archived Matatus can be permanently deleted."
            }), 409

        registration_number = matatu["registration_number"]

        # Capture journey and passenger identities before deleting journeys.
        journeys = connection.execute("""
            SELECT id, passenger_id
            FROM passenger_destinations
            WHERE matatu_id = ?
        """, (matatu_id,)).fetchall()

        journey_ids = [row["id"] for row in journeys]
        passenger_ids = sorted({
            row["passenger_id"]
            for row in journeys
            if row["passenger_id"] is not None
        })

        # Temporary tables avoid SQLite parameter-count limits.
        connection.execute("""
            CREATE TEMP TABLE target_matatu_journeys (
                id INTEGER PRIMARY KEY
            )
        """)

        connection.execute("""
            CREATE TEMP TABLE target_matatu_passengers (
                id INTEGER PRIMARY KEY
            )
        """)

        connection.executemany(
            "INSERT OR IGNORE INTO target_matatu_journeys (id) VALUES (?)",
            [(journey_id,) for journey_id in journey_ids]
        )

        connection.executemany(
            "INSERT OR IGNORE INTO target_matatu_passengers (id) VALUES (?)",
            [(passenger_id,) for passenger_id in passenger_ids]
        )

        # Preserve payment history without passenger or conductor identifiers.
        connection.execute("""
            INSERT INTO matatu_payment_audit_archive (
                registration_number,
                source_record_id,
                amount,
                status,
                created_at,
                paid_at,
                confirmed_at,
                conductor_attribution_present
            )
            SELECT
                ?,
                pb.id,
                pb.amount,
                pb.status,
                pb.created_at,
                pb.paid_at,
                pb.confirmed_at,
                CASE
                    WHEN pb.paid_by_conductor_id IS NOT NULL THEN 1
                    ELSE 0
                END
            FROM passenger_balances AS pb
            WHERE pb.matatu_id = ?
               OR pb.passenger_destination_id IN (
                    SELECT id FROM target_matatu_journeys
               )
        """, (registration_number, matatu_id))

        # Preserve emergency history without private identifiers or messages.
        connection.execute("""
            INSERT INTO matatu_emergency_audit_archive (
                registration_number,
                source_record_id,
                alert_type,
                status,
                created_at,
                acknowledged_at,
                conductor_attribution_present
            )
            SELECT
                ?,
                ea.id,
                ea.alert_type,
                ea.status,
                ea.created_at,
                ea.acknowledged_at,
                CASE
                    WHEN ea.acknowledged_by_conductor_id IS NOT NULL THEN 1
                    ELSE 0
                END
            FROM emergency_alerts AS ea
            WHERE ea.matatu_id = ?
               OR ea.passenger_destination_id IN (
                    SELECT id FROM target_matatu_journeys
               )
        """, (registration_number, matatu_id))

        # Remove notifications before their associated operational records.
        connection.execute("""
            DELETE FROM passenger_notifications
            WHERE matatu_id = ?
               OR passenger_destination_id IN (
                    SELECT id FROM target_matatu_journeys
               )
        """, (matatu_id,))

        # Remove requests before deleting their referenced journeys.
        connection.execute("""
            DELETE FROM destination_change_requests
            WHERE matatu_id = ?
               OR passenger_destination_id IN (
                    SELECT id FROM target_matatu_journeys
               )
        """, (matatu_id,))

        connection.execute("""
            DELETE FROM emergency_alerts
            WHERE matatu_id = ?
               OR passenger_destination_id IN (
                    SELECT id FROM target_matatu_journeys
               )
        """, (matatu_id,))

        connection.execute("""
            DELETE FROM passenger_balances
            WHERE matatu_id = ?
               OR passenger_destination_id IN (
                    SELECT id FROM target_matatu_journeys
               )
        """, (matatu_id,))

        assignment_count = connection.execute("""
            SELECT COUNT(*)
            FROM matatu_assignments
            WHERE matatu_id = ?
        """, (matatu_id,)).fetchone()[0]

        archive_cursor = connection.execute("""
            INSERT INTO matatu_assignment_audit_archive (
                source_assignment_id,
                conductor_id,
                conductor_name,
                registration_number,
                assigned_at,
                ended_at
            )
            SELECT
                ma.id,
                ma.conductor_id,
                c.full_name,
                ?,
                ma.assigned_at,
                ma.ended_at
            FROM matatu_assignments AS ma
            JOIN conductors AS c
                ON c.id = ma.conductor_id
            WHERE ma.matatu_id = ?
        """, (
            matatu["registration_number"],
            matatu_id,
        ))

        if archive_cursor.rowcount != assignment_count:
            raise sqlite3.IntegrityError(
                "Not all matatu assignments could be archived."
            )

        verified_archive_count = connection.execute("""
            SELECT COUNT(*)
            FROM matatu_assignments AS ma
            JOIN conductors AS c
                ON c.id = ma.conductor_id
            JOIN matatu_assignment_audit_archive AS aa
                ON aa.source_assignment_id = ma.id
            WHERE ma.matatu_id = ?
              AND aa.conductor_id = ma.conductor_id
              AND aa.conductor_name = c.full_name
              AND aa.registration_number = ?
              AND aa.assigned_at = ma.assigned_at
              AND aa.ended_at IS ma.ended_at
        """, (
            matatu_id,
            matatu["registration_number"],
        )).fetchone()[0]

        if verified_archive_count != assignment_count:
            raise sqlite3.IntegrityError(
                "Matatu assignment archive verification failed."
            )

        connection.execute("""
            DELETE FROM matatu_assignments
            WHERE matatu_id = ?
        """, (matatu_id,))

        connection.execute("""
            DELETE FROM matatu_locations
            WHERE matatu_id = ?
        """, (matatu_id,))

        connection.execute("""
            DELETE FROM passenger_destinations
            WHERE matatu_id = ?
               OR id IN (
                    SELECT id FROM target_matatu_journeys
               )
        """, (matatu_id,))

        # Delete passenger identities only when no journeys still reference them.
        connection.execute("""
            DELETE FROM passengers
            WHERE id IN (
                SELECT id FROM target_matatu_passengers
            )
              AND NOT EXISTS (
                  SELECT 1
                  FROM passenger_destinations AS remaining
                  WHERE remaining.passenger_id = passengers.id
              )
        """)

        # Registration reservations remain permanently recorded.
        connection.execute("""
            UPDATE matatu_registration_registry
            SET permanently_deleted_at = CURRENT_TIMESTAMP
            WHERE original_matatu_id = ?
        """, (matatu_id,))

        # Registration history intentionally survives permanent deletion.
        connection.execute("""
            DELETE FROM matatus
            WHERE id = ?
        """, (matatu_id,))

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Matatu permanently deleted.",
            "matatu_id": matatu_id,
            "registration_number": registration_number
        }), 200

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception(
            "Failed to permanently delete Matatu %s.", matatu_id
        )
        return jsonify({
            "success": False,
            "message": "Unable to permanently delete Matatu."
        }), 500

    finally:
        connection.close()

@app.route("/api/admin/matatus", methods=["GET"])
@admin_required
def get_admin_matatus():
    connection = get_db_connection()

    try:
        matatus = connection.execute("""
            SELECT
                id,
                registration_number,
                route_id,
                route_name,
                is_archived,
                archived_at
            FROM matatus
            ORDER BY registration_number ASC
        """).fetchall()

        return jsonify({
            "success": True,
            "matatus": [
                {
                    "id": matatu["id"],
                    "registration_number": matatu["registration_number"],
                    "route_id": matatu["route_id"],
                    "route_name": matatu["route_name"],
                    "is_archived": matatu["is_archived"],
                    "archived_at": matatu["archived_at"]
                }
                for matatu in matatus
            ]
        }), 200

    except sqlite3.Error:
        app.logger.exception("Failed to retrieve matatus.")
        return jsonify({
            "success": False,
            "message": "Unable to retrieve matatus."
        }), 500

    finally:
        connection.close()

@app.route("/api/admin/matatus/available", methods=["GET"])
@admin_required
def get_available_matatus():
    connection = get_db_connection()

    try:
        matatus = connection.execute(
            """
            SELECT
                m.id,
                m.registration_number,
                m.route_name
            FROM matatus m
            WHERE m.is_archived = 0
            ORDER BY m.registration_number ASC
            """
        ).fetchall()

        return jsonify({
            "success": True,
            "matatus": [
                {
                    "id": matatu["id"],
                    "registration_number": matatu["registration_number"],
                    "route_name": matatu["route_name"]
                }
                for matatu in matatus
            ]
        }), 200

    except sqlite3.Error:
        app.logger.exception(
            "Failed to retrieve available matatus."
        )

        return jsonify({
            "success": False,
            "message": "Unable to retrieve available matatus."
        }), 500

    finally:
        connection.close()




@app.route("/api/admin/conductors", methods=["GET"])
@admin_required
def get_admin_conductors():
    connection = get_db_connection()

    try:
        conductors = connection.execute(
            """
            SELECT
                c.id,
                c.full_name,
                c.email,
                c.is_active,
                c.deleted_at,
                c.created_at,
                m.id AS matatu_id,
                m.registration_number,
                m.route_name
            FROM conductors c
            LEFT JOIN matatu_assignments ma
                ON c.id = ma.conductor_id
                AND ma.ended_at IS NULL
            LEFT JOIN matatus m
                ON ma.matatu_id = m.id
            ORDER BY c.created_at DESC
            """
        ).fetchall()

        return jsonify({
            "success": True,
            "conductors": [
                {
                    "id": conductor["id"],
                    "full_name": conductor["full_name"],
                    "email": conductor["email"],
                    "status": (
                        "Deleted"
                        if conductor["deleted_at"] is not None
                        else (
                            "Active"
                            if conductor["is_active"] == 1
                            else "Archived"
                        )
                    ),
                    "created_at": conductor["created_at"],
                    "matatu": (
                        {
                            "id": conductor["matatu_id"],
                            "registration_number": conductor["registration_number"],
                            "route_name": conductor["route_name"]
                        }
                        if conductor["matatu_id"] is not None
                        else None
                    )
                }
                for conductor in conductors
            ]
        }), 200

    except sqlite3.Error:
        app.logger.exception("Failed to retrieve conductors.")

        return jsonify({
            "success": False,
            "message": "Unable to retrieve conductors."
        }), 500

    finally:
        connection.close()



@app.route("/api/admin/conductors", methods=["POST"])
@admin_required
@csrf_required
def create_conductor():
    full_name = request.form.get("full_name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    matatu_id = request.form.get("matatu_id", "").strip()
    passport_photo = request.files.get("passport_photo")

    # Validate required fields.
    if not all([full_name, email, password, matatu_id, passport_photo]):
        return jsonify({
            "success": False,
            "message": "All fields, including the passport photo, are required."
        }), 400

    if len(full_name) < 3 or len(full_name) > 100:
        return jsonify({
        "success": False,
        "message": "Full name must be between 3 and 100 characters."
    }), 400

    if not re.fullmatch(
        r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+",
        email
        ):
        return jsonify({
        "success": False,
        "message": "Enter a valid email address."
    }), 400

    if len(password) < 8 or len(password) > 128:
        return jsonify({
        "success": False,
        "message": "Password must be between 8 and 128 characters."
    }), 400
    try:
        matatu_id = int(matatu_id)

        if matatu_id <= 0:
            raise ValueError

    except ValueError:
        return jsonify({
            "success": False,
            "message": "Invalid matatu selection."
        }), 400

        # Validate and process the uploaded image.
    try:
        passport_photo.stream.seek(0)

        # Check the actual image format and dimensions.
        with warnings.catch_warnings():
            warnings.simplefilter(
                "error",
                Image.DecompressionBombWarning
            )

            with Image.open(passport_photo.stream) as uploaded_image:
                if uploaded_image.format not in ("JPEG", "PNG"):
                    return jsonify({
                        "success": False,
                        "message": "Only JPEG and PNG images are accepted."
                    }), 400

                if (
                    uploaded_image.width < 200
                    or uploaded_image.height < 200
                ):
                    return jsonify({
                        "success": False,
                        "message": "The passport photo must be at least 200 x 200 pixels."
                    }), 400

                if (
                    uploaded_image.width > 6000
                    or uploaded_image.height > 6000
                ):
                    return jsonify({
                        "success": False,
                        "message": "The passport photo dimensions are too large."
                    }), 400

                # Verify that the image data is valid.
                uploaded_image.verify()

        # Reopen the image after verification.
        passport_photo.stream.seek(0)

        with warnings.catch_warnings():
            warnings.simplefilter(
                "error",
                Image.DecompressionBombWarning
            )

            with Image.open(passport_photo.stream) as uploaded_image:
                processed_image = uploaded_image.convert("RGB")
                processed_image.thumbnail((1200, 1200))

    except (
        UnidentifiedImageError,
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
        OSError,
        ValueError
    ):
        return jsonify({
            "success": False,
            "message": "The uploaded passport photo is invalid or too large."
        }), 400

    # Generate a unique filename.
    photo_filename = f"{uuid.uuid4().hex}.jpg"

    photo_path = os.path.join(
        CONDUCTOR_UPLOAD_FOLDER,
        photo_filename
    )

    relative_photo_path = os.path.join(
        "conductor_uploads",
        photo_filename
    ).replace("\\", "/")

    connection = get_db_connection()

    try:
        # Save the processed image.
        processed_image.save(
            photo_path,
            format="JPEG",
            quality=90,
            optimize=True
        )

        # Begin an atomic database operation.
        connection.execute("BEGIN IMMEDIATE")

        # Confirm the selected matatu exists and is not archived.
        matatu = connection.execute(
            """
            SELECT id
            FROM matatus
            WHERE id = ?
              AND is_archived = 0
            """,
            (matatu_id,)
        ).fetchone()

        if matatu is None:
            connection.rollback()
            os.remove(photo_path)

            return jsonify({
                "success": False,
                "message": "Selected matatu does not exist or is archived."
            }), 404

        # Create the conductor account.
        password_hash = generate_password_hash(password)

        cursor = connection.execute(
            """
            INSERT INTO conductors (
                full_name,
                email,
                password_hash,
                passport_photo
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                full_name,
                email,
                password_hash,
                relative_photo_path
            )
        )

        conductor_id = cursor.lastrowid

        # Assign the selected matatu.
        connection.execute(
            """
            INSERT INTO matatu_assignments (
                conductor_id,
                matatu_id
            )
            VALUES (?, ?)
            """,
            (conductor_id, matatu_id)
        )

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Conductor account created and matatu assigned successfully.",
            "conductor": {
                "id": conductor_id,
                "full_name": full_name,
                "email": email,
                "matatu_id": matatu_id,
                "passport_photo_url": url_for("get_passenger_conductor_photo")
            }
        }), 201

    except sqlite3.IntegrityError:
        connection.rollback()

        if os.path.exists(photo_path):
            os.remove(photo_path)

        return jsonify({
            "success": False,
            "message": "A conductor with this email already exists, or the conductor already has an active matatu assignment."
        }), 409

    except Exception:
        connection.rollback()

        if os.path.exists(photo_path):
            os.remove(photo_path)

        raise

    finally:
        connection.close()




@app.route("/api/admin/conductors/<int:conductor_id>", methods=["PUT"])
@admin_required
@csrf_required
def update_conductor(conductor_id):
    full_name = request.form.get("full_name", "").strip()
    email = request.form.get("email", "").strip().lower()
    passport_photo = request.files.get("passport_photo")

    # Validate profile details.
    if not full_name or not email:
        return jsonify({
            "success": False,
            "message": "Full name and email are required."
        }), 400

    if len(full_name) < 3 or len(full_name) > 100:
        return jsonify({
            "success": False,
            "message": "Full name must be between 3 and 100 characters."
        }), 400

    if not re.fullmatch(
        r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+",
        email
    ):
        return jsonify({
            "success": False,
            "message": "Enter a valid email address."
        }), 400

    # Process a replacement photograph only when supplied.
    processed_image = None

    if passport_photo and passport_photo.filename:
        try:
            passport_photo.stream.seek(0)

            with warnings.catch_warnings():
                warnings.simplefilter(
                    "error",
                    Image.DecompressionBombWarning
                )

                with Image.open(passport_photo.stream) as uploaded_image:
                    if uploaded_image.format not in ("JPEG", "PNG"):
                        return jsonify({
                            "success": False,
                            "message": "Only JPEG and PNG images are accepted."
                        }), 400

                    if (
                        uploaded_image.width < 200
                        or uploaded_image.height < 200
                    ):
                        return jsonify({
                            "success": False,
                            "message": "The passport photo must be at least 200 x 200 pixels."
                        }), 400

                    if (
                        uploaded_image.width > 6000
                        or uploaded_image.height > 6000
                    ):
                        return jsonify({
                            "success": False,
                            "message": "The passport photo dimensions are too large."
                        }), 400

                    uploaded_image.verify()

            passport_photo.stream.seek(0)

            with warnings.catch_warnings():
                warnings.simplefilter(
                    "error",
                    Image.DecompressionBombWarning
                )

                with Image.open(passport_photo.stream) as uploaded_image:
                    processed_image = uploaded_image.convert("RGB")
                    processed_image.thumbnail((1200, 1200))

        except (
            UnidentifiedImageError,
            Image.DecompressionBombWarning,
            Image.DecompressionBombError,
            OSError,
            ValueError
        ):
            return jsonify({
                "success": False,
                "message": "The uploaded passport photo is invalid or too large."
            }), 400

    # Prepare a replacement photograph if one was supplied.
    new_photo_path = None
    relative_photo_path = None

    if processed_image is not None:
        photo_filename = f"{uuid.uuid4().hex}.jpg"

        new_photo_path = os.path.join(
            CONDUCTOR_UPLOAD_FOLDER,
            photo_filename
        )

        relative_photo_path = os.path.join(
            "conductor_uploads",
            photo_filename
        ).replace("\\", "/")

    # Safely remove a staged replacement photograph if the update fails.
    def cleanup_new_photo():
        if new_photo_path and os.path.isfile(new_photo_path):
            try:
                os.remove(new_photo_path)
            except OSError:
                app.logger.warning(
                    "Could not remove staged conductor photograph."
                )

    connection = get_db_connection()

    try:
        # Save the replacement photograph before updating the record.
        if processed_image is not None:
            processed_image.save(
                new_photo_path,
                format="JPEG",
                quality=90,
                optimize=True
            )

        connection.execute("BEGIN IMMEDIATE")

        conductor = connection.execute(
            """
            SELECT
                id,
                passport_photo,
                is_active,
                deleted_at
            FROM conductors
            WHERE id = ?
            """,
            (conductor_id,)
        ).fetchone()

        if conductor is None:
            connection.rollback()
            cleanup_new_photo()

            return jsonify({
                "success": False,
                "message": "Conductor account not found."
            }), 404

        # Permanently deleted accounts cannot be edited.
        if conductor["deleted_at"] is not None:
            connection.rollback()
            cleanup_new_photo()

            return jsonify({
                "success": False,
                "message": "Permanently deleted conductor accounts cannot be edited."
            }), 409

        # Archived accounts must be restored before editing.
        if conductor["is_active"] != 1:
            connection.rollback()
            cleanup_new_photo()

            return jsonify({
                "success": False,
                "message": "Archived conductor accounts cannot be edited. Restore the account first."
            }), 409

        old_photo = conductor["passport_photo"]

        if relative_photo_path is not None:
            connection.execute(
                """
                UPDATE conductors
                SET full_name = ?,
                    email = ?,
                    passport_photo = ?
                WHERE id = ?
                """,
                (
                    full_name,
                    email,
                    relative_photo_path,
                    conductor_id
                )
            )
        else:
            connection.execute(
                """
                UPDATE conductors
                SET full_name = ?,
                    email = ?
                WHERE id = ?
                """,
                (
                    full_name,
                    email,
                    conductor_id
                )
            )

        connection.commit()

        # Delete the previous photograph only after the update succeeds.
        if relative_photo_path is not None and old_photo:
            old_photo_normalized = old_photo.replace("\\", "/")
            old_filename = os.path.basename(old_photo_normalized)

            expected_old_path = f"conductor_uploads/{old_filename}"

            if (
                old_photo_normalized == expected_old_path
                and re.fullmatch(r"[0-9a-f]{32}\.jpg", old_filename)
            ):
                upload_root = os.path.realpath(CONDUCTOR_UPLOAD_FOLDER)

                previous_photo_path = os.path.realpath(
                    os.path.join(upload_root, old_filename)
                )

                if (
                    os.path.dirname(previous_photo_path) == upload_root
                    and os.path.isfile(previous_photo_path)
                ):
                    try:
                        os.remove(previous_photo_path)
                    except OSError:
                        app.logger.warning(
                            "Could not remove previous conductor photograph."
                        )

        return jsonify({
            "success": True,
            "message": "Conductor account updated successfully.",
            "conductor": {
                "id": conductor_id,
                "full_name": full_name,
                "email": email
            }
        }), 200

    except sqlite3.IntegrityError:
        connection.rollback()
        cleanup_new_photo()

        return jsonify({
            "success": False,
            "message": "That email address is already registered."
        }), 409

    except Exception:
        connection.rollback()
        cleanup_new_photo()

        app.logger.exception(
            "Failed to update conductor account."
        )

        return jsonify({
            "success": False,
            "message": "Unable to update conductor account."
        }), 500

    finally:
        connection.close()


@app.route(
    "/api/admin/conductors/<int:conductor_id>/archive",
    methods=["POST"]
)
@admin_required
@csrf_required
def archive_conductor(conductor_id):
    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        conductor = connection.execute(
            """
            SELECT id, is_active
            FROM conductors
            WHERE id = ?
            """,
            (conductor_id,)
        ).fetchone()

        if conductor is None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Conductor account not found."
            }), 404

        if conductor["is_active"] == 0:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "This conductor account is already archived."
            }), 409

        # End the conductor's active matatu assignment.
        connection.execute(
            """
            UPDATE matatu_assignments
            SET ended_at = CURRENT_TIMESTAMP
            WHERE conductor_id = ?
              AND ended_at IS NULL
            """,
            (conductor_id,)
        )

        # Deactivate the conductor account.
        connection.execute(
            """
            UPDATE conductors
            SET is_active = 0
            WHERE id = ?
            """,
            (conductor_id,)
        )

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Conductor account archived successfully.",
            "conductor_id": conductor_id
        }), 200

    except sqlite3.Error:
        connection.rollback()

        app.logger.exception(
            "Failed to archive conductor account %s.",
            conductor_id
        )

        return jsonify({
            "success": False,
            "message": "Unable to archive conductor account."
        }), 500

    finally:
        connection.close()


@app.route(
    "/api/admin/conductors/<int:conductor_id>",
    methods=["DELETE"]
)
@admin_required
@csrf_required
def delete_conductor(conductor_id):
    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        conductor = connection.execute(
            """
            SELECT
                id,
                full_name,
                is_active,
                deleted_at,
                passport_photo
            FROM conductors
            WHERE id = ?
            """,
            (conductor_id,)
        ).fetchone()

        if conductor is None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Conductor account not found."
            }), 404

        # Prevent deleting an account more than once.
        if conductor["deleted_at"] is not None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "This conductor account has already been permanently deleted."
            }), 409

        # Only archived conductors can be permanently deleted.
        if conductor["is_active"] != 0:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Only archived conductor accounts can be permanently deleted. Archive this account first."
            }), 409

        old_photo = conductor["passport_photo"]

        # Generate an unusable replacement password hash.
        replacement_password_hash = generate_password_hash(
            secrets.token_urlsafe(48)
        )

        # End any lingering active assignment defensively.
        connection.execute(
            """
            UPDATE matatu_assignments
            SET ended_at = CURRENT_TIMESTAMP
            WHERE conductor_id = ?
              AND ended_at IS NULL
            """,
            (conductor_id,)
        )

        # Anonymise the conductor while retaining the historical record.
        connection.execute(
            """
            UPDATE conductors
            SET
                full_name = ?,
                email = ?,
                password_hash = ?,
                is_active = 0,
                deleted_at = CURRENT_TIMESTAMP,
                passport_photo = NULL
            WHERE id = ?
            """,
            (
                f"Deleted Conductor #{conductor_id}",
                f"deleted-conductor-{conductor_id}@invalid.invalid",
                replacement_password_hash,
                conductor_id
            )
        )

        connection.commit()

        # Remove the old private photograph only after the database
        # transaction has committed successfully.
        if old_photo:
            old_photo_normalized = old_photo.replace("\\", "/")
            old_filename = os.path.basename(old_photo_normalized)

            expected_old_path = f"conductor_uploads/{old_filename}"

            if (
                old_photo_normalized == expected_old_path
                and re.fullmatch(r"[0-9a-f]{32}\.jpg", old_filename)
            ):
                upload_root = os.path.realpath(
                    CONDUCTOR_UPLOAD_FOLDER
                )

                previous_photo_path = os.path.realpath(
                    os.path.join(upload_root, old_filename)
                )

                if (
                    os.path.dirname(previous_photo_path) == upload_root
                    and os.path.isfile(previous_photo_path)
                ):
                    try:
                        os.remove(previous_photo_path)
                    except OSError:
                        app.logger.warning(
                            "Could not remove photograph for deleted conductor %s.",
                            conductor_id
                        )

        return jsonify({
            "success": True,
            "message": (
                "Conductor account permanently deleted. "
                "Historical records have been preserved."
            ),
            "conductor_id": conductor_id,
            "status": "Deleted"
        }), 200

    except sqlite3.Error:
        connection.rollback()

        app.logger.exception(
            "Failed to permanently delete conductor account %s.",
            conductor_id
        )

        return jsonify({
            "success": False,
            "message": "Unable to permanently delete conductor account."
        }), 500

    finally:
        connection.close()


@app.route(
    "/api/admin/conductors/<int:conductor_id>/restore",
    methods=["POST"]
)
@admin_required
@csrf_required
def restore_conductor(conductor_id):
    data = request.get_json(silent=True) or {}
    matatu_id = data.get("matatu_id")

    if (
        not isinstance(matatu_id, int)
        or isinstance(matatu_id, bool)
        or matatu_id <= 0
    ):
        return jsonify({
            "success": False,
            "message": "A valid matatu ID is required."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        conductor = connection.execute(
            """
            SELECT id, full_name, is_active, deleted_at
            FROM conductors
            WHERE id = ?
            """,
            (conductor_id,)
        ).fetchone()

        if conductor is None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Conductor account not found."
            }), 404

        # Permanently deleted accounts cannot be restored.
        if conductor["deleted_at"] is not None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Permanently deleted conductor accounts cannot be restored."
            }), 409

        if conductor["is_active"] == 1:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "This conductor account is already active."
            }), 409

        # Check that the conductor has no existing active assignment.
        existing_conductor_assignment = connection.execute(
            """
            SELECT id
            FROM matatu_assignments
            WHERE conductor_id = ?
              AND ended_at IS NULL
            """,
            (conductor_id,)
        ).fetchone()

        if existing_conductor_assignment is not None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "This conductor already has an active matatu assignment."
            }), 409

        matatu = connection.execute(
            """
            SELECT id, registration_number, route_name
            FROM matatus
            WHERE id = ?
            """,
            (matatu_id,)
        ).fetchone()

        if matatu is None:
            connection.rollback()

            return jsonify({
                "success": False,
                "message": "Selected matatu not found."
            }), 404



        # Reactivate the conductor.
        connection.execute(
            """
            UPDATE conductors
            SET is_active = 1
            WHERE id = ?
            """,
            (conductor_id,)
        )

        # Create a new assignment; preserve all previous assignment history.
        connection.execute(
            """
            INSERT INTO matatu_assignments (
                conductor_id,
                matatu_id
            )
            VALUES (?, ?)
            """,
            (conductor_id, matatu_id)
        )

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Conductor account restored successfully.",
            "conductor": {
                "id": conductor["id"],
                "full_name": conductor["full_name"],
                "status": "Active"
            },
            "matatu": {
                "id": matatu["id"],
                "registration_number": matatu["registration_number"],
                "route_name": matatu["route_name"]
            }
        }), 200

    except sqlite3.IntegrityError:
        connection.rollback()

        app.logger.exception(
            "Assignment conflict while restoring conductor %s.",
            conductor_id
        )

        return jsonify({
            "success": False,
            "message": "Could not restore conductor because of an assignment conflict."
        }), 409

    except sqlite3.Error:
        connection.rollback()

        app.logger.exception(
            "Failed to restore conductor account %s.",
            conductor_id
        )

        return jsonify({
            "success": False,
            "message": "Unable to restore conductor account."
        }), 500

    finally:
        connection.close()

@app.route("/api/passenger/conductor-photo", methods=["GET"])
def get_passenger_conductor_photo():
    connection = get_db_connection()

    try:
        journey = get_authenticated_passenger(connection)

        if journey is None:
            return jsonify({
                "success": False,
                "message": "A valid passenger access token is required."
            }), 401

        if journey["status"] != "waiting":
            return jsonify({
                "success": False,
                "message": "This passenger journey is no longer active."
            }), 403

        conductor = connection.execute(
            """
            SELECT
                c.full_name,
                c.passport_photo
            FROM matatu_assignments ma
            JOIN conductors c
                ON c.id = ma.conductor_id
            WHERE ma.matatu_id = ?
              AND ma.ended_at IS NULL
              AND c.is_active = 1
            """,
            (journey["matatu_id"],)
        ).fetchone()

        if conductor is None or not conductor["passport_photo"]:
            return jsonify({
                "success": False,
                "message": "No active conductor photo is available."
            }), 404

        photo_filename = os.path.basename(
            conductor["passport_photo"].replace("\\", "/")
        )

        if not re.fullmatch(r"[0-9a-f]{32}\.jpg", photo_filename):
            return jsonify({
                "success": False,
                "message": "The conductor photo is unavailable."
            }), 404

        photo_path = os.path.join(
            CONDUCTOR_UPLOAD_FOLDER,
            photo_filename
        )

        if not os.path.isfile(photo_path):
            return jsonify({
                "success": False,
                "message": "The conductor photo is unavailable."
            }), 404

        response = send_from_directory(
            CONDUCTOR_UPLOAD_FOLDER,
            photo_filename,
            mimetype="image/jpeg"
        )

        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"

        return response

    finally:
        connection.close()

@app.after_request
def add_cors_headers(response):
    origin = request.headers.get("Origin")

    allowed_origins = {
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    }

    if origin in allowed_origins:
        response.headers["Access-Control-Allow-Origin"] = origin

        # Allow browser requests to include Flask session cookies.
        response.headers["Access-Control-Allow-Credentials"] = "true"

        response.headers["Access-Control-Allow-Methods"] = (
            "GET, POST, OPTIONS"
        )
        response.headers["Access-Control-Allow-Headers"] = (
            "Content-Type, Authorization, X-CSRF-Token"
        )

        response.headers["Vary"] = "Origin"

    return response

def get_local_ip():

    socket_connection = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    try:
        socket_connection.connect(("8.8.8.8", 80))
        local_ip = socket_connection.getsockname()[0]

    except Exception:
        local_ip = "127.0.0.1"

    finally:
        socket_connection.close()

    return local_ip

def check_proximity_alerts(matatu_id):
    connection = get_db_connection()

    try:
        location = connection.execute(
            """
            SELECT latitude, longitude
            FROM matatu_locations
            WHERE matatu_id = ?
            """,
            (matatu_id,)
        ).fetchone()

        if location is None:
            return 0

        passengers = connection.execute(
            """
            SELECT
                pd.id AS passenger_destination_id,
                pd.passenger_token,
                s.name AS destination_name,
                s.latitude AS destination_latitude,
                s.longitude AS destination_longitude,
                pb.id AS balance_id,
                pb.status AS balance_status
            FROM passenger_destinations pd
            JOIN stages s
                ON s.id = pd.destination_stage_id
            JOIN passenger_balances pb
                ON pb.passenger_destination_id = pd.id
               AND pb.matatu_id = pd.matatu_id
            WHERE pd.matatu_id = ?
              AND pd.status = 'waiting'
              AND pb.status IN (
                  'pending',
                  'awaiting_confirmation'
              )
            """,
            (matatu_id,)
        ).fetchall()

        alerts_created = 0

        for passenger in passengers:
            # Skip destinations without coordinates.
            if (
                passenger["destination_latitude"] is None
                or passenger["destination_longitude"] is None
            ):
                continue

            distance = calculate_distance(
                location["latitude"],
                location["longitude"],
                passenger["destination_latitude"],
                passenger["destination_longitude"]
            )

            if distance > 500:
                continue

            # A recorded but unconfirmed payment needs a
            # passenger reminder, not a conductor alert.
            if passenger["balance_status"] == "awaiting_confirmation":
                existing_notification = connection.execute(
                    """
                    SELECT id
                    FROM passenger_notifications
                    WHERE balance_id = ?
                      AND notification_type = 'payment_reminder'
                    LIMIT 1
                    """,
                    (passenger["balance_id"],)
                ).fetchone()

                if existing_notification:
                    continue

                connection.execute(
                    """
                    INSERT INTO passenger_notifications (
                        matatu_id,
                        passenger_destination_id,
                        balance_id,
                        notification_type,
                        message
                    )
                    VALUES (?, ?, ?, 'payment_reminder', ?)
                    """,
                    (
                        matatu_id,
                        passenger["passenger_destination_id"],
                        passenger["balance_id"],
                        (
                            f"Passenger {passenger['passenger_token']}, "
                            f"your destination "
                            f"{passenger['destination_name']} is within "
                            f"500 metres. Please confirm receipt of "
                            f"your recorded payment."
                        )
                    )
                )

                continue

            # Pending balances retain the existing conductor
            # proximity-alert behaviour.
            existing_alert = connection.execute(
                """
                SELECT id
                FROM emergency_alerts
                WHERE passenger_destination_id = ?
                  AND alert_type = 'proximity'
                """,
                (passenger["passenger_destination_id"],)
            ).fetchone()

            if existing_alert:
                continue

            connection.execute(
                """
                INSERT INTO emergency_alerts (
                    matatu_id,
                    passenger_destination_id,
                    alert_type,
                    message
                )
                VALUES (?, ?, 'proximity', ?)
                """,
                (
                    matatu_id,
                    passenger["passenger_destination_id"],
                    (
                        f"Passenger {passenger['passenger_token']} "
                        f"has an unpaid balance and is within 500 "
                        f"metres of destination "
                        f"{passenger['destination_name']}."
                    )
                )
            )

            alerts_created += 1

        connection.commit()
        return alerts_created

    except Exception:
        connection.rollback()
        app.logger.exception(
            "Failed to check proximity alerts for matatu %s.",
            matatu_id
        )
        raise

    finally:
        connection.close()

@app.route("/")
@app.route("/admin")
@app.route("/admin/<path:frontend_path>")
@app.route("/conductor")
@app.route("/conductor/<path:frontend_path>")
@app.route("/passenger")
@app.route("/passenger/<path:frontend_path>")
@app.route("/login")
@app.route("/home")
@app.route("/admin-prototype")
def serve_react_app(frontend_path=None):
    return send_from_directory(FRONTEND_DIST, "index.html")

@app.route("/add-matatu", methods=["GET", "POST"])
def add_matatu():

    if request.method == "POST":
        registration_number = request.form["registration_number"]
        route_name = request.form["route_name"]

        connection = get_db_connection()

        connection.execute(
            """
            INSERT INTO matatus (registration_number, route_name)
            VALUES (?, ?)
            """,
            (registration_number, route_name)
        )

        connection.commit()
        connection.close()

        return redirect(url_for("matatus"))

    return render_template("add_matatu.html")

@app.route("/api/conductor/dashboard", methods=["GET"])
@app.route("/api/conductor/dashboard/<int:matatu_id>", methods=["GET"])
@conductor_required
def conductor_dashboard_api(matatu_id=None):
    if matatu_id is None:
        matatu_id = session.get("matatu_id")
    connection = get_db_connection()

    try:
        # Get the actual vehicle and route.
        matatu = connection.execute(
            """
            SELECT id, registration_number, route_name, route_id
            FROM matatus
            WHERE id = ?
            """,
            (matatu_id,)
        ).fetchone()

        if matatu is None:
            return jsonify({
                "error": "Vehicle not found."
            }), 404

        route = None
        if matatu["route_id"]:
            route = connection.execute(
                "SELECT id, name, description FROM routes WHERE id = ?",
                (matatu["route_id"],)
            ).fetchone()

        route_name = route["name"] if route else matatu["route_name"]

        # Get stages for the assigned route
        stages = connection.execute(
            """
            SELECT id, name, latitude, longitude, sequence_number
            FROM stages
            WHERE (route_id = ? OR route_name = ? OR route_name = ?)
              AND is_archived = 0
            ORDER BY sequence_number ASC
            """,
            (matatu["route_id"], matatu["route_name"], route_name),
        ).fetchall()

        # Get current vehicle location
        location = connection.execute(
            "SELECT * FROM matatu_locations WHERE matatu_id = ?",
            (matatu_id,),
        ).fetchone()

        if location is None and stages:
            first_stage = stages[0]
            now_iso = datetime.now(timezone.utc).isoformat()
            connection.execute(
                """
                INSERT OR REPLACE INTO matatu_locations
                (matatu_id, latitude, longitude, current_stage_sequence, speed, accuracy, last_updated_at, location_source)
                VALUES (?, ?, ?, ?, 20.0, 10.0, ?, 'simulation')
                """,
                (
                    matatu_id,
                    first_stage["latitude"],
                    first_stage["longitude"],
                    first_stage["sequence_number"],
                    now_iso,
                ),
            )
            connection.commit()
            location = connection.execute(
                "SELECT * FROM matatu_locations WHERE matatu_id = ?", (matatu_id,)
            ).fetchone()

        # Get actual passengers and their destinations.
        # Stage sequence determines the order, not alphabetical order.
        rows = connection.execute(
            """
            SELECT
                pd.id AS passenger_id,
                pd.passenger_token,
                pd.destination_stage_id,
                pd.status AS journey_status,
                s.name AS destination_name,
                s.sequence_number
            FROM passenger_destinations AS pd
            LEFT JOIN stages AS s
                ON s.id = pd.destination_stage_id
            WHERE pd.matatu_id = ?
            ORDER BY
                CASE WHEN s.sequence_number IS NULL THEN 1 ELSE 0 END,
                s.sequence_number ASC,
                pd.id ASC
            """,
            (matatu_id,)
        ).fetchall()

        passengers = [
            {
                "id": row["passenger_id"],
                "passenger_id": row["passenger_token"],
                "destination_stage_id": row["destination_stage_id"],
                "destination": row["destination_name"] or "Unknown destination",
                "stage_sequence": row["sequence_number"],
                "status": row["journey_status"] or "waiting"
            }
            for row in rows
        ]

        response = jsonify({
            "vehicle": {
                "id": matatu["id"],
                "registration_number": matatu["registration_number"],
                "route_name": route_name,
                "route_description": route["description"] if route else None,
            },
            "stages": [row_to_dict(s) for s in stages],
            "location": location_payload(location) if location else None,
            "passenger_count": len(passengers),
            "passengers": passengers
        })

        # Permit requests from the local React development server.
        origin = request.headers.get("Origin")
        allowed_origins = {
            "http://localhost:5173",
            "http://127.0.0.1:5173"
        }

        if origin in allowed_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Vary"] = "Origin"

        return response

    finally:
        connection.close()

# ---------------- CONDUCTOR EMERGENCY ALERT API ----------------

@app.route("/api/conductor/emergency-alerts", methods=["GET"])
@app.route("/api/conductor/emergency-alerts/<int:matatu_id>", methods=["GET"])
@conductor_required
def get_conductor_emergency_alerts(matatu_id=None):
    if matatu_id is None:
        matatu_id = session.get("matatu_id")
    connection = get_db_connection()

    try:
        matatu = connection.execute(
            "SELECT id FROM matatus WHERE id = ?",
            (matatu_id,)
        ).fetchone()

        if matatu is None:
            return jsonify({"error": "Vehicle not found."}), 404

        rows = connection.execute(
            """
            SELECT
                ea.id AS alert_id,
                ea.passenger_destination_id AS journey_id,
                pd.passenger_token AS passenger_id,
                ea.alert_type,
                ea.message,
                ea.status,
                ea.created_at,
                ea.acknowledged_at,
                ea.acknowledged_by_conductor_id,
                c.full_name AS acknowledged_by_conductor_name
            FROM emergency_alerts AS ea
            JOIN passenger_destinations AS pd
                ON pd.id = ea.passenger_destination_id
            LEFT JOIN conductors AS c
                ON c.id = ea.acknowledged_by_conductor_id
            WHERE ea.matatu_id = ?
            ORDER BY
                CASE WHEN ea.status = 'active' THEN 0 ELSE 1 END,
                ea.created_at DESC,
                ea.id DESC
            """,
            (matatu_id,)
        ).fetchall()

        alerts = [dict(row) for row in rows]

        active_alerts = [
            alert for alert in alerts
            if alert["status"] == "active"
        ]

        history = [
            alert for alert in alerts
            if alert["status"] == "acknowledged"
        ]

        return jsonify({
            "unresolved_count": len(active_alerts),
            "active_alerts": active_alerts,
            "history": history
        }), 200

    except Exception:
        app.logger.exception(
            "Failed to retrieve conductor emergency alerts."
        )
        return jsonify({
            "error": "Could not retrieve emergency alerts."
        }), 500

    finally:
        connection.close()

# ---------------- END CONDUCTOR EMERGENCY ALERT API ----------------

@app.route(
    "/api/conductor/emergency-alerts/<int:alert_id>/acknowledge",
    methods=["POST"]
)
@conductor_required
@csrf_required
def acknowledge_emergency_alert(alert_id):
    matatu_id = session["matatu_id"]
    conductor_id = session["user_id"]

    try:
        matatu_id = int(matatu_id)
        conductor_id = int(conductor_id)
    except (TypeError, ValueError):
        return jsonify({
            "error": "Valid vehicle and conductor IDs are required."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        alert = connection.execute(
            """
            SELECT id, status
            FROM emergency_alerts
            WHERE id = ? AND matatu_id = ?
            """,
            (alert_id, matatu_id)
        ).fetchone()

        if alert is None:
            connection.rollback()
            return jsonify({
                "error": "Alert not found for this vehicle."
            }), 404

        if alert["status"] != "active":
            connection.rollback()
            return jsonify({
                "error": "This alert has already been acknowledged."
            }), 409

        cursor = connection.execute(
            """
            UPDATE emergency_alerts
            SET status = 'acknowledged',
                acknowledged_at = CURRENT_TIMESTAMP,
                acknowledged_by_conductor_id = ?
            WHERE id = ?
              AND matatu_id = ?
              AND status = 'active'
            """,
            (conductor_id, alert_id, matatu_id)
        )

        if cursor.rowcount != 1:
            connection.rollback()
            return jsonify({
                "error": "Acknowledgement failed. Please refresh and retry."
            }), 409

        connection.commit()

        return jsonify({
            "message": "Alert acknowledged. It remains available in history.",
            "alert_id": alert_id,
            "status": "acknowledged",
            "acknowledged_by_conductor_id": conductor_id,
            "balance_changed": False,
            "issue_resolved": False
        }), 200

    except Exception:
        connection.rollback()
        app.logger.exception("Failed to acknowledge emergency alert.")
        return jsonify({
            "error": "Could not acknowledge the emergency alert."
        }), 500

    finally:
        connection.close()

# ---------------- PASSENGER EMERGENCY ISSUE API ----------------

@app.route(
    "/api/passenger/journeys/<int:journey_id>/emergency-issues",
    methods=["POST"]
)
def create_passenger_emergency_issue(journey_id):
    data = request.get_json(silent=True) or {}

    issue_description = data.get("issue_description")

    if (
        not isinstance(issue_description, str)
        or not issue_description.strip()
    ):
        return jsonify({
            "error": "Please provide a description of the issue."
        }), 400

    issue_description = issue_description.strip()

    if len(issue_description) > 1000:
        return jsonify({
            "error": "The issue description must not exceed 1000 characters."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        # Authenticate passenger using their access token.
        journey = get_authenticated_passenger(connection)

        if journey is None or journey["id"] != journey_id:
            connection.rollback()
            return jsonify({
                "error": "Invalid passenger authentication or journey."
            }), 401

        # Only active passenger journeys can submit issues.
        if journey["status"] != "waiting":
            connection.rollback()
            return jsonify({
                "error": "This journey is no longer active."
            }), 403

        # Check for an existing proximity alert.
        proximity_alert = connection.execute(
            """
            SELECT id
            FROM emergency_alerts
            WHERE passenger_destination_id = ?
              AND alert_type = 'proximity'
            LIMIT 1
            """,
            (journey_id,)
        ).fetchone()

        if proximity_alert:
            connection.rollback()
            return jsonify({
                "error": (
                    "A proximity alert has already been raised "
                    "for this journey."
                ),
                "existing_alert_id": proximity_alert["id"]
            }), 409

        # Prevent duplicate passenger issue alerts.
        existing_issue = connection.execute(
            """
            SELECT id, status
            FROM emergency_alerts
            WHERE passenger_destination_id = ?
              AND alert_type = 'passenger_issue'
            LIMIT 1
            """,
            (journey_id,)
        ).fetchone()

        if existing_issue:
            connection.rollback()
            return jsonify({
                "error": (
                    "An issue alert has already been raised "
                    "for this journey."
                ),
                "existing_alert_id": existing_issue["id"],
                "status": existing_issue["status"]
            }), 409

        # Create the emergency issue alert.
        cursor = connection.execute(
            """
            INSERT INTO emergency_alerts (
                matatu_id,
                passenger_destination_id,
                alert_type,
                message
            )
            VALUES (?, ?, 'passenger_issue', ?)
            """,
            (
                journey["matatu_id"],
                journey_id,
                issue_description
            )
        )

        alert_id = cursor.lastrowid
        connection.commit()

        return jsonify({
            "message": "Your issue has been reported to the conductor.",
            "alert_id": alert_id,
            "journey_id": journey_id,
            "alert_type": "passenger_issue",
            "status": "active"
        }), 201

    except Exception:
        connection.rollback()

        app.logger.exception(
            "Failed to create passenger emergency issue."
        )

        return jsonify({
            "error": "Could not submit the issue. Please try again."
        }), 500

    finally:
        connection.close()

# ---------------- END PASSENGER EMERGENCY ISSUE API ----------------

# ---------------- PASSENGER BALANCE API ----------------

@app.route("/api/conductor/balances/<int:matatu_id>", methods=["GET"])
@conductor_required
def get_conductor_balances(matatu_id):
    connection = get_db_connection()

    try:
        matatu = connection.execute(
            "SELECT id FROM matatus WHERE id = ?",
            (matatu_id,)
        ).fetchone()

        if matatu is None:
            return jsonify({"error": "Vehicle not found."}), 404

        rows = connection.execute("""
            SELECT
                pb.id AS balance_id,
                pb.matatu_id,
                pb.passenger_destination_id AS journey_id,
                pd.passenger_token AS passenger_id,
                pb.amount,
                pb.status,
                pb.created_at,
                pb.paid_at,
                pb.confirmed_at,
                pb.paid_by_conductor_id,
                c.full_name AS paid_by_conductor_name
            FROM passenger_balances AS pb
            JOIN passenger_destinations AS pd
                ON pd.id = pb.passenger_destination_id
            LEFT JOIN conductors AS c
                ON c.id = pb.paid_by_conductor_id
            WHERE pb.matatu_id = ?
            ORDER BY pb.id DESC
        """, (matatu_id,)).fetchall()

        balances = [dict(row) for row in rows]

        return jsonify({
            "pending_balances": [
                balance for balance in balances
                if balance["status"] == "pending"
            ],
            "awaiting_confirmation": [
                balance for balance in balances
                if balance["status"] == "awaiting_confirmation"
            ],
            "history": [
                balance for balance in balances
                if balance["status"] == "confirmed"
            ]
        }), 200

    except Exception:
        app.logger.exception("Failed to retrieve passenger balances.")
        return jsonify({
            "error": "Could not retrieve balances."
        }), 500

    finally:
        connection.close()

# ---------------- END PASSENGER BALANCE API ----------------

@app.route("/api/conductor/balances/<int:matatu_id>", methods=["POST"])
@conductor_required
@csrf_required
def add_conductor_balance(matatu_id):
    data = request.get_json(silent=True) or {}

    passenger_id = data.get("passenger_id")
    amount_raw = data.get("amount")

    if not isinstance(passenger_id, str) or not passenger_id.strip():
        return jsonify({"error": "A passenger ID is required."}), 400

    passenger_id = passenger_id.strip().upper()

    if isinstance(amount_raw, bool):
        return jsonify({"error": "Enter a valid positive amount."}), 400

    try:
        amount = float(amount_raw)

        if not __import__("math").isfinite(amount) or amount <= 0:
            raise ValueError

    except (TypeError, ValueError):
        return jsonify({"error": "Enter a valid positive amount."}), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        matatu = connection.execute(
            "SELECT id FROM matatus WHERE id = ?",
            (matatu_id,)
        ).fetchone()

        if matatu is None:
            connection.rollback()
            return jsonify({"error": "Vehicle not found."}), 404

        journeys = connection.execute("""
            SELECT id, passenger_token
            FROM passenger_destinations
            WHERE matatu_id = ?
              AND UPPER(passenger_token) = ?
              AND status = 'waiting'
            ORDER BY id DESC
        """, (matatu_id, passenger_id)).fetchall()

        if not journeys:
            connection.rollback()
            return jsonify({
                "error": (
                    f"No active journey was found for passenger ID "
                    f"{passenger_id} on this matatu. Check the ID and "
                    "ensure the passenger has an active journey."
                )
            }), 404

        if len(journeys) > 1:
            connection.rollback()
            return jsonify({
                "error": (
                    "Multiple active journeys match this passenger ID. "
                    "Resolve the ambiguity before adding a balance."
                )
            }), 409

        journey_id = journeys[0]["id"]

        # Prevent another balance while the existing one is unresolved.
        existing = connection.execute("""
            SELECT id, status
            FROM passenger_balances
            WHERE passenger_destination_id = ?
              AND status IN ('pending', 'awaiting_confirmation')
            LIMIT 1
        """, (journey_id,)).fetchone()

        if existing:
            connection.rollback()
            return jsonify({
                "error": (
                    "This passenger already has an outstanding balance. "
                    "Resolve it before adding another."
                )
            }), 409

        cursor = connection.execute("""
            INSERT INTO passenger_balances (
                matatu_id,
                passenger_destination_id,
                amount
            )
            VALUES (?, ?, ?)
        """, (matatu_id, journey_id, amount))

        balance_id = cursor.lastrowid
        connection.commit()

        return jsonify({
            "message": "Passenger balance added successfully.",
            "balance_id": balance_id,
            "passenger_id": journeys[0]["passenger_token"],
            "amount": amount,
            "status": "pending"
        }), 201

    except Exception:
        connection.rollback()
        app.logger.exception("Failed to add passenger balance.")
        return jsonify({
            "error": "Could not add passenger balance."
        }), 500

    finally:
        connection.close()

@app.route(
    "/api/conductor/balances/<int:balance_id>/pay",
    methods=["POST"]
)
@conductor_required
@csrf_required
def mark_conductor_balance_paid(balance_id):
    matatu_id = session["matatu_id"]
    conductor_id = session["user_id"]

    if isinstance(matatu_id, bool) or isinstance(conductor_id, bool):
        return jsonify({
            "error": "Valid vehicle and conductor IDs are required."
        }), 400

    try:
        matatu_id = int(matatu_id)
        conductor_id = int(conductor_id)

        if matatu_id <= 0 or conductor_id <= 0:
            raise ValueError

    except (TypeError, ValueError):
        return jsonify({
            "error": "Valid vehicle and conductor IDs are required."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        balance = connection.execute("""
            SELECT
                pb.id,
                pb.status,
                pb.passenger_destination_id,
                pb.matatu_id,
                pd.passenger_token
            FROM passenger_balances pb
            JOIN passenger_destinations pd
                ON pd.id = pb.passenger_destination_id
               AND pd.matatu_id = pb.matatu_id
            WHERE pb.id = ?
              AND pb.matatu_id = ?
        """, (balance_id, matatu_id)).fetchone()

        if balance is None:
            connection.rollback()
            return jsonify({
                "error": "Balance not found for this vehicle."
            }), 404

        if balance["status"] != "pending":
            connection.rollback()
            return jsonify({
                "error": "Only pending balances can be moved to "
                         "awaiting confirmation."
            }), 409

        cursor = connection.execute("""
            UPDATE passenger_balances
            SET status = 'awaiting_confirmation',
                paid_at = CURRENT_TIMESTAMP,
                paid_by_conductor_id = ?
            WHERE id = ?
              AND matatu_id = ?
              AND status = 'pending'
        """, (conductor_id, balance_id, matatu_id))

        if cursor.rowcount != 1:
            connection.rollback()
            return jsonify({
                "error": "The balance could not be updated. "
                         "Please refresh and try again."
            }), 409

        connection.execute("""
            INSERT INTO passenger_notifications (
                matatu_id,
                passenger_destination_id,
                balance_id,
                notification_type,
                message
            )
            VALUES (?, ?, ?, 'payment_confirmation', ?)
        """, (
            matatu_id,
            balance["passenger_destination_id"],
            balance_id,
            (
                f"Your payment has been recorded for journey "
                f"{balance['passenger_token']}. "
                f"Please confirm receipt of the payment."
            )
        ))

        connection.commit()

        return jsonify({
            "message": "Repayment recorded. Awaiting passenger confirmation.",
            "balance_id": balance_id,
            "status": "awaiting_confirmation",
            "paid_by_conductor_id": conductor_id
        }), 200

    except Exception:
        connection.rollback()
        app.logger.exception(
            "Failed to record balance repayment or notification."
        )
        return jsonify({
            "error": "Could not record repayment."
        }), 500

    finally:
        connection.close()

@app.route(
    "/api/passenger/balances/<int:balance_id>/confirm",
    methods=["POST"]
)
def confirm_passenger_balance(balance_id):
    data = request.get_json(silent=True) or {}
    passenger_id = data.get("passenger_id")

    if not isinstance(passenger_id, str) or not passenger_id.strip():
        return jsonify({
            "error": "A valid passenger ID is required."
        }), 400

    passenger_id = passenger_id.strip().upper()
    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        balance = connection.execute("""
            SELECT pb.id, pb.status
            FROM passenger_balances AS pb
            JOIN passenger_destinations AS pd
              ON pd.id = pb.passenger_destination_id
            WHERE pb.id = ?
              AND UPPER(pd.passenger_token) = ?
        """, (balance_id, passenger_id)).fetchone()

        if balance is None:
            connection.rollback()
            return jsonify({
                "error": "Balance not found for this passenger."
            }), 404

        if balance["status"] != "awaiting_confirmation":
            connection.rollback()
            return jsonify({
                "error": "Only balances awaiting confirmation can be confirmed."
            }), 409

        cursor = connection.execute("""
            UPDATE passenger_balances
            SET status = 'confirmed',
                confirmed_at = CURRENT_TIMESTAMP
            WHERE id = ?
              AND status = 'awaiting_confirmation'
        """, (balance_id,))

        if cursor.rowcount != 1:
            connection.rollback()
            return jsonify({
                "error": "Confirmation failed. Please refresh and retry."
            }), 409

        connection.commit()

        return jsonify({
            "message": "Payment receipt confirmed.",
            "balance_id": balance_id,
            "status": "confirmed"
        }), 200

    except Exception:
        connection.rollback()
        app.logger.exception("Failed to confirm passenger balance.")
        return jsonify({
            "error": "Could not confirm payment."
        }), 500

    finally:
        connection.close()

@app.route(
    "/api/passenger/notifications/<string:passenger_id>",
    methods=["GET"]
)
def get_passenger_notifications(passenger_id):
    passenger_id = passenger_id.strip().upper()

    if not passenger_id:
        return jsonify({
            "error": "A valid passenger ID is required."
        }), 400

    connection = get_db_connection()

    try:
        passenger = connection.execute(
            """
            SELECT id
            FROM passenger_destinations
            WHERE UPPER(passenger_token) = ?
            LIMIT 1
            """,
            (passenger_id,)
        ).fetchone()

        if passenger is None:
            return jsonify({
                "error": "Passenger not found."
            }), 404

        notifications = connection.execute(
            """
            SELECT
                pn.id,
                pn.passenger_destination_id AS journey_id,
                pn.balance_id,
                pn.notification_type,
                pn.message,
                pn.is_read,
                pn.created_at
            FROM passenger_notifications pn
            JOIN passenger_destinations pd
                ON pd.id = pn.passenger_destination_id
            WHERE UPPER(pd.passenger_token) = ?
            ORDER BY pn.created_at DESC, pn.id DESC
            """,
            (passenger_id,)
        ).fetchall()

        return jsonify({
            "passenger_id": passenger_id,
            "notification_count": len(notifications),
            "notifications": [
                {
                    "id": notification["id"],
                    "journey_id": notification["journey_id"],
                    "balance_id": notification["balance_id"],
                    "notification_type": notification["notification_type"],
                    "message": notification["message"],
                    "is_read": bool(notification["is_read"]),
                    "created_at": notification["created_at"]
                }
                for notification in notifications
            ]
        }), 200

    except Exception:
        app.logger.exception(
            "Failed to retrieve passenger notifications."
        )
        return jsonify({
            "error": "Could not retrieve notifications."
        }), 500

    finally:
        connection.close()

@app.route(
    "/api/passenger/notifications/<string:passenger_id>/<int:notification_id>/read",
    methods=["POST"]
)
def mark_passenger_notification_read(passenger_id, notification_id):
    passenger_id = passenger_id.strip().upper()

    if not passenger_id:
        return jsonify({
            "error": "A valid passenger ID is required."
        }), 400

    connection = get_db_connection()

    try:
        notification = connection.execute(
            """
            SELECT pn.id, pn.is_read
            FROM passenger_notifications pn
            JOIN passenger_destinations pd
                ON pd.id = pn.passenger_destination_id
            WHERE pn.id = ?
              AND UPPER(pd.passenger_token) = ?
            """,
            (notification_id, passenger_id)
        ).fetchone()

        if notification is None:
            return jsonify({
                "error": "Notification not found."
            }), 404

        if notification["is_read"]:
            return jsonify({
                "message": "Notification has already been read.",
                "notification_id": notification_id,
                "is_read": True
            }), 200

        connection.execute(
            """
            UPDATE passenger_notifications
            SET is_read = 1
            WHERE id = ?
            """,
            (notification_id,)
        )

        connection.commit()

        return jsonify({
            "message": "Notification marked as read.",
            "notification_id": notification_id,
            "is_read": True
        }), 200

    except Exception:
        connection.rollback()
        app.logger.exception(
            "Failed to mark passenger notification as read."
        )
        return jsonify({
            "error": "Could not update notification."
        }), 500

    finally:
        connection.close()

# ---------------- END PASSENGER BALANCE API ----------------

@app.route("/generate-qr/<int:matatu_id>")
def generate_qr(matatu_id):

    connection = get_db_connection()

    # Get the selected matatu
    matatu = connection.execute(
        """
        SELECT * FROM matatus
        WHERE id = ?
        """,
        (matatu_id,)
    ).fetchone()

    # Get all registered matatus
    vehicles = connection.execute(
        """
        SELECT * FROM matatus
        ORDER BY id
        """
    ).fetchall()

    connection.close()

    if matatu is None:
        return "Matatu not found", 404

    # Get current laptop IP
    local_ip = get_local_ip()

    # Create passenger URL for this specific matatu
    qr_url = f"http://{local_ip}:5000/passenger/{matatu_id}"

    # Generate QR code
    qr = qrcode.make(qr_url)

    # Store QR image in memory
    image_buffer = io.BytesIO()

    qr.save(image_buffer, format="PNG")

    image_buffer.seek(0)

    # Convert image to Base64
    qr_data = base64.b64encode(
        image_buffer.getvalue()
    ).decode("utf-8")

    return render_template(
        "matatus.html",
        vehicles=vehicles,
        qr_data=qr_data,
        qr_matatu=matatu,
        qr_url=qr_url
    )


@app.route("/api/conductor/qr-code", methods=["GET"])
@conductor_required
def get_conductor_qr_code():
    """
    Generate a passenger-entry QR code for the conductor's
    currently assigned matatu.

    The matatu ID is obtained from the verified session assignment,
    never from a frontend parameter.
    """
    matatu_id = session.get("matatu_id")

    connection = get_db_connection()

    try:
        if matatu_id is None and session.get("user_id"):
            assignment = connection.execute(
                """
                SELECT matatu_id FROM matatu_assignments
                WHERE conductor_id = ? AND ended_at IS NULL
                ORDER BY id DESC LIMIT 1
                """,
                (session["user_id"],),
            ).fetchone()
            if assignment:
                matatu_id = assignment["matatu_id"]
                session["matatu_id"] = matatu_id
            else:
                matatu_id = 1

        matatu = connection.execute(
            """
            SELECT id, registration_number, route_name
            FROM matatus
            WHERE id = ?
            """,
            (matatu_id,)
        ).fetchone()

        if matatu is None:
            matatu = connection.execute(
                "SELECT id, registration_number, route_name FROM matatus ORDER BY id LIMIT 1"
            ).fetchone()

        if matatu is None:
            return jsonify({
                "success": False,
                "error": "Assigned matatu not found."
            }), 404

        host_name = request.host.split(":")[0] if request.host else "localhost"
        qr_url = f"http://{host_name}:5173/passenger/{matatu['id']}"

        qr = qrcode.make(qr_url)

        image_buffer = io.BytesIO()
        qr.save(image_buffer, format="PNG")
        image_buffer.seek(0)

        qr_image = base64.b64encode(
            image_buffer.getvalue()
        ).decode("utf-8")

        response = jsonify({
            "success": True,
            "matatu": {
                "id": matatu["id"],
                "registration_number": matatu["registration_number"],
                "route_name": matatu["route_name"]
            },
            "qr_url": qr_url,
            "qr_image": f"data:image/png;base64,{qr_image}"
        })

        # Avoid caching an authenticated conductor response.
        response.headers["Cache-Control"] = "no-store"

        origin = request.headers.get("Origin")
        allowed_origins = {
            "http://localhost:5173",
            "http://127.0.0.1:5173"
        }
        if origin in allowed_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Vary"] = "Origin"

        return response

    except Exception:
        app.logger.exception(
            "Failed to generate conductor matatu QR code."
        )

        return jsonify({
            "success": False,
            "error": "Could not generate the matatu QR code."
        }), 500

    finally:
        connection.close()


@app.route("/matatus")
def matatus():

    connection = get_db_connection()

    vehicles = connection.execute(
        "SELECT * FROM matatus"
    ).fetchall()

    connection.close()

    return render_template(
        "matatus.html",
        vehicles=vehicles
    )

@app.route("/add-stage", methods=["GET", "POST"])
@admin_required
def add_stage():
    if request.method == "GET":
        return redirect("/admin/routes")

    session_token = session.get("csrf_token")
    request_token = request.headers.get("X-CSRF-Token")

    if (
        not session_token
        or not request_token
        or not secrets.compare_digest(session_token, request_token)
    ):
        return jsonify({
            "success": False,
            "message": "Invalid or missing CSRF token."
        }), 403

    route_name = (request.form.get("route_name") or "").strip()
    name = (request.form.get("name") or "").strip()

    try:
        position = int(request.form.get("sequence_number", ""))
        latitude = float(request.form.get("latitude", ""))
        longitude = float(request.form.get("longitude", ""))
    except (TypeError, ValueError):
        return jsonify({
            "success": False,
            "message": "Enter a valid stage position and coordinates."
        }), 400

    if not route_name or not name:
        return jsonify({
            "success": False,
            "message": "Route and stage names are required."
        }), 400

    if position < 1:
        return jsonify({
            "success": False,
            "message": "Stage position must be a positive integer."
        }), 400

    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        return jsonify({
            "success": False,
            "message": "Coordinates are outside the valid range."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")
        route = connection.execute(
            "SELECT id, name FROM routes WHERE name = ?",
            (route_name,),
        ).fetchone()

        if route is None:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": "Choose an existing route before adding a stage."
            }), 404

        active_stages = connection.execute("""
            SELECT id, sequence_number
            FROM stages
            WHERE route_id = ? AND is_archived = 0
            ORDER BY sequence_number ASC, id ASC
        """, (route["id"],)).fetchall()

        if position > len(active_stages) + 1:
            connection.rollback()
            return jsonify({
                "success": False,
                "message": (
                    "Position must be between 1 and "
                    f"{len(active_stages) + 1}."
                )
            }), 400

        insert_route_stage_at_position(
            connection,
            route,
            active_stages,
            name,
            latitude,
            longitude,
            position,
        )
        connection.commit()
        return redirect("/admin/routes")

    except sqlite3.IntegrityError:
        connection.rollback()
        app.logger.exception("Legacy stage creation integrity error.")
        return jsonify({
            "success": False,
            "message": "Stage creation conflicts with existing data."
        }), 409

    except sqlite3.Error:
        connection.rollback()
        app.logger.exception("Legacy stage creation failed.")
        return jsonify({
            "success": False,
            "message": "Unable to create stage."
        }), 500

    finally:
        connection.close()

@app.route("/stages")
def stages():

    connection = get_db_connection()

    stage_list = connection.execute(
        """
        SELECT * FROM stages
        ORDER BY route_name, sequence_number
        """
    ).fetchall()

    connection.close()

    return render_template(
        "stages.html",
        stages=stage_list
    )

@app.route("/legacy-passenger/<int:matatu_id>", methods=["GET", "POST"])
def passenger(matatu_id):

    connection = get_db_connection()

    try:
        matatu = connection.execute(
            """
            SELECT * FROM matatus
            WHERE id = ?
            """,
            (matatu_id,)
        ).fetchone()

        if matatu is None:
            return "Matatu not found", 404

        stages = connection.execute(
            """
            SELECT * FROM stages
            WHERE route_name = ?
            ORDER BY sequence_number
            """,
            (matatu["route_name"],)
        ).fetchall()

        if request.method == "POST":

            destination_stage_id = request.form[
                "destination_stage_id"
            ]

            try:
                # 1. Create a permanent passenger identity.
                cursor = connection.execute(
                    """
                    INSERT INTO passengers (passenger_code)
                    VALUES (?)
                    """,
                    ("PENDING",)
                )

                permanent_passenger_id = cursor.lastrowid

                # 2. Generate the permanent passenger code.
                passenger_token = (
                    f"P{permanent_passenger_id:03d}"
                )

                connection.execute(
                    """
                    UPDATE passengers
                    SET passenger_code = ?
                    WHERE id = ?
                    """,
                    (
                        passenger_token,
                        permanent_passenger_id
                    )
                )

                # 3. Create a destination record linked to
                #    the permanent passenger identity.
                cursor = connection.execute(
                    """
                    INSERT INTO passenger_destinations (
                        matatu_id,
                        passenger_token,
                        destination_stage_id,
                        passenger_id
                    )
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        matatu_id,
                        passenger_token,
                        destination_stage_id,
                        permanent_passenger_id
                    )
                )

                # Preserve the numeric journey record ID.
                journey_id = cursor.lastrowid

                connection.commit()

            except Exception:
                connection.rollback()
                raise

            return redirect(
                url_for(
                    "passenger",
                    matatu_id=matatu_id,
                    passenger_id=journey_id
                )
            )

        # GET request: retrieve the existing journey ID.
        journey_id = request.args.get("passenger_id")

        passenger_token = None

        if journey_id:
            passenger = connection.execute(
                """
                SELECT
                    COALESCE(
                        p.passenger_code,
                        pd.passenger_token
                    ) AS passenger_token
                FROM passenger_destinations pd
                LEFT JOIN passengers p
                    ON p.id = pd.passenger_id
                WHERE pd.id = ?
                  AND pd.matatu_id = ?
                """,
                (journey_id, matatu_id)
            ).fetchone()

            if passenger:
                passenger_token = passenger["passenger_token"]

        return render_template(
            "passenger.html",
            matatu=matatu,
            stages=stages,
            passenger_id=journey_id,
            passenger_token=passenger_token
        )

    finally:
        connection.close()

@app.route(
    "/api/passenger/journeys/<int:journey_id>/destination-change-requests",
    methods=["POST"]
)
def create_destination_change_request(journey_id):
    data = request.get_json(silent=True) or {}
    requested_stage_id = data.get("requested_destination_stage_id")

    if requested_stage_id is None:
        return jsonify({
            "error": "A requested destination stage is required."
        }), 400

    try:
        requested_stage_id = int(requested_stage_id)
    except (TypeError, ValueError):
        return jsonify({
            "error": "The requested destination stage must be an integer."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")
        authenticated_journey = get_authenticated_passenger(connection)

        if (
            authenticated_journey is None
            or authenticated_journey["id"] != journey_id
        ):
            connection.rollback()
            return jsonify({
                "error": "Invalid passenger authentication or journey."
            }), 401

        if authenticated_journey["status"] != "waiting":
            connection.rollback()
            return jsonify({
                "error": "This journey is no longer active."
            }), 403

        journey = connection.execute(
            """
            SELECT
                pd.id,
                pd.matatu_id,
                pd.destination_stage_id,
                m.route_name
            FROM passenger_destinations AS pd
            JOIN matatus AS m ON m.id = pd.matatu_id
            WHERE pd.id = ?
            """,
            (journey_id,)
        ).fetchone()

        if journey is None:
            return jsonify({"error": "Passenger journey not found."}), 404

        if journey["destination_stage_id"] == requested_stage_id:
            return jsonify({
                "error": "The requested destination is already active."
            }), 400

        requested_stage = connection.execute(
            """
            SELECT id, name
            FROM stages
            WHERE id = ? AND route_name = ?
            """,
            (requested_stage_id, journey["route_name"])
        ).fetchone()

        if requested_stage is None:
            return jsonify({
                "error": "The requested destination is not on this route."
            }), 400

        existing_request = connection.execute(
            """
            SELECT id
            FROM destination_change_requests
            WHERE passenger_destination_id = ?
              AND status = 'pending'
            """,
            (journey_id,)
        ).fetchone()

        if existing_request is not None:
            return jsonify({
                "error": "You already have a pending destination-change request."
            }), 409

        cursor = connection.execute(
            """
            INSERT INTO destination_change_requests (
                matatu_id,
                passenger_destination_id,
                current_destination_stage_id,
                requested_destination_stage_id
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                journey["matatu_id"],
                journey_id,
                journey["destination_stage_id"],
                requested_stage_id
            )
        )

        connection.commit()

        return jsonify({
            "message": (
                "Your destination-change request has been sent to the conductor."
            ),
            "request_id": cursor.lastrowid,
            "status": "pending"
        }), 201

    except Exception:
        connection.rollback()
        app.logger.exception("Failed to create destination-change request.")
        return jsonify({
            "error": "Could not submit the destination-change request."
        }), 500

    finally:
        connection.close()


@app.route(
    "/api/passenger/journeys/<int:journey_id>/status",
    methods=["GET"]
)
def get_passenger_journey_status(journey_id):
    connection = get_db_connection()

    try:
        authenticated_journey = get_authenticated_passenger(connection)

        if (
            authenticated_journey is None
            or authenticated_journey["id"] != journey_id
        ):
            return jsonify({
                "error": "Invalid passenger authentication or journey."
            }), 401

        if authenticated_journey["status"] != "waiting":
            return jsonify({
                "error": "This journey is no longer active."
            }), 403

        journey = connection.execute(
            """
            SELECT
                pd.id,
                pd.status,
                pd.destination_stage_id,
                stages.name AS destination
            FROM passenger_destinations AS pd
            JOIN stages ON stages.id = pd.destination_stage_id
            WHERE pd.id = ?
            """,
            (journey_id,)
        ).fetchone()

        destination_change_request = connection.execute(
            """
            SELECT
                dcr.id AS request_id,
                dcr.status,
                current_stage.name AS current_destination,
                requested_stage.name AS requested_destination,
                dcr.created_at,
                dcr.resolved_at
            FROM destination_change_requests AS dcr
            JOIN stages AS current_stage
                ON current_stage.id = dcr.current_destination_stage_id
            JOIN stages AS requested_stage
                ON requested_stage.id = dcr.requested_destination_stage_id
            WHERE dcr.passenger_destination_id = ?
            ORDER BY dcr.id DESC
            LIMIT 1
            """,
            (journey_id,)
        ).fetchone()

        emergency_alert = connection.execute(
            """
            SELECT
                id AS alert_id,
                status,
                message,
                created_at,
                acknowledged_at
            FROM emergency_alerts
            WHERE passenger_destination_id = ?
              AND alert_type = 'passenger_issue'
            ORDER BY id DESC
            LIMIT 1
            """,
            (journey_id,)
        ).fetchone()

        return jsonify({
            "journey": dict(journey),
            "destination_change_request": (
                dict(destination_change_request)
                if destination_change_request is not None
                else None
            ),
            "emergency_alert": (
                dict(emergency_alert)
                if emergency_alert is not None
                else None
            ),
        }), 200

    except Exception:
        app.logger.exception("Failed to read passenger journey status.")
        return jsonify({
            "error": "Could not read passenger journey status."
        }), 500

    finally:
        connection.close()

@app.route(
    "/api/conductor/destination-change-requests",
    methods=["GET"]
)
@app.route(
    "/api/conductor/destination-change-requests/<int:matatu_id>",
    methods=["GET"]
)
@conductor_required
def get_destination_change_requests(matatu_id=None):
    if matatu_id is None:
        matatu_id = session.get("matatu_id")
    connection = get_db_connection()

    try:
        matatu = connection.execute(
            "SELECT id FROM matatus WHERE id = ?",
            (matatu_id,)
        ).fetchone()

        if matatu is None:
            return jsonify({"error": "Vehicle not found."}), 404

        rows = connection.execute(
            """
            SELECT
                dcr.id AS request_id,
                dcr.passenger_destination_id AS journey_id,
                COALESCE(p.passenger_code, pd.passenger_token) AS passenger_id,
                current_stage.name AS current_destination,
                requested_stage.name AS requested_destination,
                dcr.status,
                dcr.created_at
            FROM destination_change_requests AS dcr
            JOIN passenger_destinations AS pd
                ON pd.id = dcr.passenger_destination_id
            LEFT JOIN passengers AS p
                ON p.id = pd.passenger_id
            LEFT JOIN stages AS current_stage
                ON current_stage.id = dcr.current_destination_stage_id
            LEFT JOIN stages AS requested_stage
                ON requested_stage.id = dcr.requested_destination_stage_id
            WHERE dcr.matatu_id = ?
              AND dcr.status = 'pending'
            ORDER BY dcr.created_at ASC, dcr.id ASC
            """,
            (matatu_id,)
        ).fetchall()

        return jsonify({
            "requests": [
                {
                    "request_id": row["request_id"],
                    "journey_id": row["journey_id"],
                    "passenger_id": row["passenger_id"],
                    "current_destination": row["current_destination"],
                    "requested_destination": row["requested_destination"],
                    "status": row["status"],
                    "created_at": row["created_at"]
                }
                for row in rows
            ]
        })

    except Exception:
        app.logger.exception("Failed to retrieve destination-change requests.")
        return jsonify({
            "error": "Could not load destination-change requests."
        }), 500

    finally:
        connection.close()

@app.route(
    "/api/conductor/destination-change-requests/<int:request_id>/decision",
    methods=["POST"]
)
@conductor_required
@csrf_required
def decide_destination_change_request(request_id):
    data = request.get_json(silent=True) or {}
    action = data.get("action")

    if action not in ("approve", "reject"):
        return jsonify({
            "error": "Action must be 'approve' or 'reject'."
        }), 400

    connection = get_db_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        change_request = connection.execute(
            """
            SELECT
                id,
                matatu_id,
                passenger_destination_id,
                requested_destination_stage_id,
                status
            FROM destination_change_requests
            WHERE id = ?
            """,
            (request_id,)
        ).fetchone()

        if change_request is None:
            connection.rollback()
            return jsonify({
                "error": "Destination-change request not found."
            }), 404

        if change_request["status"] != "pending":
            connection.rollback()
            return jsonify({
                "error": "This request has already been resolved."
            }), 409

        if change_request["matatu_id"] != session.get("matatu_id"):
            connection.rollback()
            return jsonify({
                "error": "You are not authorized to resolve this request."
            }), 403


        if action == "approve":
            update_result = connection.execute(
                """
                UPDATE passenger_destinations
                SET destination_stage_id = ?
                WHERE id = ? AND matatu_id = ?
                """,
                (
                    change_request["requested_destination_stage_id"],
                    change_request["passenger_destination_id"],
                    change_request["matatu_id"]
                )
            )

            if update_result.rowcount != 1:
                connection.rollback()
                return jsonify({
                    "error": "The passenger journey could not be updated."
                }), 409


        status_result = connection.execute(
            """
            UPDATE destination_change_requests
            SET status = ?,
                resolved_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'pending'
            """,
            (
                "approved" if action == "approve" else "rejected",
                request_id
            )
        )

        if status_result.rowcount != 1:
            connection.rollback()
            return jsonify({
                "error": "The request could not be resolved. Please try again."
            }), 409

        connection.commit()

        return jsonify({
            "message": (
                "Destination change approved."
                if action == "approve"
                else "Destination change rejected. The existing destination remains unchanged."
            ),
            "request_id": request_id,
            "status": "approved" if action == "approve" else "rejected"
        })

    except Exception:
        connection.rollback()
        app.logger.exception("Failed to resolve destination-change request.")
        return jsonify({
            "error": "Could not resolve the destination-change request."
        }), 500

    finally:
        connection.close()

@app.route("/conductor/<int:matatu_id>")
@conductor_required
def conductor(matatu_id):

    connection = get_db_connection()

    # Get the matatu
    matatu = connection.execute(
        """
        SELECT * FROM matatus
        WHERE id = ?
        """,
        (matatu_id,)
    ).fetchone()

    if matatu is None:
        connection.close()
        return "Matatu not found", 404

    # Get passengers ordered by the stage
    # where they are going to alight.
    passengers = connection.execute(
        """
        SELECT
            passenger_destinations.id,
            passenger_destinations.passenger_token,
            passenger_destinations.status,
            stages.name AS destination,
            stages.sequence_number AS destination_sequence
        FROM passenger_destinations
        JOIN stages
            ON passenger_destinations.destination_stage_id = stages.id
        WHERE passenger_destinations.matatu_id = ?
        ORDER BY stages.sequence_number ASC,
                 passenger_destinations.id ASC
        """,
        (matatu_id,)
    ).fetchall()

    connection.close()

    return render_template(
        "conductor.html",
        matatu=matatu,
        passengers=passengers
    )

@app.route("/notify-passenger/<int:passenger_id>", methods=["POST"])
@conductor_required
@csrf_required
def notify_passenger(passenger_id):
    connection = get_db_connection()

    try:
        journey = connection.execute(
            """
            SELECT id, matatu_id, status
            FROM passenger_destinations
            WHERE id = ?
            """,
            (passenger_id,)
        ).fetchone()

        if journey is None:
            return "Passenger journey not found", 404

        if journey["matatu_id"] != session.get("matatu_id"):
            return "You are not authorized to notify this passenger", 403

        if journey["status"] != "waiting":
            return "Passenger journey is not awaiting notification", 409

        result = connection.execute(
            """
            UPDATE passenger_destinations
            SET status = 'notified'
            WHERE id = ?
              AND matatu_id = ?
              AND status = 'waiting'
            """,
            (passenger_id, session["matatu_id"])
        )

        if result.rowcount != 1:
            connection.rollback()
            return "Passenger notification could not be completed", 409

        connection.commit()

        return redirect(url_for(
            "conductor",
            matatu_id=session["matatu_id"]
        ))

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()

@app.route("/vehicle-status/<int:matatu_id>")
@app.route("/api/vehicle-status/<int:matatu_id>")
def vehicle_status(matatu_id):

    connection = get_db_connection()

    # Get the matatu
    matatu = connection.execute(
        """
        SELECT * FROM matatus
        WHERE id = ?
        """,
        (matatu_id,)
    ).fetchone()

    if matatu is None:
        connection.close()
        if request.path.startswith("/api/"):
            return jsonify({"error": {"message": "Matatu not found"}}), 404
        return "Matatu not found", 404

    # Get current matatu location
    location = connection.execute(
        """
        SELECT * FROM matatu_locations
        WHERE matatu_id = ?
        """,
        (matatu_id,)
    ).fetchone()

    if location is None:
        # Initialize location to the first stage of the matatu's route
        first_stage = connection.execute(
            """
            SELECT * FROM stages
            WHERE (route_id = ? OR route_name = ?)
              AND is_archived = 0
            ORDER BY sequence_number ASC
            LIMIT 1
            """,
            (matatu["route_id"], matatu["route_name"]),
        ).fetchone()

        if first_stage:
            now_iso = datetime.now(timezone.utc).isoformat()
            connection.execute(
                """
                INSERT OR REPLACE INTO matatu_locations
                (matatu_id, latitude, longitude, current_stage_sequence, speed, accuracy, last_updated_at, location_source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    matatu_id,
                    first_stage["latitude"],
                    first_stage["longitude"],
                    first_stage["sequence_number"],
                    20.0,
                    10.0,
                    now_iso,
                    "simulation",
                ),
            )
            connection.commit()
            location = connection.execute(
                "SELECT * FROM matatu_locations WHERE matatu_id = ?",
                (matatu_id,),
            ).fetchone()

    if location is None:
        connection.close()
        if request.path.startswith("/api/"):
            return jsonify({"error": {"message": "Matatu location not initialized."}}), 404
        return "Matatu location not initialized.", 404

    matatu_latitude = location["latitude"]
    matatu_longitude = location["longitude"]
    current_stage_sequence = location["current_stage_sequence"] or 0

    # Get current matatu speed
    current_speed = location["speed"] if location["speed"] is not None else 0.0

    # Get passengers and their destinations
    passengers = connection.execute(
        """
        SELECT
            passenger_destinations.id,
            passenger_destinations.status AS journey_status,
            stages.name AS destination,
            stages.latitude,
            stages.longitude,
            stages.sequence_number AS destination_sequence
        FROM passenger_destinations
        JOIN stages
            ON passenger_destinations.destination_stage_id = stages.id
        WHERE passenger_destinations.matatu_id = ?
        ORDER BY passenger_destinations.id DESC
        """,
        (matatu_id,)
    ).fetchall()

    connection.close()

    if not passengers and request.path.startswith("/api/"):
        return jsonify({
            "matatu": matatu["registration_number"],
            "route": matatu["route_name"],
            "current_stage_sequence": current_stage_sequence,
            "location": location_payload(location),
            "passengers": []
        })

    if not passengers:
        return "No passenger destinations registered."
    results = []

    for passenger in passengers:
        destination_seq = passenger["destination_sequence"] or 0
        diff = destination_seq - current_stage_sequence

        # Check whether the matatu has reached or passed the passenger's destination
        if diff <= 0:
            status = "Arrived"
            remaining_distance_km = 0
            eta = 0
        elif diff == 1:
            status = "Approaching (1 stop away)"
        elif diff == 2:
            status = "Approaching (2 stops away)"
        else:
            status = "In transit"

        if diff > 0 and passenger["latitude"] is not None and passenger["longitude"] is not None:
            distance = calculate_distance(
                matatu_latitude,
                matatu_longitude,
                passenger["latitude"],
                passenger["longitude"]
            )
            remaining_distance_km = round(distance / 1000, 2)
            if current_speed <= 0:
                eta = None
            else:
                remaining_time_hours = remaining_distance_km / current_speed
                eta = max(1, round(remaining_time_hours * 60))
        elif diff <= 0:
            remaining_distance_km = 0
            eta = 0
        else:
            remaining_distance_km = None
            eta = None

        results.append({
            "id": passenger["id"],
            "destination": passenger["destination"],
            "destination_sequence": destination_seq,
            "distance": remaining_distance_km,
            "speed": current_speed,
            "status": status,
            "eta": eta
        })

    payload = {
        "matatu": matatu["registration_number"],
        "route": matatu["route_name"],
        "current_stage_sequence": current_stage_sequence,
        "location": location_payload(location),
        "passengers": results
    }
    connection.close()
    return jsonify(payload)

@app.route("/api/matatus/<int:matatu_id>/move", methods=["POST"])
def api_move_matatu(matatu_id):
    connection = get_db_connection()
    matatu = connection.execute(
        "SELECT * FROM matatus WHERE id = ?", (matatu_id,)
    ).fetchone()
    if matatu is None:
        connection.close()
        return jsonify({"error": {"message": "Matatu not found"}}), 404

    location = connection.execute(
        "SELECT * FROM matatu_locations WHERE matatu_id = ?", (matatu_id,)
    ).fetchone()

    current_seq = (location["current_stage_sequence"] if location else 0) or 0

    next_stage = connection.execute(
        """
        SELECT * FROM stages
        WHERE (route_id = ? OR route_name = ?)
          AND is_archived = 0
          AND sequence_number > ?
        ORDER BY sequence_number ASC
        LIMIT 1
        """,
        (matatu["route_id"], matatu["route_name"], current_seq),
    ).fetchone()

    now_iso = datetime.now(timezone.utc).isoformat()

    if next_stage is not None:
        connection.execute(
            """
            INSERT OR REPLACE INTO matatu_locations
            (matatu_id, latitude, longitude, current_stage_sequence, speed, accuracy, last_updated_at, location_source)
            VALUES (?, ?, ?, ?, 25.0, 10.0, ?, 'simulation')
            """,
            (
                matatu_id,
                next_stage["latitude"],
                next_stage["longitude"],
                next_stage["sequence_number"],
                now_iso,
            ),
        )
        # Update passenger statuses
        connection.execute(
            """
            UPDATE passenger_destinations
            SET status = 'arrived'
            WHERE matatu_id = ?
              AND destination_stage_id IN (
                  SELECT id FROM stages WHERE sequence_number <= ? AND (route_id = ? OR route_name = ?)
              )
            """,
            (matatu_id, next_stage["sequence_number"], matatu["route_id"], matatu["route_name"]),
        )
        connection.commit()
    else:
        # Loop back to first stage or keep at final stop
        first_stage = connection.execute(
            """
            SELECT * FROM stages
            WHERE (route_id = ? OR route_name = ?)
              AND is_archived = 0
            ORDER BY sequence_number ASC
            LIMIT 1
            """,
            (matatu["route_id"], matatu["route_name"]),
        ).fetchone()
        if first_stage:
            connection.execute(
                """
                INSERT OR REPLACE INTO matatu_locations
                (matatu_id, latitude, longitude, current_stage_sequence, speed, accuracy, last_updated_at, location_source)
                VALUES (?, ?, ?, ?, 25.0, 10.0, ?, 'simulation')
                """,
                (
                    matatu_id,
                    first_stage["latitude"],
                    first_stage["longitude"],
                    first_stage["sequence_number"],
                    now_iso,
                ),
            )
            connection.commit()
            next_stage = first_stage

    connection.close()
    return vehicle_status(matatu_id)

@app.route("/api/matatus/<int:matatu_id>/reset", methods=["POST"])
def api_reset_matatu(matatu_id):
    connection = get_db_connection()
    matatu = connection.execute(
        "SELECT * FROM matatus WHERE id = ?", (matatu_id,)
    ).fetchone()
    if matatu is None:
        connection.close()
        return jsonify({"error": {"message": "Matatu not found"}}), 404

    first_stage = connection.execute(
        """
        SELECT * FROM stages
        WHERE (route_id = ? OR route_name = ?)
          AND is_archived = 0
        ORDER BY sequence_number ASC
        LIMIT 1
        """,
        (matatu["route_id"], matatu["route_name"]),
    ).fetchone()

    now_iso = datetime.now(timezone.utc).isoformat()

    if first_stage:
        connection.execute(
            """
            INSERT OR REPLACE INTO matatu_locations
            (matatu_id, latitude, longitude, current_stage_sequence, speed, accuracy, last_updated_at, location_source)
            VALUES (?, ?, ?, ?, 0.0, 10.0, ?, 'simulation')
            """,
            (
                matatu_id,
                first_stage["latitude"],
                first_stage["longitude"],
                first_stage["sequence_number"],
                now_iso,
            ),
        )
        connection.commit()

    connection.close()
    return vehicle_status(matatu_id)

@app.route("/move-matatu/<int:matatu_id>", methods=["GET", "POST"])
def move_matatu(matatu_id):

    connection = get_db_connection()

    # Get the matatu
    matatu = connection.execute(
        """
        SELECT * FROM matatus
        WHERE id = ?
        """,
        (matatu_id,)
    ).fetchone()

    if matatu is None:
        connection.close()
        return "Matatu not found", 404

    # Get current matatu location
    location = connection.execute(
        """
        SELECT * FROM matatu_locations
        WHERE matatu_id = ?
        """,
        (matatu_id,)
    ).fetchone()

    if location is None:
        connection.close()
        return "Matatu location not initialized", 404

    # Handle Move button
    if request.method == "POST":

        action = request.form["action"]

        # Move to the next stage
        if action == "move":

            next_stage = connection.execute(
                """
                SELECT * FROM stages
                WHERE route_name = ?
                AND sequence_number > ?
                ORDER BY sequence_number
                LIMIT 1
                """,
                (
                    matatu["route_name"],
                    location["current_stage_sequence"]
                )
            ).fetchone()

            if next_stage is not None:

                connection.execute(
                    """
                    UPDATE matatu_locations
                    SET latitude = ?,
                        longitude = ?,
                        current_stage_sequence = ?,
                        speed = 20
                    WHERE matatu_id = ?
                    """,
                    (
                        next_stage["latitude"],
                        next_stage["longitude"],
                        next_stage["sequence_number"],
                        matatu_id
                    )
                )

        # Stop the matatu
        elif action == "stop":

            connection.execute(
                """
                UPDATE matatu_locations
                SET speed = 0
                WHERE matatu_id = ?
                """,
                (matatu_id,)
            )

        # Start moving again
        elif action == "start":

            connection.execute(
                """
                UPDATE matatu_locations
                SET speed = 20
                WHERE matatu_id = ?
                """,
                (matatu_id,)
            )

        connection.commit()
        connection.close()

        # Check for proximity alerts after movement is saved.
        check_proximity_alerts(matatu_id)

        # Redirect after POST
        return redirect(
            url_for(
                "move_matatu",
                matatu_id=matatu_id
            )
        )

    # Get updated location
    location = connection.execute(
        """
        SELECT * FROM matatu_locations
        WHERE matatu_id = ?
        """,
        (matatu_id,)
    ).fetchone()

    # Get current stage
    current_stage = connection.execute(
        """
        SELECT * FROM stages
        WHERE route_name = ?
        AND sequence_number = ?
        """,
        (
            matatu["route_name"],
            location["current_stage_sequence"]
        )
    ).fetchone()

    connection.close()

    # Display current location
    if current_stage is None:

        current_stage_name = "Starting Point"

        latitude = -1.286389
        longitude = 36.817223

    else:

        current_stage_name = current_stage["name"]

        latitude = current_stage["latitude"]
        longitude = current_stage["longitude"]

    speed = location["speed"]

    if speed == 0:
        movement_status = "Stopped"
    else:
        movement_status = "Moving"

    return f"""
        <!DOCTYPE html>

        <html>

        <head>

            <title>Matatu Simulation</title>

            <style>

                body {{
                    font-family: Arial, sans-serif;
                    max-width: 700px;
                    margin: 50px auto;
                    padding: 20px;
                }}

                .card {{
                    border: 1px solid #ddd;
                    border-radius: 10px;
                    padding: 25px;
                }}

                button {{
                    padding: 12px 20px;
                    margin: 10px 5px 10px 0;
                    font-size: 16px;
                    cursor: pointer;
                }}

                .reset {{
                    background-color: #ddd;
                }}

                .move {{
                    background-color: #333;
                    color: white;
                }}

                .stop {{
                    background-color: #b00020;
                    color: white;
                }}

                .start {{
                    background-color: #16803c;
                    color: white;
                }}

            </style>

        </head>

        <body>

            <div class="card">

                <h1>MATATU SIMULATION</h1>

                <p>
                    Matatu:
                    <strong>{matatu["registration_number"]}</strong>
                </p>

                <hr>

                <h2>Current Location</h2>

                <p>
                    Current Stage:
                    <strong>{current_stage_name}</strong>
                </p>

                <p>
                    Latitude:
                    <strong>{latitude}</strong>
                </p>

                <p>
                    Longitude:
                    <strong>{longitude}</strong>
                </p>

                <p>
                    Speed:
                    <strong>{speed} km/h</strong>
                </p>

                <p>
                    Status:
                    <strong>{movement_status}</strong>
                </p>

                <hr>

                <h2>Trip Controls</h2>

                <!-- Move one stage -->

                <form action="/move-matatu/{matatu_id}" method="POST" style="display:inline;">

                    <input type="hidden" name="action" value="move">

                    <button type="submit" class="move">
                        Move Matatu
                    </button>

                </form>

                <!-- Stop -->

                <form action="/move-matatu/{matatu_id}" method="POST" style="display:inline;">

                    <input type="hidden" name="action" value="stop">

                    <button type="submit" class="stop">
                        Stop Matatu
                    </button>

                </form>

                <!-- Start -->

                <form action="/move-matatu/{matatu_id}" method="POST" style="display:inline;">

                    <input type="hidden" name="action" value="start">

                    <button type="submit" class="start">
                        Start Moving
                    </button>

                </form>

                <!-- Reset -->

                <form action="/reset-matatu/{matatu_id}" method="GET">

                    <button type="submit" class="reset">
                        Reset Trip
                    </button>

                </form>

                <br>

                <a href="/passenger/{matatu_id}">
                    Open Passenger Dashboard
                </a>

            </div>

        </body>

        </html>
    """

@app.route("/reset-matatu/<int:matatu_id>")
def reset_matatu(matatu_id):

    connection = get_db_connection()

    connection.execute(
        """
        UPDATE matatu_locations
        SET latitude = ?,
            longitude = ?,
            current_stage_sequence = ?
        WHERE matatu_id = ?
        """,
        (
            -1.286389,
            36.817223,
            0,
            matatu_id
        )
    )

    connection.commit()
    connection.close()

    return redirect(url_for("move_matatu", matatu_id=matatu_id))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
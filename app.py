"""Small, self-contained ride-request API backed by SQLite."""
import hashlib
import hmac
import math
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, model_validator

Role = Literal["rider", "driver"]
Status = Literal["requested", "accepted", "in_progress", "completed", "cancelled"]
ACTIVE = "('requested','accepted','in_progress')"
PBKDF2_ROUNDS = 600_000
SESSION_SECONDS = 12 * 60 * 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, role TEXT NOT NULL CHECK(role IN ('rider','driver')),
    salt BLOB NOT NULL, password_hash BLOB NOT NULL, online INTEGER NOT NULL DEFAULT 0 CHECK(online IN (0,1))
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash BLOB PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS rides (
    id TEXT PRIMARY KEY, rider_id TEXT NOT NULL REFERENCES users(id), driver_id TEXT REFERENCES users(id),
    pickup_lat REAL NOT NULL, pickup_lon REAL NOT NULL, dropoff_lat REAL NOT NULL, dropoff_lon REAL NOT NULL,
    distance_m INTEGER NOT NULL, fare_cents INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('requested','accepted','in_progress','completed','cancelled')),
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_ride_per_rider ON rides(rider_id)
    WHERE status IN ('requested','accepted','in_progress');
CREATE UNIQUE INDEX IF NOT EXISTS one_active_ride_per_driver ON rides(driver_id)
    WHERE status IN ('accepted','in_progress');
CREATE INDEX IF NOT EXISTS rides_rider ON rides(rider_id, created_at);
CREATE INDEX IF NOT EXISTS rides_driver ON rides(driver_id, created_at);
CREATE INDEX IF NOT EXISTS rides_status ON rides(status, created_at);
"""


def connect():
    db = sqlite3.connect(os.environ.get("RIDE_DB", "rides.sqlite3"), timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


@contextmanager
def database(write=False):
    db = connect()
    try:
        if write:
            # Serialize matching and status changes, including across worker processes.
            db.execute("BEGIN IMMEDIATE")
        yield db
        if write:
            db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@asynccontextmanager
async def lifespan(_):
    with database() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
    yield


app = FastAPI(title="Taxi Road Backend", version="0.1.0", lifespan=lifespan)
bearer = HTTPBearer(auto_error=False)


@app.exception_handler(RequestValidationError)
async def safe_validation_error(_request: Request, error: RequestValidationError):
    # Never echo credential or coordinate values in validation responses.
    details = [{key: item[key] for key in ("loc", "msg", "type")} for item in error.errors()]
    return JSONResponse(status_code=422, content={"detail": details})


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Credentials(Input):
    username: str = Field(min_length=3, max_length=32, pattern=r"^[a-z0-9_]+$")
    password: str = Field(min_length=12, max_length=128, json_schema_extra={"format": "password", "writeOnly": True})


class Registration(Credentials):
    role: Role


class Account(BaseModel):
    id: str
    username: str
    role: Role


class Token(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = SESSION_SECONDS


class Availability(Input):
    online: bool = Field(strict=True)


class Location(Input):
    lat: float = Field(strict=True, ge=-90, le=90, allow_inf_nan=False)
    lon: float = Field(strict=True, ge=-180, le=180, allow_inf_nan=False)


class Trip(Input):
    pickup: Location
    dropoff: Location

    @model_validator(mode="after")
    def distinct_endpoints(self):
        if route_distance(self.pickup, self.dropoff) < 25:
            raise ValueError("Pickup and dropoff must be at least 25 meters apart")
        return self


class Quote(BaseModel):
    distance_m: int
    fare_cents: int
    currency: Literal["USD"] = "USD"


class Ride(Quote):
    id: str
    rider_id: str
    driver_id: str | None
    status: Status
    pickup: Location
    dropoff: Location
    created_at: int
    updated_at: int


class Offer(Quote):
    id: str
    created_at: int


class Transition(Input):
    action: Literal["start", "complete", "cancel"]


def route_distance(a, b):
    lat1, lat2 = math.radians(a.lat), math.radians(b.lat)
    dlat = lat2 - lat1
    dlon = math.radians(b.lon - a.lon)
    arc = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return round(12_742_000 * math.asin(math.sqrt(min(1, max(0, arc)))))


def estimate(trip):
    distance = route_distance(trip.pickup, trip.dropoff)
    return Quote(distance_m=distance, fare_cents=250 + (125 * distance + 500) // 1_000)


def now():
    return int(time.time())


def digest(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)


def token_digest(token):
    return hashlib.sha256(token.encode()).digest()


def unauthorized():
    return HTTPException(401, "Invalid or expired credentials", headers={"WWW-Authenticate": "Bearer"})


def require_user(auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    if auth is None or len(auth.credentials) > 128:
        raise unauthorized()
    with database() as db:
        row = db.execute(
            """SELECT users.id, users.username, users.role FROM users JOIN sessions ON users.id=sessions.user_id
               WHERE sessions.token_hash=? AND sessions.expires_at>?""",
            (token_digest(auth.credentials), now()),
        ).fetchone()
    if row is None:
        raise unauthorized()
    return row


User = Annotated[sqlite3.Row, Depends(require_user)]


def require_role(user, role):
    if user["role"] != role:
        raise HTTPException(403, f"Only {role}s may use this endpoint")


def ride_record(row):
    return Ride(
        id=row["id"], rider_id=row["rider_id"], driver_id=row["driver_id"], status=row["status"],
        pickup=Location(lat=row["pickup_lat"], lon=row["pickup_lon"]),
        dropoff=Location(lat=row["dropoff_lat"], lon=row["dropoff_lon"]),
        distance_m=row["distance_m"], fare_cents=row["fare_cents"],
        created_at=row["created_at"], updated_at=row["updated_at"],
    )


@app.get("/health", tags=["service"])
def health():
    with database() as db:
        db.execute("SELECT id FROM users LIMIT 1").fetchone()
    return {"status": "ok"}


@app.post("/v1/accounts", status_code=201, tags=["authentication"])
def register(body: Registration) -> Account:
    account = Account(id=secrets.token_urlsafe(16), username=body.username, role=body.role)
    salt = secrets.token_bytes(16)
    password_hash = digest(body.password, salt)
    with database(write=True) as db:
        cursor = db.execute(
            "INSERT INTO users (id, username, role, salt, password_hash) VALUES (?,?,?,?,?) ON CONFLICT(username) DO NOTHING",
            (account.id, account.username, account.role, salt, password_hash),
        )
        if cursor.rowcount != 1:
            raise HTTPException(409, "Username is unavailable")
    return account


@app.post("/v1/sessions", tags=["authentication"])
def login(body: Credentials, response: Response) -> Token:
    response.headers["Cache-Control"] = "no-store"
    with database() as db:
        row = db.execute("SELECT id, salt, password_hash FROM users WHERE username=?", (body.username,)).fetchone()
    candidate = digest(body.password, row["salt"] if row else bytes(16))
    stored = row["password_hash"] if row else bytes(32)
    if not hmac.compare_digest(candidate, stored) or row is None:
        raise unauthorized()
    token = secrets.token_urlsafe(32)
    with database(write=True) as db:
        timestamp = now()
        db.execute("DELETE FROM sessions WHERE expires_at<=?", (timestamp,))
        db.execute(
            "INSERT INTO sessions VALUES (?,?,?)", (token_digest(token), row["id"], timestamp + SESSION_SECONDS)
        )
    return Token(access_token=token)


@app.delete("/v1/sessions/current", status_code=204, tags=["authentication"])
def logout(_user: User, auth: Annotated[HTTPAuthorizationCredentials, Depends(bearer)]):
    with database(write=True) as db:
        db.execute("DELETE FROM sessions WHERE token_hash=?", (token_digest(auth.credentials),))
    return Response(status_code=204)


@app.put("/v1/drivers/me/availability", tags=["dispatch"])
def set_availability(body: Availability, user: User) -> Availability:
    require_role(user, "driver")
    with database(write=True) as db:
        db.execute("UPDATE users SET online=? WHERE id=?", (body.online, user["id"]))
    return body


@app.post("/v1/quotes", tags=["rides"])
def quote(body: Trip, user: User) -> Quote:
    require_role(user, "rider")
    return estimate(body)


@app.post("/v1/rides", status_code=201, tags=["rides"])
def request_ride(body: Trip, user: User) -> Ride:
    require_role(user, "rider")
    q = estimate(body)
    ride_id = secrets.token_urlsafe(16)
    with database(write=True) as db:
        if db.execute(f"SELECT 1 FROM rides WHERE rider_id=? AND status IN {ACTIVE}", (user["id"],)).fetchone():
            raise HTTPException(409, "Rider already has an active ride")
        timestamp = now()
        db.execute(
            """INSERT INTO rides VALUES (?,?,NULL,?,?,?,?,?,?,'requested',?,?)""",
            (ride_id, user["id"], body.pickup.lat, body.pickup.lon, body.dropoff.lat, body.dropoff.lon,
             q.distance_m, q.fare_cents, timestamp, timestamp),
        )
        return ride_record(db.execute("SELECT * FROM rides WHERE id=?", (ride_id,)).fetchone())


@app.get("/v1/rides", tags=["rides"])
def list_rides(user: User, limit: Annotated[int, Query(ge=1, le=100)] = 25,
               offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0) -> list[Ride]:
    key = "rider_id" if user["role"] == "rider" else "driver_id"
    with database() as db:
        return [ride_record(row) for row in db.execute(
            f"SELECT * FROM rides WHERE {key}=? ORDER BY created_at DESC, id LIMIT ? OFFSET ?",
            (user["id"], limit, offset),
        )]


@app.get("/v1/rides/{ride_id}", tags=["rides"])
def get_ride(ride_id: str, user: User) -> Ride:
    with database() as db:
        ride = db.execute(
            "SELECT * FROM rides WHERE id=? AND (rider_id=? OR driver_id=?)", (ride_id, user["id"], user["id"])
        ).fetchone()
    if ride is None:
        raise HTTPException(404, "Ride not found")
    return ride_record(ride)


def can_claim(db, driver_id):
    return bool(db.execute("SELECT online FROM users WHERE id=?", (driver_id,)).fetchone()["online"])


def busy(db, driver_id):
    return db.execute(
        "SELECT 1 FROM rides WHERE driver_id=? AND status IN ('accepted','in_progress')", (driver_id,)
    ).fetchone() is not None


@app.get("/v1/dispatch/offers", tags=["dispatch"])
def list_offers(user: User) -> list[Offer]:
    require_role(user, "driver")
    with database() as db:
        if not can_claim(db, user["id"]) or busy(db, user["id"]):
            return []
        rows = db.execute(
            "SELECT id, distance_m, fare_cents, created_at FROM rides WHERE status='requested' ORDER BY created_at, id LIMIT 50"
        )
        return [Offer(**dict(row)) for row in rows]


@app.post("/v1/dispatch/offers/{ride_id}/claim", tags=["dispatch"])
def claim_ride(ride_id: str, user: User) -> Ride:
    require_role(user, "driver")
    with database(write=True) as db:
        if not can_claim(db, user["id"]) or busy(db, user["id"]):
            raise HTTPException(409, "Driver must be online and have no active ride")
        updated = db.execute(
            "UPDATE rides SET driver_id=?, status='accepted', updated_at=? WHERE id=? AND status='requested'",
            (user["id"], now(), ride_id),
        )
        if updated.rowcount != 1:
            raise HTTPException(409, "Offer is no longer available")
        return ride_record(db.execute("SELECT * FROM rides WHERE id=?", (ride_id,)).fetchone())


@app.post("/v1/rides/{ride_id}/transitions", tags=["rides"])
def transition(ride_id: str, body: Transition, user: User) -> Ride:
    with database(write=True) as db:
        row = db.execute(
            "SELECT * FROM rides WHERE id=? AND (rider_id=? OR driver_id=?)", (ride_id, user["id"], user["id"])
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Ride not found")
        role, status = user["role"], row["status"]
        if body.action == "cancel":
            valid = status == "accepted" or (role == "rider" and status == "requested")
            target = "cancelled"
        else:
            if role != "driver":
                raise HTTPException(403, "Only the assigned driver can start or complete a ride")
            before, target = ("accepted", "in_progress") if body.action == "start" else ("in_progress", "completed")
            valid = status == before
        if not valid:
            raise HTTPException(409, f"Cannot {body.action} a ride in state {status}")
        db.execute("UPDATE rides SET status=?, updated_at=? WHERE id=?", (target, now(), ride_id))
        return ride_record(db.execute("SELECT * FROM rides WHERE id=?", (ride_id,)).fetchone())

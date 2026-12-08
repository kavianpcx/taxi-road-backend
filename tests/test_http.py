"""Integration suite against an actual Uvicorn process and temporary database."""
import concurrent.futures
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

TRIP = {"pickup": {"lat": 35.7219, "lon": 51.3347}, "dropoff": {"lat": 35.7011, "lon": 51.3918}}
PASSWORD = "endpoint-test-only-passphrase"
ROOT = Path(__file__).resolve().parents[1]


class RideHTTPTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.stop)
        self.process = None
        self.start()

    def start(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.log = open(Path(self.directory.name) / "server.log", "ab")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=ROOT, env={**os.environ, "RIDE_DB": str(Path(self.directory.name) / "test.sqlite3")},
            stdout=self.log, stderr=subprocess.STDOUT,
        )
        for _ in range(100):
            if self.process.poll() is not None:
                break
            try:
                if self.call("GET", "/health")[0] == 200:
                    return
            except URLError:
                time.sleep(0.05)
        self.fail((Path(self.directory.name) / "server.log").read_text())

    def stop(self):
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.log.close()
            self.process = None

    def call(self, method, path, body=None, token=None):
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, method=method, headers=headers,
                          data=json.dumps(body).encode() if body is not None else None)
        try:
            response = urlopen(request, timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            data = response.read()
            return response.status, json.loads(data) if data else None

    def expect(self, status, *args, **kwargs):
        actual, body = self.call(*args, **kwargs)
        self.assertEqual(status, actual, body)
        return body

    def account(self, username, role="rider"):
        credentials = {"username": username, "password": PASSWORD}
        self.expect(201, "POST", "/v1/accounts", {**credentials, "role": role})
        return self.expect(200, "POST", "/v1/sessions", credentials)["access_token"]

    def online(self, token):
        self.expect(200, "PUT", "/v1/drivers/me/availability", {"online": True}, token)

    def test_auth_validation_and_documentation(self):
        self.expect(401, "GET", "/v1/rides")
        token = self.account("demo_rider")
        self.expect(409, "POST", "/v1/accounts", {"username": "demo_rider", "password": PASSWORD, "role": "driver"})
        self.expect(401, "POST", "/v1/sessions", {"username": "demo_rider", "password": "intentionally-invalid-password"})
        detail = self.expect(422, "POST", "/v1/sessions", {"username": "invalid name", "password": "private"})
        self.assertNotIn("private", json.dumps(detail))
        self.expect(403, "PUT", "/v1/drivers/me/availability", {"online": True}, token)
        self.expect(422, "POST", "/v1/quotes", {"pickup": {"lat": 91, "lon": 0}, "dropoff": TRIP["dropoff"]}, token)
        self.expect(422, "POST", "/v1/quotes", {"pickup": TRIP["pickup"], "dropoff": TRIP["pickup"]}, token)
        self.expect(422, "GET", "/v1/rides?limit=101", token=token)
        spec = self.expect(200, "GET", "/openapi.json")
        self.assertEqual("Taxi Road Backend", spec["info"]["title"])
        self.assertIn("HTTPBearer", spec["components"]["securitySchemes"])
        self.assertIn("/v1/dispatch/offers/{ride_id}/claim", spec["paths"])
        self.expect(204, "DELETE", "/v1/sessions/current", token=token)
        self.expect(401, "GET", "/v1/rides", token=token)

    def test_competing_claims_ownership_and_restarts(self):
        rider = self.account("demo_rider")
        other = self.account("other_rider")
        drivers = [self.account(f"driver_{n}", "driver") for n in range(2)]
        quote = self.expect(200, "POST", "/v1/quotes", TRIP, rider)
        self.assertIsInstance(quote["fare_cents"], int)
        trip = self.expect(201, "POST", "/v1/rides", TRIP, rider)
        self.assertEqual(quote["fare_cents"], trip["fare_cents"])
        path = "/v1/rides/" + trip["id"]
        offer = "/v1/dispatch/offers/" + trip["id"] + "/claim"
        transition = path + "/transitions"
        self.expect(409, "POST", "/v1/rides", TRIP, rider)
        self.expect(404, "GET", path, token=other)
        self.expect(404, "POST", transition, {"action": "cancel"}, other)
        self.assertEqual([], self.expect(200, "GET", "/v1/dispatch/offers", token=drivers[0]))
        self.expect(409, "POST", offer, token=drivers[0])
        for token in drivers:
            self.online(token)
        listing = self.expect(200, "GET", "/v1/dispatch/offers", token=drivers[0])
        self.assertEqual([trip["id"]], [item["id"] for item in listing])
        self.assertNotIn("pickup", listing[0])
        gate = threading.Barrier(2)
        def race(i):
            gate.wait(timeout=10)
            return self.call("POST", offer, token=drivers[i])[0]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(race, range(2)))
        self.assertEqual([200, 409], sorted(result))
        victor, loser = drivers[result.index(200)], drivers[result.index(409)]
        self.expect(404, "GET", path, token=loser)
        self.expect(403, "POST", transition, {"action": "start"}, rider)
        self.expect(409, "POST", transition, {"action": "complete"}, victor)
        self.assertEqual("in_progress", self.expect(200, "POST", transition, {"action": "start"}, victor)["status"])
        self.expect(409, "POST", transition, {"action": "cancel"}, rider)
        self.stop()
        self.start()
        self.assertEqual("in_progress", self.expect(200, "GET", path, token=rider)["status"])
        self.assertEqual("completed", self.expect(200, "POST", transition, {"action": "complete"}, victor)["status"])
        self.assertEqual([trip["id"]], [item["id"] for item in self.expect(200, "GET", "/v1/rides", token=rider)])
        self.assertEqual([], self.expect(200, "GET", "/v1/rides", token=other))
        second = self.expect(201, "POST", "/v1/rides", TRIP, rider)
        self.assertEqual("cancelled", self.expect(200, "POST", "/v1/rides/" + second["id"] + "/transitions",
                                                  {"action": "cancel"}, rider)["status"])

    def test_single_driver_cannot_claim_two_riders_at_once(self):
        riders = [self.account(f"rider_{n}") for n in range(2)]
        driver = self.account("single_driver", "driver")
        self.online(driver)
        rides = [self.expect(201, "POST", "/v1/rides", TRIP, token) for token in riders]
        gate = threading.Barrier(2)
        def race(ride):
            gate.wait(timeout=10)
            return self.call("POST", f"/v1/dispatch/offers/{ride['id']}/claim", token=driver)[0]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(race, rides))
        self.assertEqual([200, 409], sorted(result))
        self.assertEqual(1, len(self.expect(200, "GET", "/v1/rides", token=driver)))
        accepted = rides[result.index(200)]["id"]
        self.assertEqual("cancelled", self.expect(200, "POST", f"/v1/rides/{accepted}/transitions",
                                                  {"action": "cancel"}, driver)["status"])
        remaining = rides[result.index(409)]["id"]
        self.expect(200, "POST", f"/v1/dispatch/offers/{remaining}/claim", token=driver)


if __name__ == "__main__":
    unittest.main()

# Taxi Road Backend

A standalone, local-first ride-request API. This repository contains the backend only; no frontend or mobile app is included. Riders can get a fare estimate and request a ride; online drivers can claim an offer and move the ride through pickup and completion. Built with FastAPI and SQLite. This independent, open-source project is not affiliated with any commercial ride-hailing service.

## Run locally

Requires Python 3.12 (the version used in tests). Open a terminal in this directory:

```sh
python -m venv .venv
source .venv/bin/activate  # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Open [interactive API docs](http://127.0.0.1:8000/docs) or get the [OpenAPI document](http://127.0.0.1:8000/openapi.json). The database initializes on startup and persists across restarts. It defaults to `rides.sqlite3` in the current directory; set the environment variable `RIDE_DB` to use another file. Back up or delete the demo database only after stopping the server.

## API at a glance

| Endpoint | Purpose |
| --- | --- |
| `GET /health` | Check that the server and database are available |
| `POST /v1/accounts` | Register a demo rider or driver |
| `POST /v1/sessions` | Log in and obtain a bearer token |
| `POST /v1/quotes`, `POST /v1/rides` | Estimate a fare and request a ride as a rider |
| `PUT /v1/drivers/me/availability` | Mark yourself online or offline as a driver |
| `GET /v1/dispatch/offers`, `POST /v1/dispatch/offers/{ride_id}/claim` | Find and claim available rides as a driver |
| `GET /v1/rides`, `GET /v1/rides/{ride_id}` | View your own ride history or a single ride |
| `POST /v1/rides/{ride_id}/transitions` | Start, complete, or cancel a ride you're part of, when allowed |
| `DELETE /v1/sessions/current` | Revoke your current token |

Send `Authorization: Bearer <token>` for authenticated endpoints. The interactive docs can set this header for you.

## Try a trip in the docs

1. Call `POST /v1/accounts` once with a test rider username and once with a test driver username. Use distinct usernames and passwords of at least 12 characters. Avoid real personal information.
2. Log each account in with `POST /v1/sessions`. In Swagger UI, click **Authorize** and paste the raw token of the account playing the current step.
3. As the rider, call `POST /v1/quotes`, then `POST /v1/rides`. Both accept the following body:
   
   ```json
   {
     "pickup": {"lat": 35.7219, "lon": 51.3347},
     "dropoff": {"lat": 35.7011, "lon": 51.3918}
   }
   ```
4. As the driver, put `{"online": true}` to `/v1/drivers/me/availability`, then fetch `GET /v1/dispatch/offers`. Claim an offer with `POST /v1/dispatch/offers/{ride_id}/claim`.
5. Still as the assigned driver, post `{"action": "start"}` and then `{"action": "complete"}` to `/v1/rides/{ride_id}/transitions`. Both accounts can see their trip in `GET /v1/rides`.
6. Use `DELETE /v1/sessions/current` to revoke the token. Tokens expire after 12 hours.

| Current state | Action | Who | Result |
| --- | --- | --- | --- |
| requested | claim | available driver | accepted |
| requested | cancel | owning rider | cancelled |
| accepted | start | assigned driver | in_progress |
| accepted | cancel | owning rider or assigned driver | cancelled |
| in_progress | complete | assigned driver | completed |

Completed and cancelled rides are final. A rider can have one active ride at a time; a driver can have one accepted or in-progress ride at a time. SQLite transactions and unique indexes enforce these invariants even under concurrent API calls. An offer reveals neither the rider's identity nor their coordinates before assignment.

## Tests

```sh
python -m unittest discover -s tests -v
```

The tests start a real local HTTP server on an ephemeral port with a disposable SQLite database. They cover authentication and logout, input validation, documentation, ownership, cancellation, transitions, two different claim races, and persisting a ride and its session through a server restart.

## Demo limits

Fares use straight-line distance, a 250¢ base, and 125¢ per km rounded to whole cents. They are simulated USD estimates only: there is no routing, payment, real-world dispatch, live tracking, geography-based matching, identity verification, or deployment. Accounts are self-registered and the server is intended for loopback use. Before any internet-facing deployment, add TLS, authentication and registration rate limits, appropriately protected driver onboarding, secret/data management, operational monitoring, and a retention and backup plan.

## Contributing

Fork the repository, create a branch, and open a pull request that explains the change and how you tested it. If you change request or response behavior, update the HTTP tests and the example above. Use synthetic accounts and a disposable local database; don't commit credentials, real location data, or SQLite files.

## License

[MIT](LICENSE).

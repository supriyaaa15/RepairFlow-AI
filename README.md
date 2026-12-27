# RepairFlow AI

RepairFlow AI is a text simulation of repair-visit confirmation and scheduling for the Shramii AI/ML internship assignment. The current implementation includes the mock databases, scheduling functions, keypad simulator, and bilingual detail extraction.

## Local setup

Run from the repository root in PowerShell. Python 3.11 is preferred. If uv and Python 3.11 are already available, use `uv venv --python 3.11 .venv`. Otherwise use `py -3.11 -m venv .venv` when the launcher finds Python 3.11, or use the available Python with the command below. Skip creation if `.venv` exists.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

Fill `DATABASE_URL` with an authorized PostgreSQL connection string for a database where the role can create project schemas. Add `GROQ_API_KEY` and `LANGSMITH_API_KEY` locally for the provider smoke checks. Keep the `.env` file private. Seeding and tests require only the two database connections.

Start Docker Desktop in Linux container mode and run:

```powershell
docker --context desktop-linux compose up -d mongo
.\.venv\Scripts\python.exe check_setup.py
```

MongoDB uses a named volume and listens on `127.0.0.1:27017` for this local mock demo. Use `--only postgres`, `--only mongo`, `--only groq`, or `--only langsmith` to check an individual service. The Groq check compares structured fields for two mock replies. The LangSmith check submits and reads back one mock trace in the configured project. Any missing credential or failed check produces a nonzero exit code.

## Seed, schedule, and test

```powershell
.\.venv\Scripts\python.exe -m repairflow seed
.\.venv\Scripts\python.exe -m repairflow schedule
.\.venv\Scripts\python.exe -m repairflow handoffs
.\.venv\Scripts\python.exe -m pytest -q
```

The seed creates 10 held visits, 3 technicians, 15 one-hour slots, and 4 consenting waitlist entries in `repairflow_demo`. Repeating the seed for the same service date preserves mutations. `seed --reset` explicitly replaces the mock PostgreSQL data in that schema, for example after the service date advances. Run a reset when the simulator is idle. Existing MongoDB audit records are preserved, and PostgreSQL continues the visit ID sequence. Tests create and clean up their own disposable PostgreSQL schemas and MongoDB collections.

PostgreSQL owns bookings, customer contact preferences, and call event IDs, where constraints and transactions protect the schedule. To run the [technician schedule query](sql/tomorrow_schedule.sql) directly, set the SQL session's `search_path` to `repairflow_demo`. The query shows held and review visits with `dispatch_ready = false`. The demo uses 09:00–14:00 in Asia/Kolkata, with one active visit per customer per service day. Rescheduling uses an explicit replacement slot on the same day. Cancelled rows remain available as history.

Cancellation and successful moves try to fill the released slot with the earliest matching waitlist entry in the same transaction. Eligible customers must have opted in to automatic booking for that hour, have no opt-out, and have no active booking that day. The customer whose visit just changed is excluded from its released slot. Recording an opt-out leaves any existing reservation in place.

MongoDB stores a flexible snapshot of each call with transcript turns, extracted JSON, decision logs, and handoff details. To find review cases, run the following in the MongoDB database named by `MONGODB_URI`:

```javascript
db.call_runs.find({ "handoff.required": true }, { visit_id: 1, handoff: 1 })
```

## Simulate a call

```powershell
.\.venv\Scripts\python.exe -m repairflow call --response 7 --response
.\.venv\Scripts\python.exe -m repairflow call --response 1 --response 'Actually, I will not be home'
.\.venv\Scripts\python.exe -X utf8 -m pytest -q -s tests/test_extraction.py -k live --live-groq
```

Each `--response` adds one mock turn. A final `--response` with no value simulates no answer. Use `--language hi` for Hindi prompts and `--visit-id` with an existing mock visit ID to save an attempt to PostgreSQL and MongoDB. Omitting the visit ID previews the JSON. Keypad-only previews require no provider key. The agents gather intent and details while the booking stays unchanged.

Free-text extraction uses `GROQ_MODEL` and `GROQ_API_KEY`. Its output preserves the original message and separates the stated time phrase from its precision. Even an explicit time is a preference the scheduler must validate. Ordinary pytest runs use mocked model responses. The [JSONL samples](data/training.jsonl) use the same extraction schema and are examples for submission.

## Troubleshooting

- **PostgreSQL rejects the connection string.** Use one `DATABASE_URL=` assignment followed by the URI, with the database name in the URI path. The read-only check verifies the requested database after authenticating.
- **LangSmith returns HTTP 403.** Match `LANGSMITH_ENDPOINT` to the workspace region. This project's workspace is in AWS US, so `LANGSMITH_ENDPOINT=https://aws.api.smith.langchain.com` resolved its 403. For another workspace, use its endpoint and set `LANGSMITH_WORKSPACE_ID` if the key requires it. [LangSmith regional endpoints](https://docs.langchain.com/langsmith/javascript/managed-agents-deploy#select-a-saas-region)

See [the engineering log](docs/engineering-log.md) and [interview preparation](docs/interview.md) for milestone decisions and review notes.

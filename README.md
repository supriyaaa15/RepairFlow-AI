# RepairFlow AI

RepairFlow AI is a text simulation of repair-visit confirmation and scheduling for the Shramii AI/ML internship assignment. LangGraph connects the keypad simulator, bilingual extraction, deterministic scheduling, grounded FAQ answers, and audit persistence.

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

The seed creates 10 held visits, 3 technicians, 15 one-hour slots, and 4 consenting waitlist entries in `repairflow_demo`. Repeating the seed for the same service date preserves mutations. `seed --reset` explicitly replaces the mock bookings and call events in that schema, for example after the service date advances. Run a reset when the simulator is idle. The attempt ledger and MongoDB snapshots retain historical results, and PostgreSQL continues the visit ID sequence. Tests create and clean up their own disposable PostgreSQL schemas and MongoDB collections.

PostgreSQL owns bookings, customer contact preferences, and call event IDs, where constraints and transactions protect the schedule. To run the [technician schedule query](sql/tomorrow_schedule.sql) directly, set the SQL session's `search_path` to `repairflow_demo`. The query shows held and review visits with `dispatch_ready = false`. The demo uses 09:00–14:00 in Asia/Kolkata, with one active visit per customer per service day. Rescheduling uses an explicit replacement slot on the same day. Cancelled rows remain available as history.

Cancellation and successful moves try to fill the released slot with the earliest matching waitlist entry in the same transaction. Eligible customers must have opted in to automatic booking for that hour, have no opt-out, and have no active booking that day. The customer whose visit just changed is excluded from its released slot. Recording an opt-out leaves any existing reservation in place.

MongoDB stores a flexible snapshot of each call with transcript turns, extracted JSON, decision logs, and handoff details. To find review cases, run the following in the MongoDB database named by `MONGODB_URI`:

```javascript
db.call_runs.find({ "handoff.required": true }, { visit_id: 1, handoff: 1 })
```

## Dashboard demo

```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py --server.address 127.0.0.1
```

Open `http://127.0.0.1:8501`. The overview, schedule, waitlist, review queue and audit log use the configured PostgreSQL and MongoDB services. Free-text calls require Groq. All customer information, policies and prices are fictional.

For a fresh demonstration, check **I confirm the RepairFlow demo reset** in the sidebar and click **Reset demo seed**. The reset replaces only the mock SQL seed and call events in `repairflow_demo`, while retaining the attempt ledger and MongoDB snapshots. New visits receive new IDs, so an old attempt still refers to its historical visit. The current queue hides handoffs from previous seeds. Use **Include archived attempts** in the audit tab to view them.

Choose any eligible appointment and load a preset before clicking **Run workflow**. Presets fill only the response script. For **Requested slot is full**, choose an appointment after 9 AM on a date when all 9 AM slots are occupied. The dashboard checks this condition against the schedule. Cancelled and opted-out appointments remain visible with submission disabled. Changing appointments clears the previous result. **Custom responses** accepts one reply per line, and `[no answer]` simulates silence. Submitting the same visit, language and replies twice in a row keeps the existing result. Use **Retry the same attempt** after an audit or verification error.

The review queue shows one row per unresolved flagged attempt. **Pending review attempts** counts those same rows, so one visit may contribute more than once. If a vague time stays unresolved, the original slot remains reserved in review with dispatch withheld.

### Admin Operations · Phase 1

For an existing demo schema, install the manual audit ledger without reseeding:

```powershell
.\.venv\Scripts\python.exe -m repairflow init-admin
```

Open **Admin Operations**, select a pending attempt, and read the original transcript beside the current booking. Select an allowed action and enter an operator reason. A current, version-matched booking hold can be confirmed, cancelled, or moved to an available slot on its original service day. Acknowledgement closes an informational, stale, or legacy nonurgent case without changing the booking. Legacy cases without a recorded hold version cannot change bookings in this phase. An active urgent case cannot be acknowledged. Unresolved urgency or an opt-out blocks confirmation and rescheduling. Cancellation requires a reason and still uses the existing waitlist rules.

The booking change and the manual action commit together. The original SQL attempt and MongoDB snapshot stay intact. Manual actions appear in **Audit log** and remain after a demo reset. Use this mock-only panel locally.

To demonstrate a successful confirmation after a reset, choose **Custom responses** and **Mock customer 01**. Submit these two lines, then run **Confirms, then unavailable**, **Unknown repair cost**, and **Stop future calls** on eligible appointments of your choice. Finish by showing the review queue and the expandable audit detail. To demonstrate urgent escalation, also run **Burning smell**.

```text
1
The washer leaks. Landmark: Blue Gate. Please come at 9 AM.
```

Rescheduling an existing visit asks for a supported time on its original service day. A request such as `Kal nahi aa sakta, parso 11 baje bhej do.` records unavailability, the date wording, and the time wording. Explicit date references that the workflow cannot verify against the original day go to review with the reservation held. The conversation uses facts from the current attempt, accepts corrected preferences, and avoids repeating questions it has already asked.

Keypad 3 opens with the original-service-day time question in either agent language. A separate reply such as `10` during rescheduling is saved as an ambiguous time. It keeps the earlier date in effect and cannot select a slot. When that date needs review, the transcript explains the service-day limit in the selected language.

The complete preset and reset check is `pytest -q tests/test_dashboard.py` with the project environment active.

## Simulate a call from the CLI

```powershell
.\.venv\Scripts\python.exe -m repairflow call --response 7 --response
.\.venv\Scripts\python.exe -m repairflow call --visit-id 1 --response 1 --response 'Actually, I will not be home'
.\.venv\Scripts\python.exe -X utf8 -m pytest -q tests/test_workflow.py tests/test_extraction.py -k live --live-groq
```

Each `--response` adds one mock turn. A final `--response` with no value simulates no answer. `--language hi` uses Hindi prompts. A call without a visit ID previews the conversation in JSON. `--visit-id` runs the transactional scheduling workflow on the mock booking. Replace `1` with an ID from the `schedule` command after a reset. Keypad-only calls bypass Groq. To retry a workflow after an audit error, repeat the exact visit, language, and responses with `--attempt-id` set to the UUID printed by the first run.

Free-text extraction uses `GROQ_MODEL` and `GROQ_API_KEY`. Its output preserves the original message and separates the stated time phrase from its precision. Even an explicit time is a preference the scheduler must validate. Ordinary pytest runs use mocked model responses. The [JSONL samples](data/training.jsonl) use the same extraction schema and are examples for submission.

### Decision flow and replay

```mermaid
flowchart LR
    Load[Load attempt or check contact preference] -->|new call| Call[Calling agent]
    Call -->|free text| Detail[Detail agent]
    Detail -->|more replies| Call
    Call -->|keypad or no answer| Decision[Decision and SQL transaction]
    Detail -->|replies exhausted| Decision
    Load -->|contact skipped| Decision
    Decision --> Audit[MongoDB audit]
    Decision --> Handoff[Human review queue]
    Detail -->|question| FAQ[Retrieve and verify FAQ answer]
    FAQ --> Decision
    Load -->|exact replay| Saved[Reuse saved outcome and retry audit]
```

An opt-out stops future automated calls and preserves the reservation on its own. An explicit, unambiguous cancellation combined with an opt-out commits both actions. Urgent or contradictory replies keep the reservation under review while the opt-out still takes effect. The scheduler uses the keypad and clear customer wording to authorize changes. A move requires one exact one-hour window on the service day and a free technician. If several technicians are available, the scheduler picks the first in slot order. An unresolved correction, vague time, or full window keeps the original slot reserved with dispatch withheld.

All eight mandatory scenarios have end-to-end coverage. A general repair-cost question retrieves only supported context, abstains when the requested quote is unavailable, and adds the case to human review while preserving the booking. The audit records the original question, retrieved IDs, accepted source ID, answer, and abstention reason. Urgency and explicit opt-out come before FAQ handling.

### FAQ and fictional price list

The [knowledge base](data/knowledge.json) holds six mock policies and prices with stable source IDs. Lexical retrieval matches complete English, Hindi, and Romanized Hindi phrases after Unicode normalization and ranks them by phrase length. Unlisted paraphrases can miss, and overlapping topics cause conservative abstention.

Groq receives eligible retrieved entries and the original question in a structured prompt. A price alias must be the subject of the question. The inspection fee applies to the inspection visit, and the washer drain-filter cleaning rate applies to explicitly requested labor. Parts costs and total repair estimates go to human assistance. Python requires the retrieved source ID and its approved localized wording, and rejects changes to amounts or wording. All listed prices and policies are fictional.

```powershell
.\.venv\Scripts\python.exe -m repairflow call --visit-id 1 --response 'What is the inspection fee?'
.\.venv\Scripts\python.exe -m repairflow call --visit-id 1 --response 'How much will the repair cost?'
.\.venv\Scripts\python.exe -X utf8 -m pytest -q -s tests/test_knowledge.py -k live --live-groq
.\.venv\Scripts\python.exe -X utf8 -m pytest -q -s tests/test_workflow_traces.py --live-groq
```

The trace test uses disposable database data, writes a successful FAQ workflow, forces a technical exception in a separate MongoDB audit node, and checks both root runs remotely. Business abstention is an expected committed outcome. The controlled failure throws an exception after the SQL result is committed. Trace links use the configured AWS US workspace.

The two current traces use workspace-only links. For reviewers without workspace access, include redacted screenshots or exported trace evidence showing each run ID, the root result, and the relevant FAQ or audit span. The failed trace includes local traceback paths that should be redacted before sharing. LangSmith public sharing makes the linked run accessible to anyone with the link. [LangSmith trace sharing](https://docs.langchain.com/langsmith/manage-trace)

PostgreSQL commits the attempt result, call events, and any scheduling change together. Two requests using the same attempt ID compete for a unique row, and a different request with that ID is rejected. Distinct calls for the same visit compare its row version under lock before changing the booking. A stale call queues review and preserves the newer booking. MongoDB is written after the SQL commit. A failed MongoDB write is reported in `audit_errors`, and an identical retry rebuilds the snapshot from the committed SQL result, even after a customer has opted out. If the SQL result cannot be verified, the CLI reports `database_error`; retry with the same attempt ID. Concurrent requests may both reach the model before one wins the SQL claim. There is no automatic work after a process exits, and the operator queue does not provide interactive resume. Set `LANGSMITH_TRACING=true` with the existing LangSmith settings to trace the compiled graph.

## Troubleshooting

- **PostgreSQL rejects the connection string.** Use one `DATABASE_URL=` assignment followed by the URI, with the database name in the URI path. The read-only check verifies the requested database after authenticating.
- **LangSmith returns HTTP 403.** Match `LANGSMITH_ENDPOINT` to the workspace region. This project's workspace is in AWS US, so `LANGSMITH_ENDPOINT=https://aws.api.smith.langchain.com` resolved its 403. For another workspace, use its endpoint and set `LANGSMITH_WORKSPACE_ID` if the key requires it. [LangSmith regional endpoints](https://docs.langchain.com/langsmith/javascript/managed-agents-deploy#select-a-saas-region)

See [the engineering log](docs/engineering-log.md) and [interview preparation](docs/interview.md) for milestone decisions and review notes.

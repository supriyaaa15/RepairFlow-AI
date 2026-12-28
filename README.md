# RepairFlow AI

![Python](https://img.shields.io/badge/Python-3776AB?logo=python&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-orchestration-24634B)
![LangChain](https://img.shields.io/badge/LangChain-1C3C3C?logo=langchain&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![MongoDB](https://img.shields.io/badge/MongoDB-146946?logo=mongodb&logoColor=white)
![Streamlit](https://img.shields.io/badge/Streamlit-dashboard-FF4B4B?logo=streamlit&logoColor=white)

RepairFlow AI is a local, text-based repair-visit simulator for the Shramii AI/ML internship assignment. It processes keypad and multilingual customer replies, makes guarded scheduling decisions, answers questions from a fictional repair FAQ, and records the outcome for audit and human review. All customer data, prices, and policies are mock data.

[Quick start](#quick-start) · [Architecture](#architecture) · [Scenario outcomes](#verified-assignment-scenarios) · [Tests and traces](#tests-and-traces) · [Submission assets](#submission-assets)

### Key features

- Scripted keypad and free-text calls in Streamlit or the CLI, with English, Hindi, and Romanized Hindi extraction.
- Same-day confirmation, cancellation, and rescheduling with PostgreSQL slot protection and consent-based waitlist promotion.
- Grounded FAQ responses, opt-out enforcement, urgent handoffs, and audited operator resolutions.

## Quick start

Use PowerShell from the repository root. The project was verified with Python **3.13.1**, PostgreSQL **17**, and MongoDB **8.0**. Python 3.11 is the preferred setup when available. PostgreSQL runs separately. Docker Desktop in Linux-container mode supplies MongoDB through [compose.yaml](compose.yaml).

1. Prepare the environment. Skip virtual environment creation if `.venv` already exists.

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   .\.venv\Scripts\python.exe -m pip check
   if (-not (Test-Path .env)) { Copy-Item .env.example .env }
   notepad .env
   ```

2. Configure the local `.env` using [.env.example](.env.example). Keep the completed file private.

   | Setting | Use |
   | --- | --- |
   | `DATABASE_URL` | Authorized PostgreSQL connection URL for a database where your role can create project schemas. |
   | `MONGODB_URI` | Defaults to `mongodb://127.0.0.1:27017/repairflow` in the example. |
   | `GROQ_API_KEY`, `GROQ_MODEL` | Live free-text extraction and FAQ generation. The configured default is `openai/gpt-oss-20b`. |
   | `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT`, `LANGSMITH_TRACING` | Enable remote tracing with the configured workspace. Set `LANGSMITH_TRACING=false` when tracing is unnecessary. |
   | `LANGSMITH_ENDPOINT`, `LANGSMITH_WORKSPACE_ID` | Match the workspace when required. The verified AWS US API endpoint is `https://aws.api.smith.langchain.com`. |

3. Start MongoDB, check the database connections, seed the mock schedule, and launch Streamlit.

   ```powershell
   docker --context desktop-linux compose up -d mongo
   .\.venv\Scripts\python.exe check_setup.py --only postgres
   .\.venv\Scripts\python.exe check_setup.py --only mongo
   .\.venv\Scripts\python.exe -m repairflow seed
   .\.venv\Scripts\python.exe -X utf8 -m streamlit run app.py --server.address 127.0.0.1
   ```

   Open `http://127.0.0.1:8501`. Use `docker compose up -d mongo` if your active context already points to the Linux engine. Run `check_setup.py` without a filter to check all four services once both provider keys are configured.

The seed creates 10 held visits, 3 technicians, 15 slots, and 4 consenting waitlist entries in `repairflow_demo` for tomorrow in Asia/Kolkata. A same-day seed preserves changes. To enable Admin Operations on an existing schema, run `.\.venv\Scripts\python.exe -m repairflow init-admin`. The dashboard's **Reset demo seed** action requires explicit confirmation and replaces the mock bookings and call events. It retains the attempt ledger, manual actions, and MongoDB snapshots.

### Run a scenario

Select an eligible visit and a preset, or enter one custom reply per line. Use `[no answer]` for silence. For **Requested slot is full**, choose a visit at another hour on a day when every 9 AM slot is occupied. The dashboard checks this precondition.

```powershell
.\.venv\Scripts\python.exe -m repairflow schedule
.\.venv\Scripts\python.exe -X utf8 -m repairflow call --response 7
```

The example call previews the conversation. Add `--visit-id` with an ID from the schedule to run the transactional workflow. Repeat `--response` for follow-up turns, and use `--language hi` for Hindi agent prompts. For an identical retry, supply the original `--attempt-id`.

## Architecture

**Stack.** Python, LangGraph for orchestration, LangChain and Groq for structured model calls, Pydantic for response validation, PostgreSQL/Psycopg for transactions, MongoDB/PyMongo for snapshots, Streamlit for the UI, LangSmith for traces, and pytest for verification.

### Implemented workflow

![Implemented RepairFlow AI workflow for text simulation, scheduling, and audit](docs/diagrams/repairflow_implemented_workflow.svg)

| Agent | Responsibility |
| --- | --- |
| Calling agent | Runs the text simulation and handles keypad input, including invalid input and silence. |
| Detail extraction agent | Extracts issue, landmark, time preference, availability, urgency, and opt-out signals from text. Keeps the customer's wording and flags ambiguity. |
| Scheduling decision agent | Checks consent, the current booking, urgency, and slot availability before changing PostgreSQL state or routing to review. |

[LangGraph](repairflow/workflow.py) loads the visit and checks for replay or suppressed contact. Keypad turns bypass the model. Free-text turns go to extraction, with eligible FAQ questions routed through retrieval. The decision node commits the result and call events in PostgreSQL. The audit or handoff path then saves the conversation snapshot in MongoDB.

### Proposed voice integration

![Proposed RepairFlow AI integration for production voice calls](docs/diagrams/repairflow_proposed_integration.svg)

A production voice adapter could turn inbound call events and speech transcripts into workflow inputs and render replies through speech synthesis. The repository runs text simulation. Voice transport, speech recognition, and synthesis are outside this implementation.

**Proposed failure handling**

| Failure | Proposed response |
| --- | --- |
| Webhook delivery | Verify the provider signature and acknowledge only after durably accepting the event. Let the provider retry transient failures with bounded backoff. |
| Duplicate or out-of-order events | Deduplicate by provider event ID, map the call to a stable attempt ID, and check turn order before acting. Replay committed results for identical requests. |
| Uncertain speech recognition | Ask the caller to repeat or confirm critical details. Offer keypad input where applicable. Route unresolved or contradictory replies to human review and hold the booking. |
| Provider outage | Use bounded retries for transient failures. Keep the reservation, record the interruption, and offer a human follow-up through an available channel only when contact is permitted. |
| Database failure | Withhold booking confirmation until the PostgreSQL commit is verified. Retry with the original attempt ID when the result is uncertain. If MongoDB fails after commit, reconcile the audit by replaying the committed result. |
| Human fallback | Hand off urgent or repeatedly unclear cases with the transcript, confidence signals, and booking state. Keep dispatch withheld until the case is resolved and respect opt-outs. |

## Data and scheduling guarantees

| Store | Demonstration schema |
| --- | --- |
| PostgreSQL | [Base schema](sql/schema.sql) for customers, technicians, slots, visits, waitlist entries, call responses, and workflow attempts. [Admin ledger](sql/admin_actions.sql) for operator decisions. |
| MongoDB | `call_runs` stores an immutable snapshot per attempt ID with transcript, extractions, decisions, and original handoff metadata. |

Run the [tomorrow schedule query](sql/tomorrow_schedule.sql) in a PostgreSQL session with `SET search_path TO repairflow_demo;`, or use `python -m repairflow schedule` from the project environment. It shows each technician's noncancelled appointments for tomorrow in Asia/Kolkata and marks only confirmed visits as dispatch-ready.

In the MongoDB database selected by `MONGODB_URI`, list recorded handoffs with:

```javascript
db.call_runs.find({ "handoff.required": true }, { visit_id: 1, handoff: 1 })
```

The CLI equivalent is `python -m repairflow handoffs`. This is a historical query. The dashboard's Admin Operations queue uses unresolved SQL attempts for the current seed.

- **Capacity.** One-hour slots start from 09:00 through 13:00. Partial unique indexes enforce one noncancelled visit per slot and one per customer per service day. Held and review visits reserve capacity.
- **Concurrency.** The scheduling transaction locks the visit and customer, checks the visit version, and coordinates slot claims. Cancellation and a successful move attempt to promote the earliest eligible waitlist entry in the same transaction. Promotion checks preferred hours, consent, opt-out, and existing bookings.
- **Recovery.** PostgreSQL commits scheduling, call events, and the attempt result together. MongoDB audit recovery requires an identical retry with the original attempt ID, visit ID, language, and replies. The retry reuses the committed result and can restore the snapshot without repeating the booking change. Different inputs with the same attempt ID are rejected. There is no automatic background recovery after the process exits.

### Human review and manual audit

**Admin Operations** shows the original transcript, review reason, and current booking. Available actions include confirmation, cancellation, same-day rescheduling, and acknowledgement. Each requires an operator reason. Booking changes require a current, version-matched hold. Eligible informational, stale, and legacy cases can be acknowledged without changing a booking. An unresolved urgent review or an opted-out customer blocks confirmation and rescheduling.

The automated detail agent requests the appliance problem, nearby landmark, and preferred time for confirmation or rescheduling. Follow-ups ask for missing details and keep facts collected earlier in the same conversation. The existing slot remains reserved if required details stay missing.

The booking change and the manual audit row commit together. A resolution is unique per attempt, and repeating the same action ID reuses its result. The original SQL attempt and MongoDB snapshot stay intact. Demo resets preserve manual audit records.

## Verified assignment scenarios

The [compiled-workflow tests](tests/test_workflow.py) and [dashboard tests](tests/test_dashboard.py) cover the eight scenarios using isolated mock data.

| Scenario | Verified outcome |
| --- | --- |
| Invalid keypad input `7` | `invalid_key`. The reservation stays held. |
| No answer | `no_answer`. The reservation stays held. |
| Confirms, then says they are unavailable | `clarification_required`. The original slot stays reserved in review with dispatch withheld. |
| Vague time such as “after lunch” | `clarification_required`. The agent asks for an exact time and keeps the original slot in review. |
| Requested slot is full | `slot_unavailable`. The original slot stays reserved in review. |
| Burning smell | `human_review` with urgent priority and a safety message. The visit stays reserved with dispatch withheld. |
| Unknown repair price | `faq_abstained`. The workflow offers human assistance, quotes no price, and keeps the booking as it was. |
| Stop future calls | `opted_out`. Future automated contact is suppressed while the reservation stays held. |

### Retrieval and grounding

The [fictional knowledge base](data/knowledge.json) uses normalized phrase matching across English, Hindi, and Romanized Hindi. The workflow checks whether a retrieved entry covers the question before generation. Python accepts the generated answer only when its source ID and localized wording match the approved entry. Inspection fees and listed labor are scoped separately. Unknown parts costs, total estimates, weak matches, and unsupported generations lead to abstention rather than a fabricated quote.

## Tests and traces

```powershell
.\.venv\Scripts\python.exe -X utf8 -m pytest -q
.\.venv\Scripts\python.exe -X utf8 -m pytest -q tests/test_workflow.py -k live_groq_workflow --live-groq
```

The latest standard suite recorded **147 passed and 12 opt-in checks skipped**. The last focused live workflow run recorded **4 passed**. Standard integration tests use disposable PostgreSQL schemas and MongoDB collections. The [engineering log](docs/engineering-log.md) records the test scope and manual verification.

| Public LangSmith trace | Outcome |
| --- | --- |
| [Successful workflow · 4.79 seconds](https://aws.smith.langchain.com/public/d7f0bafd-908a-4041-ac05-98c69ecaee9d/r/01a2bada-1df0-760d-b7ac-6eb2fbb471cf?start_time=2026-12-28T04%3A13%3A06.417324Z) | Contradictory customer availability, followed by human handoff. |
| [Failed workflow · 5.52 seconds](https://aws.smith.langchain.com/public/610ea336-4402-4ce5-8ac0-78b15028e11a/r/f10ca7fc-968c-4e83-adc2-4476a05a96ae?start_time=2026-12-27T05%3A01%3A02.660792Z) | Controlled MongoDB audit failure after SQL commit. |

## Repository layout

```text
app.py              Streamlit dashboard
check_setup.py      service smoke checks
compose.yaml        local MongoDB service
repairflow/         agents, workflow, scheduling, admin operations, and CLI
sql/                schema, manual audit ledger, and technician schedule query
data/               fictional FAQ and 10 JSONL training examples
tests/              workflow, storage, scheduling, dashboard, and live checks
docs/               engineering log and interview notes
```

The **10 JSONL examples** in [data/training.jsonl](data/training.jsonl) are illustrative training data. No model fine-tuning was performed.

## Limitations and future improvements

The simulator works within the original service day. The multilingual retriever relies on curated phrases and can miss paraphrases. The dashboard is a local, mock-only tool. Admin Operations covers review resolution and auditing. Proposed production improvements include the voice adapter, operational access controls, and monitoring for audit delivery.

## Submission assets

- [GitHub repository](https://github.com/supriyaaa15/RepairFlow-AI)
- [Demo video (2 minutes 50 seconds)](https://drive.google.com/file/d/1qe-lpjZgzCAZ00BZnk3EkUZPV-TkeQTL/view?usp=sharing)

See the [engineering log](docs/engineering-log.md) and [interview preparation](docs/interview.md) for implementation decisions and review notes.

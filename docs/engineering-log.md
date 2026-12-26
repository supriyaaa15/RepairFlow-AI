# Engineering log

## Milestone 1 — Environment and repository setup

- Initialized `main` in the empty RepairFlow folder. The sandbox account required a per-command Git ownership exception. Global Git configuration was left alone.
- Found Python 3.13.1. Python 3.11 and uv were unavailable in the checked locations. Use an isolated project environment and retain Python 3.11 as the preferred setup for an installation where it is already available.
- Installed the core dependencies in `.venv` on Python 3.13.1. `pip check` passed, pytest 9.2.0 started, and LangGraph's `InMemorySaver` imported. Docker Engine 29.2.1 started `mongo:8.0` with a loopback port and project-owned volume.
- Removed a duplicate `DATABASE_URL=` assignment from the ignored local setting. The authenticated read-only query confirmed the requested database on PostgreSQL 17. MongoDB ping and both live Groq examples passed. Fresh imports completed with the installed SDK versions, so no pin changes were needed for import performance.
- LangSmith's public info endpoint responded while authenticated requests returned 403. Setting `LANGSMITH_ENDPOINT=https://aws.api.smith.langchain.com` matched the AWS US workspace and restored trace submission and retrieval. Migrated readback to `client.runs.retrieve()` with the project ID and the `OUTPUTS` field. Verified compatibility against LangSmith 0.18.3 and made it the minimum SDK version. [Run retrieval migration guide](https://docs.langchain.com/langsmith/smithdb-sdk-migration-runs#runs-retrieve)
- Candidate for semantic RAG is FastEmbed with multilingual MiniLM-L12-v2. Its listed model download is about 220 MB plus the ONNX Runtime and tokenizer packages. First setup includes the model fetch. Cached inference can rank the tiny FAQ on CPU in memory. Check English, Devanagari, and Romanized Hindi paraphrases before adopting it. If the download or accuracy is unreliable, use bilingual FAQ aliases and exact scope checks. Either path returns a stored answer only when the FAQ or price entry supports the question. [FastEmbed model sizes](https://qdrant.github.io/fastembed/examples/Supported_Models/)
- Carry forward an in-memory handoff with persisted review records, row-level locking and a real concurrent claim test, lightweight idempotent MongoDB logging with explicit errors, and a Streamlit dashboard after core tests. Urgent replies require customer-facing safety guidance and priority handoff. Production audit recovery belongs in the integration page.

## Milestone 2 — Database and scheduling foundation

- Bootstrapped `repairflow_demo` with 10 held visits, 3 technicians, 15 slots, and 4 waitlist entries. The same-day seed is idempotent. Tests create and remove isolated namespaces.
- Fixed-hour slot constraints and partial unique indexes protect active slot and customer-day ownership. Row locks serialize overlapping claims. Cancelling or moving a visit and booking a replacement from the waitlist run in one PostgreSQL transaction.
- SQL stores call events by unique event ID. MongoDB upserts a complete attempt snapshot under its attempt ID and queries handoffs by `handoff.required`. MongoDB audit writes are independent of scheduling commits. Stale-snapshot protection and audit replay belong in the integration design.
- Final verification passed 13 live database tests. The concurrent test observed a blocked claimant before verifying one winner. Injecting a failed promotion rolled back both cancellation and rescheduling.
- Pre-commit review reproduced two edge cases. A same-slot reschedule now preserves the visit status and review reason. Demo resets truncate only named tables, and test teardown restricts drops to the objects created for that test. Regression checks cover state preservation and inherited-table isolation.

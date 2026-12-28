# Interview preparation

**How did we find the PostgreSQL connection error safely?**
`pg_isready` confirmed server readiness. Parsing the setting locally identified a duplicate `DATABASE_URL=` prefix before any network connection. After fixing it, we authenticated and used a read-only query to compare the connected database with the requested one. Neither step needed to display the URI.

**What does the Groq smoke check verify?**
LangChain sends a JSON Schema to Groq and parses the response into a Pydantic model. We compare the returned fields against two known mock replies. The schema controls shape and allowed values. Comparing field values checks meaning for those examples.

**Why post a separate mock trace to LangSmith?**
It isolates observability from Groq and app logic. Creating and reading the trace proves the key and project can accept and retrieve a run independently of model availability.

**Why did LangSmith return 403 even though its public endpoint responded?**
Public reachability only established that a server responded. The trace requests targeted a different region from the workspace. After selecting the AWS US API endpoint, the same credentials worked. Readback uses the project ID and requests `OUTPUTS` explicitly so the check verifies the stored result.

**Why did we keep the installed Groq and LangChain versions after the interrupted import?**
Fresh-process imports completed, `pip check` found no conflicts, and live inference passed for two mock replies. The interruption showed where the process stopped. Those follow-up checks tested whether that stage was actually broken.

**Why might FAQ retrieval abstain after finding a close semantic match?**
Similarity ranks candidates. A question about total repair cost might rank an inspection-fee entry highly, but that entry supports only the inspection fee. The reply must stay within the source's scope or go to a human.

**How do two simultaneous slot claims resolve?**
The scheduler locks technician slot rows before deciding availability. A waiting claimant reads committed availability after the first transaction releases the lock. The partial unique index also rejects a direct SQL write that attempts a second active booking. The contention test checks `pg_blocking_pids` to prove the transactions overlapped.

**What proves rescheduling is atomic?**
The test forces the waitlist insert to fail after the visit update through a temporary PostgreSQL check constraint inside a disposable schema. The original slot, visit status, and waitlist state survive the rollback.

**Why does a review visit still occupy a slot?**
Review represents uncertainty about dispatch. The reservation remains in the partial index until a confirmed replacement or cancellation releases it. The schedule marks only confirmed visits dispatch-ready.

**How does opting out affect waitlist promotion?**
Promotion locks and checks the customer row before selecting the oldest eligible entry. An opt-out that commits first excludes the customer. An existing reservation keeps its status because recording an opt-out changes contact preferences.

**Why is pressing 1 only provisional?**
It records the initial choice. A later “I will not be home” sets a confirmation conflict and prompts the customer to cancel or choose a different time. The booking agents never write appointment changes.

**What does structured output validate, and what does Python still check?**
Pydantic validates types and allowed categories. Groq once rejected an `opt_out` boolean sent as a quoted string. It also returned a valid `available` label based only on a confirmation. We clarified the boolean instructions and used deterministic checks for availability, verbatim evidence, ambiguous times, and explicit safety or opt-out cues. Slot availability still comes from PostgreSQL in the scheduling stage.

**How is customer text kept separate from model instructions?**
The system prompt describes extraction, and the human turn carries JSON data. Common explicit model directives go straight to review. A schema-valid string can still be copied from misleading text, so the prompt, verbatim evidence checks, and deterministic guards work together. The agents have no path that changes bookings.

**What happens when an audit ID is reused?**
An exact replay leaves one stored record. PostgreSQL checks the data behind a duplicate event ID, and MongoDB sets a complete snapshot only on insert. A conflicting replay is reported without overwriting the original.

**What happens if two graph runs use the same attempt ID?**
Both runs can interpret the conversation before the decision node. PostgreSQL allows only one transaction to insert the attempt row. That transaction commits the decision, call events, and booking changes together. The other run either returns the stored result or rejects conflicting inputs.

**What happens if the process exits between SQL commit and MongoDB persistence?**
The SQL booking and result survive. Retrying the same attempt ID restores the MongoDB snapshot using the stored result. The first run never needs to guess whether a second booking action is safe.

**Why does an urgent reply with an opt-out still need two actions?**
Opting out is a durable contact preference. An explicit cancellation and an opt-out can commit together when the request is clear. Urgency or contradiction takes precedence over cancellation, so the contact preference still commits while the original slot is held for review.

**What if two different attempts try to reschedule the same visit?**
Both can start from the same booking. The decision node locks the visit and compares its row version with the one seen at the start of the call. The second attempt detects the changed booking, queues review, and leaves the winning reservation alone. An identical attempt replay instead reads the committed result, even after opt-out.

**Why use lexical retrieval for the FAQ?**
There are six short entries and no local embedding runtime. Whole-phrase matching with multilingual aliases makes pricing scope easy to inspect and reproduce. It can miss unfamiliar paraphrases, so the workflow abstains on a weak match.

**Why defer vector retrieval now?**
An embedding runtime and model download would add setup for six entries, and Romanized Hindi recall would need testing. A future similarity ranker could propose sources. The existing price-scope checks, source attribution and abstention would still govern the answer.

**How do you stop a model from inventing a price even when it cites a real source?**
Python checks the retrieved source ID and the exact approved answer for the selected language. A different amount, unapproved wording, or unsupported question goes to human review. The result keeps both the retrieved IDs and the accepted citation, when there is one.

**How is a failed LangSmith trace different from an FAQ abstention?**
An abstention is a successful workflow decision with a persisted handoff. The controlled trace injects a real audit-node exception after the PostgreSQL commit. The graph root records a technical error while the SQL result remains recoverable by replay.
**Why can pending review attempts exceed the number of visits?**
The queue preserves each flagged call attempt. Repeated calls about the same visit can create separate review rows. The metric counts the same rows as the queue.

**How does the dashboard keep the selected visit and attempt aligned?**
A preset fills the response script. The selected widget value supplies the visit ID to LangGraph, and changing the selection clears the local attempt and result. Retries use their original attempt ID. An opted-out appointment stays visible with calling disabled.

**What happens when a customer says “after lunch”?**
An exact match for a standalone vague rescheduling phrase preserves the customer's words and asks for a specific time, including when extraction fails. The original slot stays reserved with dispatch withheld if the call ends without a usable answer.

**Why does a recognizable request for another day still go to review?**
The scheduler only supports moving an existing visit within its original service day. Extraction saves the date phrase separately from the time. A later time-only answer cannot override that date, so the original reservation stays held until the customer explicitly chooses the original day or an operator reviews the case.

**How does the call avoid asking for the same details repeatedly?**
Each attempt keeps the turns that supplied facts and tracks which follow-up questions it has asked. A later explicit time supersedes an earlier one. Confirmation and rescheduling require an appliance problem, landmark, and supported time. Follow-ups reuse earlier answers from the same attempt and request missing details.

**How would the proposed voice adapter handle a lost response after a booking commit?**
It would retain the original attempt ID and inputs, verify the PostgreSQL outcome, and replay the recorded result. A repeated webhook would be deduplicated by its provider event ID. If only the MongoDB snapshot failed, the replay could repair it without repeating the booking change.

**Why does a bare number after a date request never move the visit?**
A bare number is deterministic evidence of a time preference during rescheduling, with no AM or PM or new date implied. The workflow retains the latest explicit date from the attempt, treats the time as ambiguous, and explains the original-service-day restriction when that date needs review.

**How did you investigate the mismatch between pytest and the browser?**
I checked the process serving port 8501 and found it predated the edits. A fresh server logged the interpreter and imported module paths. Browser calls on disposable data then confirmed distinct attempt IDs, no replay, and matching booking and audit records. I replaced the old listener and checked the new server's health.

**Why keep human resolutions in a separate PostgreSQL ledger?**
The original attempt and MongoDB document show what the automated call recorded. A separate manual action links back to that attempt, records the operator reason and booking changes, and commits in the same transaction as the booking. An audit failure rolls back the booking change.

**How do you prevent a stale operator form from releasing a newer hold?**
The tab remembers the displayed visit version. The server locks the visit and customer, then compares that version and the version recorded when the attempt placed the hold. It also checks other unresolved urgent cases and the current opt-out. A legacy case has no reliable hold version, so it cannot authorize a booking change.

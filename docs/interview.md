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

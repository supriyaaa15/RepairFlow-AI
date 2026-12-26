# RepairFlow AI

RepairFlow AI is a text simulation of repair-visit confirmation and scheduling for the Shramii AI/ML internship assignment. The current milestone covers environment setup and service checks.

## Local setup

Run from the repository root in PowerShell. Python 3.11 is preferred. If uv and Python 3.11 are already available, use `uv venv --python 3.11 .venv`. Otherwise use `py -3.11 -m venv .venv` when the launcher finds Python 3.11, or use the available Python with the command below. Skip creation if `.venv` exists.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

Fill `DATABASE_URL` with an authorized PostgreSQL connection string, and add `GROQ_API_KEY` and `LANGSMITH_API_KEY` locally. Keep the `.env` file private. The smoke check uses a read-only PostgreSQL query. Use a dedicated RepairFlow database for the later schema and seed steps.

Start Docker Desktop in Linux container mode and run:

```powershell
docker --context desktop-linux compose up -d mongo
.\.venv\Scripts\python.exe check_setup.py
```

MongoDB uses a named volume and listens on `127.0.0.1:27017` for this local mock demo. Use `--only postgres`, `--only mongo`, `--only groq`, or `--only langsmith` to check an individual service. The Groq check compares structured fields for two mock replies. The LangSmith check submits and reads back one mock trace in the configured project. Any missing credential or failed check produces a nonzero exit code.

## Troubleshooting

- **PostgreSQL rejects the connection string.** Use one `DATABASE_URL=` assignment followed by the URI, with the database name in the URI path. The read-only check verifies the requested database after authenticating.
- **LangSmith returns HTTP 403.** Match `LANGSMITH_ENDPOINT` to the workspace region. This project's workspace is in AWS US, so `LANGSMITH_ENDPOINT=https://aws.api.smith.langchain.com` resolved its 403. For another workspace, use its endpoint and set `LANGSMITH_WORKSPACE_ID` if the key requires it. [LangSmith regional endpoints](https://docs.langchain.com/langsmith/javascript/managed-agents-deploy#select-a-saas-region)

See [the engineering log](docs/engineering-log.md) and [interview preparation](docs/interview.md) for milestone decisions and review notes.

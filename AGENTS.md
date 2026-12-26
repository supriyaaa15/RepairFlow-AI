# RepairFlow AI — Development Instructions

## Project priorities

- Use the original Shramii internship assignment as the authoritative source of requirements.
- Prioritize correctness, simplicity, readability, and assignment coverage.
- Keep every part explainable and modifiable by the developer during a 20-minute technical review.
- Avoid unnecessary code, abstractions, dependencies, and features.
- Use mock customer data only.

## Architecture

- Maintain a single Python application.
- Use LangGraph for orchestration and LangChain for model interaction and structured extraction.
- Use deterministic Python and PostgreSQL transactions for scheduling decisions.
- Use MongoDB for conversation and decision records.
- Never invent prices, customer details, or appointment availability.
- Keep the core workflow independent of Streamlit.

## Development workflow

- Implement one approved milestone at a time and work on `main` by default.
- Obtain explicit approval before creating branches, committing, or pushing.
- Keep changes scoped to this project and its databases.
- Investigate root causes before changing dependencies or reinstalling software.
- Keep credentials private and secrets out of Git.

## Code quality

- Prefer small, readable functions and meaningful names.
- Avoid premature abstractions, unnecessary classes, and duplicated logic.
- Justify every new dependency.
- Use comments to explain non-obvious decisions.
- Favor clarity over arbitrary line counts.

## Verification and documentation

- Test normal flows, edge cases, and failure paths. Report a test as passed only after executing it.
- Record significant decisions and verification results in `docs/engineering-log.md`.
- Maintain project-specific interview questions and answers in `docs/interview.md`.
- At each milestone, report changed files, source line counts, test results, limitations, and reproduction commands.
- Stop for review before proceeding to the next milestone.

## Scope control

- Use text simulation.
- Obtain explicit approval before adding actual telephony, authentication, model training, or unrelated infrastructure.
- Complete mandatory assignment requirements before optional enhancements.

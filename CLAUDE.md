# Tender project

Keywords the owner uses on the macOS fetching laptop:

- **"do setup"** -> use the `do-setup` skill (first-time setup, once).
- **"start fetching"** -> use the `start-fetching` skill (every day).

The production database is Neon's free plan: 5 GB of network transfer a month,
and running out takes the whole site down. Never select whole `tenders` rows
where a few columns will do, and never run the backlog scripts
(`gem_catchup.cmd`, `gem_enrich.cmd`) against production.

## Stack and commands

Python 3.11+, FastAPI, SQLAlchemy 2, Alembic, Jinja2 templates (autoescaped),
plain JS in `static/js/`. Tests: pytest on in-memory SQLite (`tests/conftest.py`).

- Install: `python -m venv .venv` then `.venv\Scripts\pip install -e .[dev] -r requirements.txt`
- Test: `<repo>\.venv\Scripts\python.exe -m pytest -q`, run from the worktree root
  (a worktree uses the main checkout's `.venv`; `-m` puts the worktree's `app/` first)
- Lint: no linter is configured; `python -m compileall -q app tests` must pass
- Layout: `app/` (routes in `web.py`, `documents.py`, `bids.py`; connectors in
  `app/connectors/`), `templates/`, `static/`, `migrations/versions/NNNN_*.py`, `tests/test_*.py`
- Commits: no AI attribution (no Co-Authored-By trailer, no "Generated with" line).

## Team rules
- You own only the folders listed in your .team-task.md. Never edit outside them.
- CONTRACT.md is read-only for workers. Need a change? Message the lead and wait.
- Done = tests pass + lint clean + committed on your branch. Never report done without running them.
- Report to the lead in this format:
  Changed: ... | Files: ... | Tests run (with result): ... | Open issues: ...
- No new dependency without asking the lead.

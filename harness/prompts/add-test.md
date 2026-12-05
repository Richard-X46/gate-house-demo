# Generic: add-test

New `tests/test_<area>.py` rules:

- Plain `pytest` functions, live API via stdlib `urllib` (no server fixtures).
- Unique fixtures per run (`uuid4`), never fixed names/slugs/emails.
- Assert status AND `error.code` on failures, and response shape on success.
- One file per milestone; run `uv run pytest tests/ -q` plus a fresh
  `docker compose down -v && up` pass before calling it green.

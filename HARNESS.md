# Harness

Agent: stock OpenCode + `muse-spark-1.3-contributor`, no root `AGENTS.md`.
Flow: scope milestone → walk through logic → schema → helpers → routes →
tests → `pytest` green → next milestone. Commits per milestone on main.

## Files (all generic — no Gatehouse routes, tables, or spec codes)

- `harness/AGENTS.md` — stack conventions, psycopg3 gotchas, test/commit flow
- `harness/opencode.json` — model + tool permissions used
- `harness/prompts/add-endpoint.md` — generic endpoint recipe
- `harness/prompts/add-test.md` — generic live-API test recipe
- `harness/skills/python-api.md` — error/pool/fetch/guard patterns
- `harness/tools/load.py` — generic concurrent health smoker
- `harness/tools/webhook_sink.py` — generic POST sink for manual webhook debug

Gatehouse code lives in `src/`, `db/`, `tests/` — written during the event.
Spec inputs in `spec/`. Plan in `docs/BUILD_FLOW.md`.
Live-API suites run through M9 (`test_m9_transfers.py` covers holder matrix,
cap/closed codes, old-code death, refund-after-transfer, and 3 race pairs ×10).

## Use during this build

The harness above is generic pre-event tooling, included per spec §4. The build
itself was driven milestone-by-milestone (scope → schema → helpers → routes →
tests → pytest green) and verified exclusively through the live-API suites
(`uv run pytest tests/`, per-file log in `docs/test_log.md`, 73 green). The
`tools/` helpers and `prompts/` recipes were available but not exercised —
kept as permitted general-purpose tooling, not written for this spec.

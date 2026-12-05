# Generic: add-endpoint

Use for any FastAPI + raw psycopg endpoint:

1. Add table(s) to `db/schema.sql` with `IF NOT EXISTS`.
2. Add route in `src/<pkg>/routes_<area>.py`:
   - Parse JSON in `try/except` → `400 validation_error` on bad JSON.
   - Auth first (401), visibility (404), role (403), input (400), conflict (409).
   - Every `fetchone()/fetchall()` awaited: `await (await conn.execute(...)).fetchone()`.
   - `await conn.commit()` on writes; `rollback()` before returning error mid-tx.
3. Mount router in `main.py`.
4. Add pytest hitting live `http://localhost:8080` with uuid fixtures.
5. Rebuild (`docker compose up --build -d`), wipe (`down -v`), run full suite.

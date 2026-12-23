"""Apply schema.sql once, then numbered migrations, then the idempotent seed. Runs before every API deploy."""
from pathlib import Path

from shared import areas, config, db

DB_DIR = Path(__file__).resolve().parent.parent / "db"


def migrate(conn, seed: bool = True) -> list[str]:
    applied = []
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('migrate', 0))")
        conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
                            name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        done = {r["name"] for r in conn.execute("SELECT name FROM schema_migrations")}
        has_schema = conn.execute("SELECT to_regclass('public.listings') IS NOT NULL AS ok").fetchone()["ok"]
        if "schema.sql" not in done:
            if not has_schema:  # `make dev` users may have loaded schema.sql by hand
                conn.execute((DB_DIR / "schema.sql").read_text())
            conn.execute("INSERT INTO schema_migrations (name) VALUES ('schema.sql')")
            applied.append("schema.sql")
        for path in sorted((DB_DIR / "migrations").glob("[0-9]*.sql")):
            if path.name not in done:
                conn.execute(path.read_text())
                conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
                applied.append(path.name)
        if seed:
            conn.execute((DB_DIR / "seed.sql").read_text())
            areas.seed(conn)
        for email in filter(None, (e.strip().lower() for e in config.get("ADMIN_EMAILS").split(","))):
            conn.execute("INSERT INTO admin_users (email) VALUES (%s) ON CONFLICT DO NOTHING", (email,))
    return applied


if __name__ == "__main__":
    with db.connect() as c:
        print("applied:", ", ".join(migrate(c)) or "nothing new")

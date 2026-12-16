from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
import os, sqlite3


def check_test(url):
    u = urlsplit(url)
    if (
        u.scheme != "postgresql"
        or u.hostname != "127.0.0.1"
        or u.port != 55432
        or u.path != "/commerce_test"
        or u.query
        or u.fragment
        or u.username != "commerce"
    ):
        raise ValueError("Unsafe test URL")
    return url


class DB:
    def __init__(self, url=None, *, fixture=None):
        self.url = url or os.environ.get("DATABASE_URL")
        self.fixture = fixture
        if not self.url and not fixture:
            raise ValueError("DATABASE_URL missing")

    @contextmanager
    def tx(self):
        if self.fixture:
            c = sqlite3.connect(self.fixture, timeout=20)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("BEGIN IMMEDIATE")
        else:
            import psycopg
            from psycopg.rows import dict_row

            c = psycopg.connect(self.url, row_factory=dict_row, connect_timeout=5)

        def run(sql, *args):
            if self.fixture:
                sql = sql.replace(" FOR UPDATE", "")
            else:
                sql = sql.replace("?", "%s")
            return c.execute(sql, args)

        try:
            yield run
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    def migrate(self):
        with self.tx() as q:
            for sql in (
                Path(__file__).with_name("schema.sql").read_text("utf8").split(";")
            ):
                if sql.strip():
                    q(sql)
            if not self.fixture:
                q("""DO $$ BEGIN
                IF NOT EXISTS (SELECT FROM pg_constraint WHERE conname='no_policy_overlap'
                    AND conrelid='policies'::regclass) THEN
                    ALTER TABLE policies ADD CONSTRAINT no_policy_overlap EXCLUDE USING gist
                    ((CASE WHEN kind='return' THEN int4range(1,2) ELSE int4range(2,3) END) WITH &&,
                     daterange(valid_from,valid_to,'[)') WITH &&);
                END IF; END $$""")

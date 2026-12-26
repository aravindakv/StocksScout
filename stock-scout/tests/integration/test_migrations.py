"""The database after the migrations: one schema per service, closed to all others."""

import psycopg
import pytest

from tests.integration.conftest import ADMIN, SERVICES

pytestmark = pytest.mark.integration


def test_every_file_was_applied_once():  # the fixture `migrated` ran the program twice
    with psycopg.connect(ADMIN) as c:
        names = [r[0] for r in c.execute("select name from schema_migrations order by name")]
    assert len(names) >= 3 and names == sorted(set(names))


@pytest.mark.parametrize("role", SERVICES)
def test_a_role_works_in_its_own_schema_and_in_no_other(url, role):
    tables = "select table_schema, table_name from information_schema.tables where table_schema = any(%s)"
    with psycopg.connect(ADMIN) as admin:
        found = admin.execute(tables, (list(SERVICES),)).fetchall()
    assert {s for s, _ in found} == set(SERVICES)
    with psycopg.connect(url(role), autocommit=True) as c:
        for schema, table in found:
            query = psycopg.sql.SQL("select count(*) from {}").format(psycopg.sql.Identifier(schema, table))
            if schema == role:
                c.execute(query)
            else:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(query)

"""What the connected Postgres role could do that the read-only setup relies on it not doing.

``check_role(conn)`` reads the catalog on one connection and returns two lists of findings:
reasons to refuse the role, and warnings. PostgresClient runs it when it opens and decides
what to do with them (its ``role_check`` option).
"""

from __future__ import annotations

from typing import Any


class DatabaseRoleError(RuntimeError):
    """The connected role is refused, or could not be checked. The text is one line."""


# Refused: these reach the server's files or programs, where no grant, policy or READ ONLY
# transaction applies. COPY ... TO PROGRAM runs in a read-only transaction, and a role that
# can run a program or write a file as the server's OS user can make itself a superuser.
_REFUSED_ROLES = (
    "pg_execute_server_program",
    "pg_read_server_files",
    "pg_write_server_files",
)

# Warned about: wider than a reader needs, but policies and READ ONLY transactions still hold.
_WARNED_ROLES = (
    "pg_read_all_data",
    "pg_write_all_data",
    "pg_monitor",
    "pg_read_all_settings",
    "pg_read_all_stats",
    "pg_stat_scan_tables",
    "pg_signal_backend",
    "pg_create_subscription",
    "pg_maintain",
)

# Both queries start from session_user: SET ROLE and RESET ROLE are judged by it, so this also
# covers a session whose current_user was changed by a "role" setting.
#
# Superuser and BYPASSRLS are never inherited, so they count for a role the session can
# become, whatever INHERIT says. Postgres 16 split SET off from MEMBER; before that, every
# member can SET ROLE. An admin of a role can grant itself the SET option, and so can each role
# it then becomes, so this follows both steps from role to role. A superuser can become any
# role, so nothing is looked up past one.
_BECOMES = """becomes (oid) AS (
    SELECT s.oid FROM pg_catalog.pg_roles s WHERE s.rolname = session_user
    UNION
    SELECT r.oid
    FROM becomes b
    JOIN pg_catalog.pg_roles f ON f.oid = b.oid AND NOT f.rolsuper
    JOIN pg_catalog.pg_roles r ON (
        pg_catalog.pg_has_role(f.oid, r.oid, CASE
            WHEN pg_catalog.current_setting('server_version_num')::int >= 160000
            THEN 'SET' ELSE 'MEMBER' END)
        OR pg_catalog.pg_has_role(f.oid, r.oid, 'MEMBER WITH ADMIN OPTION')
    )
)"""

# Any membership is listed, because a predefined role's rights can be inherited too.
_ROLES_SQL = f"""
WITH RECURSIVE {_BECOMES}
SELECT r.rolname::text AS name,
       r.rolname = session_user AS connected,
       r.oid IN (SELECT b.oid FROM becomes b) AS can_become,
       r.rolsuper AS superuser,
       r.rolbypassrls AS bypassrls
FROM pg_catalog.pg_roles r
WHERE r.rolname = session_user OR pg_catalog.pg_has_role(session_user, r.oid, 'MEMBER')
"""  # noqa: S608 (fixed text)

# One example table is enough for a warning. A table's owner skips its policies unless the
# table has FORCE ROW LEVEL SECURITY.
_SESSION_SQL = f"""
WITH RECURSIVE {_BECOMES}, user_tables AS (
    SELECT c.oid, c.relowner, c.relrowsecurity AND NOT c.relforcerowsecurity AS owner_skips,
           pg_catalog.format('%I.%I', n.nspname, c.relname) AS name
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'f')
      AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
)
SELECT pg_catalog.current_setting('default_transaction_read_only') AS read_only,
       (SELECT t.name FROM user_tables t, becomes r
        WHERE pg_catalog.has_table_privilege(r.oid, t.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')
           OR pg_catalog.has_any_column_privilege(r.oid, t.oid, 'INSERT, UPDATE')
        LIMIT 1) AS writable,
       (SELECT t.name FROM user_tables t, becomes r
        WHERE t.owner_skips AND pg_catalog.pg_has_role(r.oid, t.relowner, 'USAGE')
        LIMIT 1) AS owned_policy_table
"""  # noqa: S608 (fixed text)

_SKIPS = (
    "so Postgres skips every row-level-security policy. "
    "Connect as a role with NOSUPERUSER and NOBYPASSRLS"
)


def _expect(value: Any, *kinds: type) -> Any:
    """``value`` if it has one of these types. Anything else means the check is unreadable."""
    if not isinstance(value, kinds):
        raise TypeError("unexpected value in the role check")
    return value


def _judge_roles(rows: Any) -> tuple[bool, list[str], list[str]]:
    """Whether the connected role is a superuser, then the refusals and the warnings."""
    own: list[tuple[bool, bool]] = []
    refusals: list[str] = []
    members: list[str] = []
    for row in rows:
        name = _expect(row["name"], str)
        connected = _expect(row["connected"], bool)
        can_become = _expect(row["can_become"], bool)
        superuser = _expect(row["superuser"], bool)
        bypassrls = _expect(row["bypassrls"], bool)
        if connected:
            own.append((superuser, bypassrls))
        elif can_become and (superuser or bypassrls):
            what = "is a superuser" if superuser else "has BYPASSRLS"
            refusals.append(
                f"the database role can SET ROLE to {name!r}, which {what}, and then Postgres "
                "skips every row-level-security policy. Revoke that membership"
            )
        elif name in _REFUSED_ROLES:
            refusals.append(
                f"the database role is a member of {name}, which reaches the server's files or "
                "programs past every grant and policy. Revoke that membership"
            )
        elif name in _WARNED_ROLES:
            members.append(name)
    [(is_superuser, has_bypassrls)] = own  # exactly one row is the connected role
    if is_superuser:
        # A superuser counts as a member of every role, so the rest says nothing more.
        return True, [f"the database role is a superuser, {_SKIPS}"], []
    if has_bypassrls:
        refusals.insert(0, f"the database role has BYPASSRLS, {_SKIPS}")
    if not members:
        return False, refusals, []
    listed = ", ".join(sorted(members))
    return (
        False,
        refusals,
        [f"the database role is a member of {listed}, which is more than a reader needs"],
    )


def _judge_session(rows: Any) -> list[str]:
    [row] = rows
    read_only = _expect(row["read_only"], str)
    writable = _expect(row["writable"], str, type(None))
    owned = _expect(row["owned_policy_table"], str, type(None))
    if read_only not in ("on", "off"):
        raise ValueError("unexpected value in the role check")
    warnings = []
    if read_only == "off":
        warnings.append(
            "default_transaction_read_only is off for this database session. "
            "Use ALTER ROLE ... SET default_transaction_read_only = on"
        )
    if writable is not None:
        warnings.append(
            f"the database role has a write privilege on a table ({writable!r}). "
            "Grant it only SELECT"
        )
    if owned is not None:
        warnings.append(
            f"the database role has the owner's rights on {owned!r}, so it skips that table's "
            "policies. Use ALTER TABLE ... FORCE ROW LEVEL SECURITY, or another role"
        )
    return warnings


async def check_role(conn: Any) -> tuple[list[str], list[str]]:
    """Reasons to refuse the role of this connection, and warnings about it.

    Raises when Postgres does not answer or the answer has an unexpected shape, so a check
    that did not work is never read as a pass.
    """
    is_superuser, refusals, warnings = _judge_roles(await conn.fetch(_ROLES_SQL))
    if is_superuser:
        return refusals, warnings
    return refusals, warnings + _judge_session(await conn.fetch(_SESSION_SQL))

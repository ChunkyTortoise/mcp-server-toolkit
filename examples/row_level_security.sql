-- One table, many callers: each caller reads only their own rows.
--
-- mcp-toolkit-db over HTTP writes the verified token's "sub" claim to the setting
-- mcp.caller at the start of every read-only transaction. The policy below compares it
-- with the owner column. CI runs this file on Postgres 16 and tests it over HTTP
-- (tests/test_database_http.py). Replace mcp_reader with your server's database role.
--
-- Run it as the role that owns your tables or as a superuser, never as mcp_reader. The last
-- statement needs a superuser.

CREATE TABLE owned_orders (
    id int PRIMARY KEY,
    owner text NOT NULL,  -- the "sub" claim of the caller this row belongs to
    item text NOT NULL
);
INSERT INTO owned_orders VALUES
    (1, 'alice@example.test', 'alice-order-1'),
    (2, 'alice@example.test', 'alice-order-2'),
    (3, 'bob@example.test', 'bob-order-1'),
    (4, '', 'order-with-an-empty-owner');
GRANT SELECT ON owned_orders TO mcp_reader;

ALTER TABLE owned_orders ENABLE ROW LEVEL SECURITY;
-- FORCE covers the table's owner too. Superusers and BYPASSRLS roles still see every row,
-- so the server must not connect as one. A view made by one skips the policy too, unless it is
-- made WITH (security_invoker = true). See docs/DEPLOYMENT.md, "Each caller's own rows".
ALTER TABLE owned_orders FORCE ROW LEVEL SECURITY;

-- The setting is empty for a call with no verified user, and NULL if it was never set.
-- NULLIF turns both into NULL, which equals nothing, so such a call sees no rows.
CREATE POLICY own_rows ON owned_orders FOR SELECT TO mcp_reader
    USING (owner = NULLIF(current_setting('mcp.caller', true), ''));

-- Any role may change mcp.caller, so the caller's SQL must not reach set_config(). The
-- server's SQL check refuses it, and that check is one layer, not a boundary. The line
-- below is a second layer, in the database. It is off here because it has a cost: asyncpg
-- calls set_config() itself the first time it meets a type it does not know (an enum, a
-- composite, some arrays). Such a column then fails with "permission denied" unless the
-- query casts it to text. The revoke covers every role except superusers. Turn it on if
-- your tables allow it:
--
-- REVOKE EXECUTE ON FUNCTION pg_catalog.set_config(text, text, boolean) FROM PUBLIC;

-- Callers share one role, and Postgres shows a role the SQL text of all its own sessions.
-- This setting keeps that text out of the server statistics. The server's SQL check refuses
-- the statistics views as well, and that check is one layer. Only a superuser can run this
-- line, and mcp_reader cannot undo it. It has a cost: monitoring no longer shows what this
-- role is running. It counts for new sessions only, so restart the server afterwards. The
-- pg_stat_statements extension ignores it: if you use that, revoke its view and its function
-- from PUBLIC.
ALTER ROLE mcp_reader SET track_activities = off;

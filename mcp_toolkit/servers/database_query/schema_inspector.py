"""Auto-detect database schema for SQL generation context."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

from mcp_toolkit.servers.database_query.sql_safety import validate_identifier

logger = logging.getLogger(__name__)

# Kept so existing imports of the private name keep working.
_validate_identifier = validate_identifier

_SYSTEM_SCHEMAS = "('pg_catalog', 'information_schema')"

# information_schema shows constraints only to a role with more than SELECT, so a read-only
# role gets none there. pg_constraint shows every table's keys, also of tables the role
# cannot read: _add_keys() drops those. A foreign key to a partitioned table has one more row
# per partition, whose parent constraint is on the same table: NOT EXISTS drops those.
_KEYS_SQL = (
    "SELECT c.conname AS key_name, c.contype::text AS key_type, "
    "n.nspname AS table_schema, r.relname AS table_name, a.attname AS column_name, "
    "fn.nspname AS ref_schema, fr.relname AS ref_table, fa.attname AS ref_column "
    "FROM pg_catalog.pg_constraint c "
    "JOIN pg_catalog.pg_class r ON r.oid = c.conrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = r.relnamespace "
    "CROSS JOIN LATERAL unnest(c.conkey, c.confkey) WITH ORDINALITY AS k (col, ref, n) "
    "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.col "
    "LEFT JOIN pg_catalog.pg_class fr ON fr.oid = c.confrelid "
    "LEFT JOIN pg_catalog.pg_namespace fn ON fn.oid = fr.relnamespace "
    "LEFT JOIN pg_catalog.pg_attribute fa ON fa.attrelid = c.confrelid AND fa.attnum = k.ref "
    f"WHERE c.contype IN ('p', 'f') AND n.nspname NOT IN {_SYSTEM_SCHEMAS} "
    "AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint p "
    "WHERE p.oid = c.conparentid AND p.conrelid = c.conrelid) "
    "ORDER BY n.nspname, r.relname, c.conname, k.n"
)


def _is_identifier(name: Any) -> bool:
    try:
        validate_identifier(name, "name")
    except ValueError:
        return False
    return True


class DatabaseConnection(Protocol):
    """Protocol for database connections."""

    async def fetch(self, query: str, /) -> list[dict[str, Any]]: ...


@dataclass
class ColumnInfo:
    name: str
    data_type: str
    is_nullable: bool = True
    is_primary_key: bool = False  # the whole key; see TableInfo.table_keys for a composite one
    default_value: str | None = None
    foreign_key: str | None = None


@dataclass
class TableInfo:
    name: str
    schema: str = "public"
    columns: list[ColumnInfo] = field(default_factory=list)
    row_count_estimate: int | None = None  # None: not known. inspect() never counts rows.
    table_keys: list[str] = field(default_factory=list)  # DDL of keys that no one column can hold
    columns_left_out: int = 0  # their names are not plain identifiers; see inspect()

    def to_ddl(self) -> str:
        """Generate a CREATE TABLE DDL string for LLM context."""
        cols = []
        for c in self.columns:
            parts = [f"  {c.name} {c.data_type}"]
            if c.is_primary_key:
                parts.append("PRIMARY KEY")
            if not c.is_nullable:
                parts.append("NOT NULL")
            if c.foreign_key:
                parts.append(f"REFERENCES {c.foreign_key}")
            cols.append(" ".join(parts))
        col_str = ",\n".join(cols + [f"  {key}" for key in self.table_keys])
        return f"CREATE TABLE {self.schema}.{self.name} (\n{col_str}\n);"


@dataclass
class DatabaseSchema:
    tables: list[TableInfo] = field(default_factory=list)
    keys_known: bool = True  # False: the key query failed, so a missing key means nothing

    def to_context(self) -> str:
        """Generate a full schema context string for LLM prompts."""
        parts = [f"-- Database schema ({len(self.tables)} tables)\n"]
        if not self.keys_known:
            parts.append("-- Primary and foreign keys could not be read\n")
        for table in self.tables:
            parts.append(table.to_ddl())
            if table.columns_left_out:
                parts.append(
                    "-- Columns left out because their name is not a plain identifier: "
                    f"{table.columns_left_out}"
                )
            if table.row_count_estimate is not None:
                parts.append(f"-- Estimated rows: {table.row_count_estimate}")
            parts.append("")
        return "\n".join(parts)


_KEY_FIELDS = (
    "table_schema", "table_name", "key_name", "key_type",
    "column_name", "ref_schema", "ref_table", "ref_column",
)  # fmt: skip


def _add_keys(tables: dict[tuple[str, str], TableInfo], rows: list[dict[str, Any]]) -> None:
    """Put primary and foreign keys on ``tables``, one row per key column in key order.

    Raises ``KeyError`` before it changes a table if a row lacks a field.

    A key is left out whole if it names a table or column that is not in ``tables``: the
    role cannot read it or inspect() left it out, so its name must not be shown, and half a
    key would be wrong.
    """
    columns = {at: {c.name: c for c in table.columns} for at, table in tables.items()}
    keys: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in [{name: row[name] for name in _KEY_FIELDS} for row in rows]:
        at = (row["table_schema"], row["table_name"], row["key_name"])
        keys.setdefault(at, []).append(row)
    for (schema, name, _), parts in keys.items():
        own = columns.get((schema, name), {})
        names = [part["column_name"] for part in parts]
        if not all(column in own for column in names):
            continue
        if parts[0]["key_type"] == "p":
            if len(names) == 1:
                own[names[0]].is_primary_key = True
            else:
                tables[(schema, name)].table_keys.append(f"PRIMARY KEY ({', '.join(names)})")
            continue
        ref = (parts[0]["ref_schema"], parts[0]["ref_table"])
        ref_names = [part["ref_column"] for part in parts]
        if not all(column in columns.get(ref, {}) for column in ref_names):
            continue
        target = f"{ref[0]}.{ref[1]} ({', '.join(ref_names)})"
        if len(names) == 1 and own[names[0]].foreign_key is None:
            own[names[0]].foreign_key = target
        else:
            tables[(schema, name)].table_keys.append(
                f"FOREIGN KEY ({', '.join(names)}) REFERENCES {target}"
            )


class SchemaInspector:
    """Inspects database schema via catalog queries."""

    def __init__(self, db: DatabaseConnection | None = None) -> None:
        self._db = db
        self._cached_schema: DatabaseSchema | None = None

    async def inspect(self, db: DatabaseConnection | None = None) -> DatabaseSchema:
        """Inspect the database and return schema information.

        Three fixed queries, no interpolated names. Tables or schemas whose names are
        not plain identifiers are skipped: their names would reach the LLM prompt
        unquoted, and one odd name must not make the whole schema unavailable. Columns
        with such names are left out too, and counted in ``TableInfo.columns_left_out``.
        For the same reason a failed key query still returns the tables, with
        ``keys_known`` False.
        """
        conn = db or self._db
        if conn is None:
            raise ValueError("No database connection provided")

        tables_rows = await conn.fetch(
            "SELECT table_name, table_schema FROM information_schema.tables "
            f"WHERE table_schema NOT IN {_SYSTEM_SCHEMAS} "
            "ORDER BY table_name"
        )
        columns_rows = await conn.fetch(
            "SELECT table_schema, table_name, column_name, data_type, is_nullable, "
            "column_default FROM information_schema.columns "
            f"WHERE table_schema NOT IN {_SYSTEM_SCHEMAS} "
            "ORDER BY table_schema, table_name, ordinal_position"
        )

        tables: dict[tuple[str, str], TableInfo] = {}
        skipped = 0
        for row in tables_rows:
            name, schema = row["table_name"], row.get("table_schema", "public")
            if not (_is_identifier(name) and _is_identifier(schema)):
                skipped += 1
                continue
            tables[(schema, name)] = TableInfo(name=name, schema=schema)
        for c in columns_rows:
            table = tables.get((c.get("table_schema", "public"), c["table_name"]))
            if table is None:
                continue
            if not _is_identifier(c["column_name"]):
                table.columns_left_out += 1
                continue
            table.columns.append(
                ColumnInfo(
                    name=c["column_name"],
                    data_type=c["data_type"],
                    is_nullable=c.get("is_nullable", "YES") == "YES",
                    default_value=c.get("column_default"),
                )
            )
        if skipped:
            logger.info("schema inspection skipped %d non-identifier table names", skipped)

        keys_known = True
        try:
            _add_keys(tables, await conn.fetch(_KEYS_SQL))
        except Exception as exc:
            logger.warning("schema inspection could not read keys: %s", type(exc).__name__)
            keys_known = False

        schema = DatabaseSchema(tables=list(tables.values()), keys_known=keys_known)
        self._cached_schema = schema
        return schema

    def get_cached_schema(self) -> DatabaseSchema | None:
        return self._cached_schema

    @staticmethod
    def from_ddl(ddl_strings: list[str]) -> DatabaseSchema:
        """Create a DatabaseSchema from a list of DDL strings (for testing)."""
        tables = []
        for ddl in ddl_strings:
            lines = ddl.strip().split("\n")
            header = lines[0]
            table_name = header.split("(")[0].replace("CREATE TABLE", "").strip()
            schema = "public"
            if "." in table_name:
                schema, table_name = table_name.rsplit(".", 1)

            columns = []
            for line in lines[1:]:
                line = line.strip().rstrip(",").rstrip(")")
                if not line or line.startswith(")"):
                    continue
                parts = line.split()
                if len(parts) >= 2:
                    columns.append(
                        ColumnInfo(
                            name=parts[0],
                            data_type=parts[1],
                            is_primary_key="PRIMARY" in line.upper(),
                            is_nullable="NOT NULL" not in line.upper(),
                        )
                    )
            tables.append(TableInfo(name=table_name, schema=schema, columns=columns))
        return DatabaseSchema(tables=tables)

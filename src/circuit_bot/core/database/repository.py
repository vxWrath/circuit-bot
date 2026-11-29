import datetime
import decimal
import uuid
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, Any, overload

import asyncpg
import msgspec

from .exceptions import RecordNotFoundError, RepositoryError
from .row import Row, to_table_name

if TYPE_CHECKING:
    from .database import Database

__all__ = ("RecordNotFoundError", "Repository", "RepositoryError")

# The types msgspec must hand asyncpg as they are, not as JSON would render them.
POSTGRES_TYPES = (datetime.datetime, datetime.date, datetime.time, decimal.Decimal, uuid.UUID, bytes)


class Repository[R: Row]:
    """CRUD for one shape over one table.

    Reads come back as that shape and writes send the fields it declares minus
    ``generated``.  What the repository was built on decides where its statements
    run: build it on the pool and each statement checks out a connection of its
    own, or on a connection (:meth:`DatabaseConnection.get_repository`) and they
    all run there, inside whatever transaction is open.
    """

    def __init__(self, database: "Database", *, row_cls: type[R]) -> None:
        if not (isinstance(row_cls, type) and issubclass(row_cls, Row)):
            raise RepositoryError(f"{row_cls!r} is not a Row subclass")

        self.database = database
        self.row_cls = row_cls

        # `abstract` is the one Meta field that isn't inherited, so a table base
        # is rejected without rejecting the shapes under it.
        own_meta = row_cls.__dict__.get("Meta")

        if own_meta is not None and getattr(own_meta, "abstract", False):
            raise RepositoryError(f"{row_cls.__name__} is a table base, not a shape to read")

        fields = [f.name for f in msgspec.structs.fields(row_cls)]

        if not fields:
            raise RepositoryError(f"{row_cls.__name__} has no fields - a table base is not a shape to read")

        meta = getattr(row_cls, "Meta", None)

        self.table_name: str = getattr(meta, "table", None) or to_table_name(row_cls)
        self.primary_key_name: str = getattr(meta, "primary_key", "id")

        self.fields = fields
        self.generated: tuple[str, ...] = getattr(meta, "generated", ())

    # -- statement building -------------------------------------------------

    def check_columns(self, columns: Iterable[str]) -> None:
        """Reject columns the shape doesn't declare, before they reach the SQL."""

        unknown = [column for column in columns if column not in self.fields]

        if unknown:
            raise RepositoryError(
                f"{unknown[0]!r} is not a field of {self.row_cls.__name__} ({', '.join(self.fields)})"
            )

    def where_clause(self, filters: dict[str, Any]) -> str:
        """Render the equality ``WHERE`` clause over the columns in *filters*.

        Values go separately and in the same order, so the clause only ever holds
        column names.  A list or tuple value matches any of its elements, rendered
        as ``= ANY(...)``, so a status filter stays one read.
        """

        self.check_columns(filters)
        return " AND ".join(
            f"{column} = ANY(${i})" if isinstance(value, (list, tuple)) else f"{column} = ${i}"
            for i, (column, value) in enumerate(filters.items(), start=1)
        )

    def column_values(self, obj: R, columns: Sequence[str]) -> list[Any]:
        """The values *columns* take on *obj*, in the order they were given.

        *obj* must carry every column.  One that doesn't raises
        :class:`RepositoryError` naming the missing field.
        """

        values = msgspec.to_builtins(obj, builtin_types=POSTGRES_TYPES)
        missing = [column for column in columns if column not in values]

        if missing:
            raise RepositoryError(
                f"{type(obj).__name__} has no {missing[0]!r} - "
                f"{self.row_cls.__name__} writes ({', '.join(self.fields)})"
            )

        return [values[column] for column in columns]

    # -- conversion helpers --------------------------------------------

    @overload
    def from_record(self, record: asyncpg.Record) -> R:
        ...
        
    @overload
    def from_record(self, record: None) -> None:
        ...
        
    def from_record(self, record: asyncpg.Record | None) -> R | None:
        if record is None:
            return None
        return msgspec.convert(dict(record), type=self.row_cls)

    def from_records(self, records: Sequence[asyncpg.Record]) -> list[R]:
        return [msgspec.convert(dict(record), type=self.row_cls) for record in records]

    # -- reads -----------------------------------------------------------

    async def get_by_pk(self, primary_key: Any) -> R | None:
        query = f"SELECT * FROM {self.table_name} WHERE {self.primary_key_name} = $1"

        async with self.database.acquire() as conn:
            record = await conn.fetchrow(query, primary_key)

        return self.from_record(record)

    async def get_by_pk_or_raise(self, primary_key: Any) -> R:
        result = await self.get_by_pk(primary_key)

        if result is None:
            raise RecordNotFoundError(self.table_name, self.primary_key_name, primary_key)

        return result

    async def list_all(self, *, limit: int = 100, offset: int = 0) -> list[R]:
        query = f"SELECT * FROM {self.table_name} ORDER BY {self.primary_key_name} LIMIT $1 OFFSET $2"

        async with self.database.acquire() as conn:
            records = await conn.fetch(query, limit, offset)

        return self.from_records(records)

    async def find_by(self, *order_by: str, **filters: Any) -> list[R]:
        """Look up rows matching every equality filter, e.g. ``find_by(user_id=5, active=True)``.

        A list or tuple value matches any of its elements.  Leading positional
        arguments name columns for ``ORDER BY``, applied in the order given.
        """
        if not filters:
            raise RepositoryError("find_by() called with no filters")

        self.check_columns(order_by)

        query = f"SELECT * FROM {self.table_name} WHERE {self.where_clause(filters)}"

        if order_by:
            query += " ORDER BY " + ", ".join(order_by)

        async with self.database.acquire() as conn:
            records = await conn.fetch(query, *filters.values())

        return self.from_records(records)

    async def count(self, **filters: Any) -> int:
        where = f" WHERE {self.where_clause(filters)}" if filters else ""
        query = f"SELECT COUNT(*) FROM {self.table_name}{where}"

        async with self.database.acquire() as conn:
            return await conn.fetchval(query, *filters.values())

    # -- writes ----------------------------------------------------------

    async def insert(self, obj: R) -> R:
        """Insert *obj*, leaving out the ``generated`` columns the database fills in.

        Returns the row ``RETURNING`` produced.  If the database returns nothing,
        this raises :class:`RepositoryError`.
        """

        columns = [field for field in self.fields if field not in self.generated]
        values = self.column_values(obj, columns)

        placeholders = ", ".join(f"${i}" for i in range(1, len(columns) + 1))
        query = f"INSERT INTO {self.table_name} ({', '.join(columns)}) VALUES ({placeholders}) RETURNING *"

        async with self.database.acquire() as conn:
            record = await conn.fetchrow(query, *values)

        created = self.from_record(record)

        if created is None:
            raise RepositoryError(f"INSERT INTO {self.table_name} returned no row")

        return created

    async def update(self, obj: R, /, *, return_all: bool = False, **changes: Any) -> R | None:
        """Partial update - only touches the fields you pass, and only reads back those.

        A shape that declares an ``updated_at`` field has it written on every
        update, from the database's clock.  The row is *obj*'s, looked up by
        its table's primary key, and the row returned is *obj* with the
        written columns replaced by what the database sent back.  ``None``
        means no row matched.
        """

        if not changes:
            raise RepositoryError("update() called with no fields to change")

        self.check_columns(changes)

        # Written after the caller's columns are checked, so this needs no checking of its own.
        # A caller's updated_at is dropped exactly as before - the value always comes from now().
        if "updated_at" in self.fields:
            changes.pop("updated_at", None)

        try:
            primary_key = getattr(obj, self.primary_key_name)
        except AttributeError:
            raise RepositoryError(
                f"{type(obj).__name__} has no {self.primary_key_name!r} to look the row up by"
            ) from None

        pieces = [f"{column} = ${i}" for i, column in enumerate(changes, start=2)]

        if "updated_at" in self.fields:
            # The database's clock owns the value, matching the conditional updates the teams queries write.
            pieces.append("updated_at = now()")
            
        if return_all:
            returning = ["*"]
        else:
            returning = list(changes) + (["updated_at"] if "updated_at" in self.fields else [])

        set_clause = ", ".join(pieces)
        query = f"UPDATE {self.table_name} SET {set_clause} WHERE {self.primary_key_name} = $1 RETURNING {', '.join(returning)}"

        async with self.database.acquire() as conn:
            record = await conn.fetchrow(query, primary_key, *changes.values())

        if record is None:
            return None

        return msgspec.structs.replace(obj, **record)

    async def delete(self, primary_key: Any) -> bool:
        query = f"DELETE FROM {self.table_name} WHERE {self.primary_key_name} = $1"

        async with self.database.acquire() as conn:
            result = await conn.execute(query, primary_key)

        # asyncpg execute() returns e.g. "DELETE 1"
        return result.split()[-1] != "0"

    # -- bulk ops -----------------------------------------------------

    async def bulk_insert(self, objs: Sequence[R]) -> None:
        """Fastest path for large batches - uses COPY, no RETURNING support."""

        if not objs:
            return

        columns = [field for field in self.fields if field not in self.generated]
        records = [self.column_values(obj, columns) for obj in objs]

        async with self.database.acquire() as conn:
            await conn.copy_records_to_table(self.table_name, records=records, columns=columns)

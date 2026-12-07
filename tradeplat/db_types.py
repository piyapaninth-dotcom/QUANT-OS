"""Custom column types."""
from decimal import Decimal
from typing import Any

from sqlalchemy import Dialect, Numeric, String
from sqlalchemy.types import TypeDecorator, TypeEngine

from tradeplat.core.decimals import MAX_FRACTION_DIGITS, MAX_INTEGER_DIGITS, canonical_text, fits_exact_decimal


class ExactDecimal(TypeDecorator[Decimal]):
    """An exact decimal number: up to 20 digits before the point and 18 after, never rounded (D-015).

    * PostgreSQL: NUMERIC(38,18), exact.
    * SQLite: VARCHAR(40) holding canonical text. SQLAlchemy's own Numeric would go through a float there, and a
      column declared NUMERIC would also make SQLite quietly convert the text to a float. VARCHAR has TEXT affinity,
      so the text is stored exactly as given.

    Writing a float, a string, NaN, Infinity or a number that does not fit raises instead of storing something
    close. Because SQLite stores text, never compare or add these columns in SQL: do the arithmetic in Python.
    """
    impl = Numeric(38, 18)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(40))
        return dialect.type_descriptor(Numeric(38, 18, asdecimal=True))

    def process_bind_param(self, value: Decimal | int | None, dialect: Dialect) -> Decimal | str | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, Decimal | int):
            raise TypeError(f"ExactDecimal accepts Decimal or int, not {type(value).__name__}")
        number = Decimal(value)
        if not number.is_finite():
            raise ValueError(f"{number} is not a finite number")
        if not fits_exact_decimal(number):
            raise ValueError(
                f"{number} does not fit {MAX_INTEGER_DIGITS} integer + {MAX_FRACTION_DIGITS} fraction digits")
        return canonical_text(number) if dialect.name == "sqlite" else number

    def process_result_value(self, value: Decimal | str | None, dialect: Dialect) -> Decimal | None:
        # PostgreSQL pads to the column scale ("105.000000000000000000"); SQLite returns the canonical text we wrote.
        # Same number either way, but anything serialized from it (issue snapshots, audit entries) would differ.
        # Canonicalize here so both databases hand back the same Decimal. Exact: text only, never a float.
        return None if value is None else Decimal(canonical_text(Decimal(value)))

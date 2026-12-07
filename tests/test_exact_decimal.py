"""ExactDecimal without a database: the bind/result logic, run against both dialect objects."""
from decimal import Decimal as D

import pytest
from sqlalchemy.dialects import postgresql, sqlite

from tradeplat.core.decimals import canonical_text
from tradeplat.db_types import ExactDecimal

T = ExactDecimal()
SQLITE, PG = sqlite.dialect(), postgresql.dialect()

TINY, TINIEST = D("0.00000001"), D("0.000000000000000001")
WIDEST = D("99999999999999999999.999999999999999999")  # 20 + 18 digits


@pytest.mark.parametrize("number", [TINY, TINIEST, WIDEST, D("0"), D("1"), D("12345.6789"), D("-5.25"),
                                    D("0.12345678901234567"), D("100"), D("1E+3")])
@pytest.mark.parametrize("dialect", [SQLITE, PG], ids=["sqlite", "postgres"])
def test_round_trip_is_exact(number, dialect):
    stored = T.process_bind_param(number, dialect)
    assert T.process_result_value(stored, dialect) == number


def test_sqlite_stores_canonical_plain_text():
    assert T.process_bind_param(D("1E-8"), SQLITE) == "0.00000001"
    assert T.process_bind_param(D("1E+3"), SQLITE) == "1000"
    assert T.process_bind_param(D("1.500"), SQLITE) == "1.5"
    assert T.process_bind_param(D("-0"), SQLITE) == "0"
    assert T.process_bind_param(WIDEST, SQLITE) == "99999999999999999999.999999999999999999"
    assert T.process_bind_param(7, SQLITE) == "7"
    # The longest possible value fits VARCHAR(40). (copy_negate is exact; `-x` would round to 28 digits.)
    assert len(canonical_text(WIDEST.copy_negate())) == 40


def test_postgres_gets_the_exact_decimal_object():
    assert T.process_bind_param(TINY, PG) == TINY
    assert isinstance(T.process_bind_param(TINY, PG), D)


def test_column_types_per_dialect():
    assert str(T.dialect_impl(SQLITE).type_engine(SQLITE).compile(SQLITE)) == "VARCHAR(40)"
    assert str(T.dialect_impl(PG).type_engine(PG).compile(PG)) == "NUMERIC(38, 18)"


@pytest.mark.parametrize("bad", [0.1, 1.0, "1.5", b"1", [1], True, False])
@pytest.mark.parametrize("dialect", [SQLITE, PG], ids=["sqlite", "postgres"])
def test_wrong_types_are_refused(bad, dialect):
    with pytest.raises(TypeError):
        T.process_bind_param(bad, dialect)


@pytest.mark.parametrize("bad", [D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity")])
@pytest.mark.parametrize("dialect", [SQLITE, PG], ids=["sqlite", "postgres"])
def test_non_finite_numbers_are_refused(bad, dialect):
    with pytest.raises(ValueError, match="finite"):
        T.process_bind_param(bad, dialect)


@pytest.mark.parametrize("bad", [
    D("0.0000000000000000001"),  # 19 fractional digits: would be rounded
    D("1.0000000000000000001"),
    D("100000000000000000000"),  # 21 integer digits
    D("1E+1000"), D("1E-1000"),
])
@pytest.mark.parametrize("dialect", [SQLITE, PG], ids=["sqlite", "postgres"])
def test_numbers_that_do_not_fit_are_refused_not_rounded(bad, dialect):
    with pytest.raises(ValueError, match="does not fit"):
        T.process_bind_param(bad, dialect)


def test_none_passes_through():
    assert T.process_bind_param(None, SQLITE) is None and T.process_result_value(None, PG) is None


def test_trailing_zeros_beyond_18_places_are_fine():
    assert T.process_bind_param(D("1.5000000000000000000000"), SQLITE) == "1.5"


def test_canonical_text_rules():
    assert [canonical_text(D(x)) for x in ("0.00", "-0", "1E-8", "1.20", "100", "1E+2", "-0.50")] == \
        ["0", "0", "0.00000001", "1.2", "100", "100", "-0.5"]
    with pytest.raises(ValueError):
        canonical_text(D("NaN"))


# --- the same text on every database (found by the first PostgreSQL CI run) ---

# What each database really hands back for the same stored number. PostgreSQL pads to the column scale.
RETURNED = [
    ("105", "105", "105.000000000000000000"),
    ("12.5", "12.5", "12.500000000000000000"),
    ("0.00000001", "0.00000001", "0.000000010000000000"),
    ("0.000000000000000001", "0.000000000000000001", "0.000000000000000001"),
    ("0", "0", "0.000000000000000000"),
    ("65432.1", "65432.1", "65432.100000000000000000"),
    (str(WIDEST), str(WIDEST), str(WIDEST)),
]


@pytest.mark.parametrize(("canonical", "from_sqlite", "from_postgres"), RETURNED)
def test_every_database_hands_back_the_same_canonical_decimal(canonical, from_sqlite, from_postgres):
    a = T.process_result_value(from_sqlite, SQLITE)  # SQLite returns the text we stored
    b = T.process_result_value(D(from_postgres), PG)  # psycopg returns a padded Decimal
    assert a == b == D(canonical)
    assert format(a, "f") == format(b, "f") == canonical  # what issue snapshots and audit entries serialize


def test_the_real_postgres_result_chain_gives_the_canonical_decimal():
    """Through SQLAlchemy's own result processor for psycopg (not just our method), no server needed."""
    from sqlalchemy.dialects.postgresql import psycopg
    dialect = psycopg.dialect()
    process = T.dialect_impl(dialect).result_processor(dialect, 1700)
    for canonical, _, padded in RETURNED:
        assert format(process(D(padded)), "f") == canonical


@pytest.mark.parametrize("non_finite", [D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity")])
@pytest.mark.parametrize("dialect", [SQLITE, PG], ids=["sqlite", "postgres"])
def test_reading_a_non_finite_value_raises_instead_of_returning_it(non_finite, dialect):
    """PostgreSQL NUMERIC can hold NaN through raw SQL. We never write it, so reading one means corrupt data."""
    with pytest.raises(ValueError, match="NaN and Infinity"):
        T.process_result_value(non_finite if dialect is PG else str(non_finite), dialect)
    with pytest.raises(ValueError, match="not a finite"):  # and writing stays refused, as before
        T.process_bind_param(non_finite, dialect)

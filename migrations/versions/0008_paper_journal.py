"""Paper exchange journal: head, entries, evidence, refused writes (M5-G4-C-J5, decision D-023).

Revision ID: 0008
Revises: 0006
Created: 2026-12-17. Written by hand to match tradeplat/db.py. NOT run against PostgreSQL (none is available where
this was written): it is exercised only on SQLite by tests/test_migrations.py until CI runs it.

CHAIN. 0008 follows 0006. Milestone 2's branch has its own 0007 (not merged here). When both land, add an Alembic merge
revision (down_revision = ("0007", "0008")); do NOT renumber either (D-023, item 7).

Four new tables, nothing existing is touched. No order, balance or execution credential column exists: the journal
stores canonical evidence records of a SIMULATED exchange.

APPEND-ONLY. Triggers refuse UPDATE, DELETE and (PostgreSQL) TRUNCATE on paper_journal_entries,
paper_journal_evidence and paper_journal_conflicts. paper_journal_head is the one mutable row: a trigger refuses DELETE,
TRUNCATE, a change of journal_id or genesis_hash, and any backwards move of head_seq or writer_epoch. A privileged role
(the table owner, a superuser) can still drop the triggers: this is tamper EVIDENCE for ordinary code paths,
and the hash
chain plus tradeplat/paper/recovery.py remain the independent check. Triggers are written twice (SQLite RAISE(ABORT),
PostgreSQL plpgsql); the PostgreSQL branch has NOT been run (none available where this was written).

SINGLE WRITER. The writer takes a PostgreSQL advisory lock and compare-and-sets paper_journal_head
(head_seq, head_hash, writer_epoch) in the same transaction that inserts the unit's entry and evidence rows.

DOWNGRADE ERASES the journal and is refused while any journal table holds a row, unless Alembic is run with
`-x confirm_erase_paper_journal=yes`. STOP EVERY WRITER FIRST; never run it against an operational database.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0008"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# drop order: children first
TABLES = ("paper_journal_conflicts", "paper_journal_evidence", "paper_journal_entries", "paper_journal_head")
CONFIRM = "confirm_erase_paper_journal"


def hash64(column: str) -> str:
    return f"length({column}) = 64 AND {column} = lower({column})"


def ck(table: str, name: str, expression: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(expression, name=op.f(f"ck_{table}_{name}"))


def upgrade() -> None:
    op.create_table(
        "paper_journal_head",
        sa.Column("journal_id", sa.String(length=32), nullable=False),
        sa.Column("genesis_hash", sa.String(length=64), nullable=False),
        sa.Column("head_seq", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("head_hash", sa.String(length=64), nullable=False),
        sa.Column("writer_epoch", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("journal_id", name=op.f("pk_paper_journal_head")),
        ck("paper_journal_head", "genesis_shape", hash64("genesis_hash")),
        ck("paper_journal_head", "head_shape", hash64("head_hash")),
        ck("paper_journal_head", "seq_nonneg", "head_seq >= 0"),
        ck("paper_journal_head", "epoch_nonneg", "writer_epoch >= 0"),
    )
    op.create_table(
        "paper_journal_entries",
        sa.Column("seq", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("prev_hash", sa.String(length=64), nullable=False),
        sa.Column("entry_hash", sa.String(length=64), nullable=False),
        sa.Column("writer_epoch", sa.BigInteger(), nullable=False),
        sa.Column("unit_type", sa.String(length=32), nullable=False),
        sa.Column("unit_key", sa.String(length=200), nullable=False),
        sa.Column("committed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("seq", name=op.f("pk_paper_journal_entries")),
        sa.UniqueConstraint("unit_type", "unit_key", name=op.f("uq_paper_journal_entries_unit")),
        sa.UniqueConstraint("entry_hash", name=op.f("uq_paper_journal_entries_entry_hash")),
        ck("paper_journal_entries", "seq_positive", "seq >= 1"),
        ck("paper_journal_entries", "prev_shape", hash64("prev_hash")),
        ck("paper_journal_entries", "entry_shape", hash64("entry_hash")),
        ck("paper_journal_entries", "epoch_nonneg", "writer_epoch >= 0"),
        ck("paper_journal_entries", "unit_set", "length(trim(unit_type)) > 0 AND length(trim(unit_key)) > 0"),
    )
    op.create_table(
        "paper_journal_evidence",
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("pos", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("stream", sa.String(length=32), nullable=False),
        sa.Column("ident", sa.String(length=200), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("record", sa.JSON(), nullable=False),
        sa.Column("order_id", sa.String(length=200), nullable=True),
        sa.Column("ordinal", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("seq", "pos", name=op.f("pk_paper_journal_evidence")),
        sa.ForeignKeyConstraint(["seq"], ["paper_journal_entries.seq"],
                                name=op.f("fk_paper_journal_evidence_seq_paper_journal_entries")),
        sa.UniqueConstraint("stream", "ident", name=op.f("uq_paper_journal_evidence_identity")),
        sa.UniqueConstraint("order_id", "ordinal", name=op.f("uq_paper_journal_evidence_order_ordinal")),
        ck("paper_journal_evidence", "pos_nonneg", "pos >= 0"),
        ck("paper_journal_evidence", "identity_set", "length(trim(stream)) > 0 AND length(trim(ident)) > 0"),
        ck("paper_journal_evidence", "fingerprint_shape", hash64("fingerprint")),
        ck("paper_journal_evidence", "order_pair", "(order_id IS NULL AND ordinal IS NULL) OR "
                                                   "(order_id IS NOT NULL AND ordinal IS NOT NULL AND ordinal >= 0)"),
    )
    op.create_table(
        "paper_journal_conflicts",
        sa.Column("conflict_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("unit_type", sa.String(length=32), nullable=False),
        sa.Column("unit_key", sa.String(length=200), nullable=False),
        sa.Column("writer_epoch", sa.BigInteger(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("conflict_id", name=op.f("pk_paper_journal_conflicts")),
        ck("paper_journal_conflicts", "code_set", "length(trim(code)) > 0"),
    )
    _triggers(op.get_context().dialect.name)


APPEND_ONLY = ("paper_journal_entries", "paper_journal_evidence", "paper_journal_conflicts")


def _triggers(dialect: str) -> None:
    if dialect == "sqlite":
        for table in APPEND_ONLY:
            for action in ("UPDATE", "DELETE"):
                op.execute(f"CREATE TRIGGER trg_{table}_no_{action.lower()} BEFORE {action} ON {table} "
                           f"BEGIN SELECT RAISE(ABORT, '{table} is append-only - {action} refused'); END")
        op.execute("CREATE TRIGGER trg_paper_journal_head_no_delete BEFORE DELETE ON paper_journal_head "
                   "BEGIN SELECT RAISE(ABORT, 'paper_journal_head is never deleted'); END")
        op.execute("CREATE TRIGGER trg_paper_journal_head_guard BEFORE UPDATE ON paper_journal_head "
                   "WHEN NEW.journal_id IS NOT OLD.journal_id OR NEW.genesis_hash IS NOT OLD.genesis_hash "
                   "OR NEW.head_seq < OLD.head_seq OR NEW.writer_epoch < OLD.writer_epoch "
                   "BEGIN SELECT RAISE(ABORT, 'paper_journal_head update refused - identity is fixed and the head "
                   "only moves forward'); END")
    elif dialect == "postgresql":
        op.execute("CREATE FUNCTION paper_journal_reject() RETURNS trigger LANGUAGE plpgsql AS $fn$ "
                   "BEGIN RAISE EXCEPTION USING MESSAGE = TG_TABLE_NAME || ' is append-only - ' || TG_OP "
                   "|| ' refused', "
                   "ERRCODE = 'integrity_constraint_violation'; END $fn$")
        for table in (*APPEND_ONLY, "paper_journal_head"):
            op.execute(f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
                       "FOR EACH STATEMENT EXECUTE FUNCTION paper_journal_reject()")
        for table in APPEND_ONLY:
            op.execute(f"CREATE TRIGGER trg_{table}_no_change BEFORE UPDATE OR DELETE ON {table} "
                       "FOR EACH ROW EXECUTE FUNCTION paper_journal_reject()")
        op.execute("CREATE FUNCTION paper_journal_head_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$ "
                   "BEGIN IF TG_OP = 'DELETE' THEN RAISE EXCEPTION USING MESSAGE = 'paper_journal_head is never "
                   "deleted', ERRCODE = 'integrity_constraint_violation'; END IF; "
                   "IF NEW.journal_id IS DISTINCT FROM OLD.journal_id OR NEW.genesis_hash IS DISTINCT FROM "
                   "OLD.genesis_hash OR NEW.head_seq < OLD.head_seq OR NEW.writer_epoch < OLD.writer_epoch THEN "
                   "RAISE EXCEPTION USING MESSAGE = 'paper_journal_head update refused - identity is fixed and the "
                   "head only moves forward', ERRCODE = 'integrity_constraint_violation'; END IF; RETURN NEW; END $fn$")
        op.execute("CREATE TRIGGER trg_paper_journal_head_guard BEFORE UPDATE OR DELETE ON paper_journal_head "
                   "FOR EACH ROW EXECUTE FUNCTION paper_journal_head_guard()")
    else:
        raise RuntimeError(f"migration 0008 has no trigger definitions for {dialect}: refusing to create the journal")


def downgrade() -> None:
    bind = op.get_bind()
    if context.get_x_argument(as_dictionary=True).get(CONFIRM) != "yes":
        for table in TABLES:
            if bind.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar():  # noqa: S608 - fixed table names
                raise RuntimeError(f"{table} holds rows: downgrade would erase the journal; "
                                   f"stop every writer, then run alembic with -x {CONFIRM}=yes")
    for table in TABLES:
        op.drop_table(table)
    if op.get_context().dialect.name == "postgresql":
        for function in ("paper_journal_head_guard", "paper_journal_reject"):
            op.execute(f"DROP FUNCTION IF EXISTS {function}()")

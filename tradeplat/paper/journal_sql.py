"""SQL-backed journal (M5-G4-C-J6): the in-memory store plus durability in the 0008 tables.

Every check stays in `InMemoryJournal.commit`. This class adds one database transaction per accepted unit: a
compare-and-set on the single head row (sequence, hash, writer epoch), then the entry and its evidence rows. If the
transaction fails, the in-memory append is undone, so memory and database never disagree about the head.
A lost acknowledgement (AckLost) is raised only after the unit is durable.

Tested on SQLite only; the PostgreSQL branch of migration 0008 is still unrun (see TRADING_ENGINE.md, known limits).
"""
from typing import Any, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.orm import Session, sessionmaker

from tradeplat.db import (
    PaperJournalConflictRow,
    PaperJournalEntryRow,
    PaperJournalEvidenceRow,
    PaperJournalHeadRow,
    SystemState,
)
from tradeplat.paper.journal import (
    AckLost,
    CommitResult,
    InMemoryJournal,
    JournalEntry,
    JournalError,
    JournalUnit,
    StaleWriter,
)
from tradeplat.paper.journal_records import Evidence


class SqlJournal(InMemoryJournal):
    sm: sessionmaker[Session] | None = None
    journal_id: str = "paper"

    @classmethod
    def open(cls, sm: sessionmaker[Session], genesis: str, journal_id: str = "paper") -> SqlJournal:
        """Create the head row on first use; otherwise load the stored chain. Refuses a foreign genesis or a head row
        that disagrees with the stored entries. Does not judge chain validity: `verify()` / recovery do that."""
        return cast(SqlJournal, cls._read(sm, genesis, journal_id))  # None only without a genesis

    @classmethod
    def _read(cls, sm: sessionmaker[Session], genesis: str | None, journal_id: str) -> SqlJournal | None:
        """One transaction for the whole read. No genesis = read only: never creates, any identity accepted."""
        with sm() as s, s.begin():
            if s.get_bind().dialect.name == "postgresql":  # head, entries and evidence from one snapshot
                s.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            head = s.get(PaperJournalHeadRow, journal_id)
            if head is None:
                if genesis is None:
                    return None
                j = cls(genesis)
                j.sm, j.journal_id = sm, journal_id
                s.add(PaperJournalHeadRow(journal_id=journal_id, genesis_hash=genesis, head_seq=0, head_hash=genesis,
                                          writer_epoch=0))
                return j
            if genesis is not None and head.genesis_hash != genesis:
                raise JournalError("the stored journal has another genesis identity")
            j = cls(head.genesis_hash)
            j.sm, j.journal_id = sm, journal_id
            rows = list(s.scalars(select(PaperJournalEntryRow).order_by(PaperJournalEntryRow.seq)))
            ev: dict[int, list[Evidence]] = {}
            for er in s.scalars(select(PaperJournalEvidenceRow).order_by(PaperJournalEvidenceRow.seq,
                                                                          PaperJournalEvidenceRow.pos)):
                ev.setdefault(er.seq, []).append(Evidence(er.stream, er.ident, tuple(er.record)))
            for r in rows:
                unit = JournalUnit(r.unit_type, r.unit_key, tuple(ev.get(r.seq, ())))
                j.entries.append(JournalEntry(r.seq, r.prev_hash, r.entry_hash, r.writer_epoch, unit))
            if head.head_seq != len(j.entries) or head.head_hash != j.head_hash:
                raise JournalError("the head row disagrees with the stored entries")
            j.epoch = head.writer_epoch
        for en in j.entries:
            j._index(en)
        return j

    @classmethod
    def load(cls, sm: sessionmaker[Session], journal_id: str = "paper") -> SqlJournal | None:
        """Open an existing journal for reading, whatever its genesis. None when none was ever created."""
        return cls._read(sm, None, journal_id)

    def _index(self, en: JournalEntry) -> None:
        self._by_key[(en.unit.unit_type, en.unit.unit_key)] = en.seq
        for e in en.unit.evidence:
            self._ids.add((e.stream, e.ident))
            if e.stream == "order_event":
                self._ordinals[e.record[3]] = e.record[5] + 1

    def _unindex(self, en: JournalEntry) -> None:
        self._by_key.pop((en.unit.unit_type, en.unit.unit_key), None)
        for e in reversed(en.unit.evidence):
            self._ids.discard((e.stream, e.ident))
            if e.stream == "order_event":
                if e.record[5] == 0:
                    self._ordinals.pop(e.record[3], None)
                else:
                    self._ordinals[e.record[3]] = e.record[5]

    def _sm(self) -> sessionmaker[Session]:
        if self.sm is None:
            raise JournalError("the SQL journal was not opened with SqlJournal.open")
        return self.sm

    def take_over(self, expected_epoch: int) -> int:
        sm = self._sm()
        with sm() as s, s.begin():
            n = cast(CursorResult[Any], s.execute(update(PaperJournalHeadRow).where(
                PaperJournalHeadRow.journal_id == self.journal_id, PaperJournalHeadRow.writer_epoch == expected_epoch,
            ).values(writer_epoch=expected_epoch + 1))).rowcount
        if n != 1:
            raise StaleWriter("the writer epoch moved")
        self.epoch = expected_epoch + 1
        return self.epoch

    def _refuse(self, code: str, unit: JournalUnit, exc: type[JournalError], text: str) -> Any:
        sm = self._sm()
        try:
            with sm() as s, s.begin():
                s.add(PaperJournalConflictRow(code=code, unit_type=unit.unit_type[:32], unit_key=unit.unit_key[:200],
                                              writer_epoch=self.epoch))
        except BaseException:
            self.failed_closed = True  # an unrecorded refusal must never be followed by silent writes
            raise
        return super()._refuse(code, unit, exc, text)

    def _persist(self, en: JournalEntry) -> None:
        sm = self._sm()
        with sm() as s, s.begin():
            n = cast(CursorResult[Any], s.execute(update(PaperJournalHeadRow).where(
                PaperJournalHeadRow.journal_id == self.journal_id, PaperJournalHeadRow.head_seq == en.seq - 1,
                PaperJournalHeadRow.head_hash == en.prev_hash, PaperJournalHeadRow.writer_epoch == en.writer_epoch,
            ).values(head_seq=en.seq, head_hash=en.entry_hash))).rowcount
            if n != 1:
                raise StaleWriter("another writer moved the journal head")
            # The emergency stop beats a buy fill in the same transaction that would save it. The update above locks the
            # head row, and engaging waits for that lock before it commits: either the stop is already visible here,
            # or it takes effect after this fill.
            if any(e.stream == "fill" and e.record[4] == "BUY" for e in en.unit.evidence) and s.scalar(
                    select(SystemState.kill_switch).where(SystemState.id == 1)):
                raise JournalError("the emergency stop is on: this buy was not filled")
            s.add(PaperJournalEntryRow(seq=en.seq, prev_hash=en.prev_hash, entry_hash=en.entry_hash,
                                       writer_epoch=en.writer_epoch, unit_type=en.unit.unit_type,
                                       unit_key=en.unit.unit_key))
            s.flush()  # the entry row must exist before its evidence rows
            for pos, e in enumerate(en.unit.evidence):
                order = e.stream == "order_event"
                s.add(PaperJournalEvidenceRow(
                    seq=en.seq, pos=pos, stream=e.stream, ident=e.ident, fingerprint=e.fingerprint,
                    record=list(e.record), order_id=e.record[3] if order else None,
                    ordinal=e.record[5] if order else None))

    def commit(self, unit: JournalUnit, writer_epoch: int) -> CommitResult:
        try:
            res = super().commit(unit, writer_epoch)
        except AckLost:
            # appended in memory; make it durable first, then report the loss
            res = None
        if res is not None and res.replayed:
            return res
        en = self.entries[-1]
        try:
            self._persist(en)
        except BaseException as exc:
            self.entries.pop()
            self._unindex(en)
            if isinstance(exc, StaleWriter):
                self._refuse("STALE_WRITER", unit, StaleWriter, "another writer moved the journal head")
            raise
        if res is None:  # the acknowledgement was lost, but the unit is now durable
            raise AckLost
        return res

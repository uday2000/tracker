"""Which demat account a broker account settles into (issue #154).

One function answers the question for replay, Data Health, Settings, MCP and API:
a. the person's stored choice (`account_links`, one row per broker account);
b. else proven by the files: the broker's trades appearing in exactly one demat's depository rows
   (the existing settlement matching; a contradiction proves nothing);
c. else, if the person has only one demat in all records, that demat (as before #154);
d. else unknown.

Proven and single-demat links are worked out when needed and never stored.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.ledger.models import Account, Ledger, is_demat_security, is_demat_security_kind
from chavanni.core.ledger.quality import folio_covers, is_unnumbered_folio
from chavanni.core.ledger.settlement import (
    DEPOSITORY_ACCOUNT_KINDS,
    is_depository_row,
    match_live_events,
)

LINK_UNVERIFIED_REASON = (
    "This sale may have used shares from another demat. Choose the demat of {broker} in Settings."
)
LINK_UNVERIFIED_HOLDING_REASON = (
    "This holding's cost may depend on shares from another demat. "
    "Choose the demat of {broker} in Settings."
)
OUTSIDE_DEMAT_LABEL = "A demat that isn't in Chavanni"


def account_role(acc: Account) -> str:
    """Demat statement account, broker, numbered folio or folio without a number."""
    if acc.kind == "mf_folio":
        return "unnumbered_folio" if is_unnumbered_folio(acc.external_id) else "numbered_folio"
    if acc.kind == "broker":
        return "broker"
    if acc.kind == "demat":
        inst = (acc.institution or "").strip().upper()
        if inst in ("CDSL", "NSDL"):
            return "demat"
        return "broker"
    return "broker"


def account_role_of_fields(kind: str, institution: str | None, external_id: str | None = None) -> str:
    """Role from stored account columns (also used by archive validation)."""
    if kind == "mf_folio":
        return "unnumbered_folio" if is_unnumbered_folio(external_id or "") else "numbered_folio"
    if kind == "broker":
        return "broker"
    if kind == "demat":
        inst = (institution or "").strip().upper()
        return "demat" if inst in ("CDSL", "NSDL") else "broker"
    return "broker"


def _live(acc: Account | None) -> bool:
    return acc is not None and acc.status == "active" and acc.superseded_by is None


def _account_key(acc: Account) -> tuple[object, ...]:
    return (acc.kind, acc.institution, acc.external_id, acc.id)


@dataclass(frozen=True, slots=True)
class LinkInfo:
    """What the app knows about a broker account's demat."""

    account_id: int
    demat_id: int | None
    source: str | None  # "user" | "files" | "only" | "outside" | None
    possible_demats: tuple[int, ...] = ()
    outside_possible: bool = False

    @property
    def known(self) -> bool:
        return self.demat_id is not None or self.source == "outside"

    @property
    def outside(self) -> bool:
        return self.source == "outside"

    @property
    def unknown(self) -> bool:
        return (
            self.demat_id is None
            and self.source is None
            and len(self.possible_demats) + (1 if self.outside_possible else 0) > 1
        )


class AccountLinks:
    """Link resolution for one ledger, optionally with replay-forced assignments."""

    def __init__(
        self,
        ledger: Ledger,
        forced: Mapping[int, int | None] | None = None,
    ) -> None:
        self.ledger = ledger
        self.forced = dict(forced) if forced else {}
        self._proven: dict[int, int] | None = None
        self._demats: dict[str, tuple[int, ...]] | None = None
        self._brokers: dict[str, tuple[int, ...]] | None = None
        self._info: dict[int, LinkInfo] = {}
        self._labels: dict[int, str] = {}
        self._reasons: dict[int, str] = {}
        self._holding_reasons: dict[int, str] = {}
        self._folio_insts: dict[int, frozenset[int]] | None = None
        self._demat_funds_cache: dict[str, set[int]] | None = None
        self._broker_insts_cache: dict[int, frozenset[int]] | None = None
        self._folio_link_cache: dict[tuple[int, int], int | None] = {}
        self._folio_block_cache: dict[tuple[int, int], str | None] = {}
        self._folio_detail_periods_cache: dict[int, tuple[tuple[object, object], ...]] = {}

    def _demats_for(self, pan: str | None) -> tuple[int, ...]:
        if not pan:
            return ()
        if self._demats is None:
            grouped: dict[str, list[Account]] = defaultdict(list)
            for acc in self.ledger.accounts.values():
                if acc.owner_pan and account_role(acc) == "demat" and _live(acc):
                    grouped[acc.owner_pan].append(acc)
            self._demats = {
                owner: tuple(a.id for a in sorted(accs, key=_account_key))
                for owner, accs in grouped.items()
            }
        return self._demats.get(pan, ())

    def _brokers_for(self, pan: str | None) -> tuple[int, ...]:
        if not pan:
            return ()
        if self._brokers is None:
            grouped: dict[str, list[Account]] = defaultdict(list)
            for acc in self.ledger.accounts.values():
                if acc.owner_pan and account_role(acc) == "broker" and _live(acc):
                    grouped[acc.owner_pan].append(acc)
            self._brokers = {
                owner: tuple(a.id for a in sorted(accs, key=_account_key))
                for owner, accs in grouped.items()
            }
        return self._brokers.get(pan, ())

    def _proven_links(self) -> dict[int, int]:
        if self._proven is not None:
            return self._proven
        accounts = self.ledger.accounts
        source_map = self.ledger.source_events or self.ledger.memo.get("_source_events")
        events = (
            list(source_map.values())
            if isinstance(source_map, Mapping) and source_map
            else [ev for ev in self.ledger.events if ev.event_type != "REVERSAL"]
        )
        by_id = {ev.id: ev for ev in events}
        matches = self.ledger.settlement_matches or self.ledger.memo.get("_settlement_matches")
        if not isinstance(matches, Mapping):
            if not any(
                isinstance(ev.detail, dict)
                and ev.detail.get("cdsl_depository_txn")
                for ev in events
            ):
                self._proven = {}
                return self._proven
            matches = match_live_events(events, accounts)
        appearances: dict[int, set[int]] = defaultdict(set)
        unique: dict[int, set[int]] = defaultdict(set)
        for match in matches.values():
            if match.settled <= 0:
                continue
            row_ev = by_id.get(match.row.key)
            if row_ev is None:
                continue
            row_acc = accounts.get(row_ev.account_id)
            if (
                not _live(row_acc)
                or row_acc is None
                or account_role(row_acc) != "demat"
                or not row_acc.owner_pan
            ):
                continue
            demat_id = row_acc.id
            for alloc in match.allocations:
                brokers: set[int] = set()
                for ref in alloc.refs:
                    trade_ev = by_id.get(ref)
                    if trade_ev is None:
                        continue
                    trade_acc = accounts.get(trade_ev.account_id)
                    if (
                        not _live(trade_acc)
                        or trade_acc is None
                        or account_role(trade_acc) != "broker"
                        or trade_acc.owner_pan != row_acc.owner_pan
                    ):
                        continue
                    brokers.add(trade_acc.id)
                for broker_id in brokers:
                    appearances[broker_id].add(demat_id)
                    if len(brokers) == 1:
                        unique[broker_id].add(demat_id)
        proven: dict[int, int] = {}
        for broker_id, demats in appearances.items():
            if len(demats) == 1:
                only = next(iter(demats))
                if only in unique.get(broker_id, set()):
                    proven[broker_id] = only
        self._proven = proven
        return proven

    def _stored(self, broker: Account) -> tuple[bool, int | None]:
        """(a stored row exists, its demat id or None for a demat outside Chavanni)."""
        if broker.id not in self.ledger.account_links:
            return False, None
        target = self.ledger.account_links[broker.id]
        if target is None:
            return True, None
        demat = self.ledger.accounts.get(int(target))
        if (
            not _live(demat)
            or demat is None
            or account_role(demat) != "demat"
            or not broker.owner_pan
            or demat.owner_pan != broker.owner_pan
        ):
            return False, None
        return True, demat.id

    def info(self, account_id: int) -> LinkInfo:
        cached = self._info.get(account_id)
        if cached is not None:
            return cached
        acc = self.ledger.accounts.get(account_id)
        if (
            acc is None
            or not _live(acc)
            or account_role(acc) != "broker"
            or not acc.owner_pan
        ):
            info = LinkInfo(account_id, None, None, ())
            self._info[account_id] = info
            return info
        candidates = self._demats_for(acc.owner_pan)
        if account_id in self.forced:
            value = self.forced[account_id]
            if value is None:
                info = LinkInfo(account_id, None, "outside")
            elif value in candidates:
                info = LinkInfo(account_id, value, "user", (value,))
            else:
                info = LinkInfo(account_id, None, None, candidates)
            self._info[account_id] = info
            return info
        has_stored, chosen = self._stored(acc)
        if has_stored:
            if chosen is None:
                info = LinkInfo(account_id, None, "outside")
            else:
                info = LinkInfo(account_id, chosen, "user", (chosen,))
        elif (proven := self._proven_links().get(account_id)) is not None:
            info = LinkInfo(account_id, proven, "files", (proven,))
        elif len(candidates) == 1 and len(self._brokers_for(acc.owner_pan)) == 1:
            info = LinkInfo(account_id, candidates[0], "only", candidates)
        else:
            outside_possible = len(candidates) == 1 and len(self._brokers_for(acc.owner_pan)) >= 2
            info = LinkInfo(
                account_id,
                None,
                None,
                candidates,
                outside_possible=outside_possible,
            )
        self._info[account_id] = info
        return info

    def only_queue(self, pan: str | None) -> bool:
        """True when one demat and one broker are all the person has, and settle together."""
        brokers = self._brokers_for(pan)
        return (
            len(self._demats_for(pan)) == 1
            and len(brokers) == 1
            and not self.info(brokers[0]).outside
        )

    def demat_of(self, account_id: int) -> int | None:
        acc = self.ledger.accounts.get(account_id)
        if acc is not None and account_role(acc) == "demat" and _live(acc):
            return acc.id
        return self.info(account_id).demat_id

    def proven_demat(self, account_id: int) -> int | None:
        """The demat the files prove for this broker, even when a stored choice overrides it."""
        acc = self.ledger.accounts.get(account_id)
        if (
            acc is None
            or not _live(acc)
            or account_role(acc) != "broker"
            or not acc.owner_pan
        ):
            return None
        return self._proven_links().get(account_id)

    def source(self, account_id: int) -> str | None:
        return self.info(account_id).source

    def possible_demats(self, account_id: int) -> tuple[int, ...]:
        acc = self.ledger.accounts.get(account_id)
        if acc is None or account_role(acc) != "broker" or not acc.owner_pan:
            return ()
        return self.info(account_id).possible_demats

    def possible_choices(self, account_id: int) -> tuple[int | None, ...]:
        """Every demat choice for a broker: ids, and None for a demat outside Chavanni."""
        info = self.info(account_id)
        if info.source == "outside":
            return (None,)
        if info.demat_id is not None:
            return (info.demat_id,)
        if info.unknown:
            return tuple(info.possible_demats) + ((None,) if info.outside_possible else ())
        return tuple(info.possible_demats)

    def holder_demats(self, account_id: int) -> tuple[int, ...]:
        """All active demats of the broker account's holder (the choices in Settings)."""
        acc = self.ledger.accounts.get(account_id)
        if acc is None or account_role(acc) != "broker" or not acc.owner_pan:
            return ()
        return self._demats_for(acc.owner_pan)

    def holder_folios(self, account_id: int) -> tuple[int, ...]:
        """All active mutual fund folios of the broker account's holder."""
        acc = self.ledger.accounts.get(account_id)
        if acc is None or account_role(acc) != "broker" or not acc.owner_pan:
            return ()
        found = [
            a
            for a in self.ledger.accounts.values()
            if a.owner_pan == acc.owner_pan
            and _live(a)
            and account_role(a) in ("numbered_folio", "unnumbered_folio")
        ]
        found.sort(key=_account_key)
        return tuple(a.id for a in found)

    def holder_folios_for_instrument(
        self, account_id: int, instrument_id: int
    ) -> tuple[int, ...]:
        """Holder folios that hold this fund (the Settings choices for one fund)."""
        insts = self._folio_instruments()
        out = [
            fid
            for fid in self.holder_folios(account_id)
            if instrument_id in insts.get(fid, ())
        ]
        # Include a stored target even if its rows were edited away.
        target = self.ledger.folio_links.get((account_id, instrument_id))
        if target is not None and target not in out:
            folio = self.ledger.accounts.get(target)
            if folio is not None and _live(folio):
                out.append(target)
        return tuple(out)

    def _folio_instruments(self) -> dict[int, frozenset[int]]:
        if self._folio_insts is not None:
            return self._folio_insts
        grouped: dict[int, set[int]] = defaultdict(set)
        for ev in self.ledger.events:
            acc = self.ledger.accounts.get(ev.account_id)
            if acc is not None and account_role(acc) in ("numbered_folio", "unnumbered_folio"):
                grouped[acc.id].add(ev.instrument_id)
        for snap in self.ledger.snapshots:
            acc = self.ledger.accounts.get(snap.account_id)
            if acc is not None and account_role(acc) in ("numbered_folio", "unnumbered_folio"):
                grouped[acc.id].add(snap.instrument_id)
        self._folio_insts = {aid: frozenset(ids) for aid, ids in grouped.items()}
        return self._folio_insts

    def _broker_instruments(self) -> dict[int, frozenset[int]]:
        if self._broker_insts_cache is not None:
            return self._broker_insts_cache
        grouped: dict[int, set[int]] = defaultdict(set)
        events = (
            list(self.ledger.source_events.values())
            if self.ledger.source_events
            else self.ledger.events
        )
        for ev in events:
            acc = self.ledger.accounts.get(ev.account_id)
            if acc is not None and account_role(acc) == "broker":
                grouped[acc.id].add(ev.instrument_id)
        for snap in self.ledger.snapshots:
            acc = self.ledger.accounts.get(snap.account_id)
            if acc is not None and account_role(acc) == "broker":
                grouped[acc.id].add(snap.instrument_id)
        self._broker_insts_cache = {aid: frozenset(ids) for aid, ids in grouped.items()}
        return self._broker_insts_cache

    def _demat_funds(self) -> dict[str, set[int]]:
        """Funds that a demat statement, depository file or demat balance shows for a person."""
        if self._demat_funds_cache is not None:
            return self._demat_funds_cache
        found: dict[str, set[int]] = defaultdict(set)
        events = (
            list(self.ledger.source_events.values())
            if self.ledger.source_events
            else self.ledger.events
        )
        for ev in events:
            acc = self.ledger.accounts.get(ev.account_id)
            if (
                acc is None
                or not acc.owner_pan
                or account_role(acc) != "demat"
                or ev.event_type == "REVERSAL"
            ):
                continue
            if abs(ev.quantity) > 0 or is_depository_row(ev):
                found[acc.owner_pan].add(ev.instrument_id)
        for snap in self.ledger.snapshots:
            acc = self.ledger.accounts.get(snap.account_id)
            if (
                acc is not None
                and acc.owner_pan
                and account_role(acc) == "demat"
                and abs(snap.reported_units) > 0
            ):
                found[acc.owner_pan].add(snap.instrument_id)
        self._demat_funds_cache = {pan: set(ids) for pan, ids in found.items()}
        return self._demat_funds_cache

    def demat_has_fund(self, pan: str | None, instrument_id: int) -> bool:
        return bool(pan) and instrument_id in self._demat_funds().get(pan, set())

    def _live_folio(self, broker: Account, target_id: int) -> Account | None:
        target = self.ledger.accounts.get(int(target_id))
        if (
            target is None
            or not _live(target)
            or account_role(target) not in ("numbered_folio", "unnumbered_folio")
            or not broker.owner_pan
            or target.owner_pan != broker.owner_pan
        ):
            return None
        return target

    def stored_folio(self, account_id: int, instrument_id: int) -> int | None:
        acc = self.ledger.accounts.get(account_id)
        if acc is None or account_role(acc) != "broker":
            return None
        raw = self.ledger.folio_links.get((account_id, instrument_id))
        if raw is None:
            return None
        target = self._live_folio(acc, raw)
        return target.id if target is not None else None

    def _folio_detailed_periods(self, folio_id: int) -> tuple[tuple[object, object], ...]:
        cached = self._folio_detail_periods_cache.get(folio_id)
        if cached is not None:
            return cached
        detailed_files = {
            ev.import_file_id
            for ev in self.ledger.events
            if ev.account_id == folio_id
            and ev.import_file_id is not None
            and not (isinstance(ev.detail, dict) and ev.detail.get("summary_cas"))
        }
        periods: list[tuple[object, object]] = []
        for cov in self.ledger.import_coverage:
            if (
                cov.account_id == folio_id
                and cov.import_file_id in detailed_files
                and cov.coverage_start is not None
                and cov.coverage_end is not None
            ):
                periods.append((cov.coverage_start, cov.coverage_end))
        result = tuple(periods)
        self._folio_detail_periods_cache[folio_id] = result
        return result

    @staticmethod
    def _same_purchase(one: object, two: object) -> bool:
        if getattr(one, "trade_date", None) != getattr(two, "trade_date", None):
            return False
        q1 = abs(Decimal(str(getattr(one, "quantity", "0")))).quantize(Decimal("0.001"))
        q2 = abs(Decimal(str(getattr(two, "quantity", "0")))).quantize(Decimal("0.001"))
        if q1 != q2:
            return False
        a1 = abs(Decimal(str(getattr(one, "amount", "0"))))
        a2 = abs(Decimal(str(getattr(two, "amount", "0"))))
        return abs(a1 - a2) <= Decimal("1.00") or a1 == 0 or a2 == 0

    def folio_choice_block_reason(self, account_id: int, instrument_id: int) -> str | None:
        """Why a stored folio choice can't be used, or None when it can (or none is stored)."""
        key = (account_id, instrument_id)
        if key in self._folio_block_cache:
            return self._folio_block_cache[key]
        acc = self.ledger.accounts.get(account_id)
        target = self.stored_folio(account_id, instrument_id)
        if (
            acc is None
            or target is None
            or not _live(acc)
            or account_role(acc) != "broker"
            or not acc.owner_pan
        ):
            self._folio_block_cache[key] = None
            return None
        if self.demat_has_fund(acc.owner_pan, instrument_id):
            reason = "a demat statement or depository row of the same person shows this fund"
            self._folio_block_cache[key] = reason
            return reason
        periods = self._folio_detailed_periods(target)
        if periods:
            folio_purchases = [
                ev
                for ev in self.ledger.events
                if ev.account_id == target
                and ev.instrument_id == instrument_id
                and ev.event_type == "BUY"
                and abs(ev.quantity) > 0
            ]
            used_live: set[int] = set()
            skipped_counts: dict[int, int] = defaultdict(int)
            for ev_id, folio_id, inst_id in self.ledger.skipped_folio_purchases:
                if folio_id == target and inst_id == instrument_id:
                    skipped_counts[ev_id] += 1
            for ev in self.ledger.events:
                if (
                    ev.account_id != account_id
                    or ev.instrument_id != instrument_id
                    or ev.event_type != "BUY"
                    or abs(ev.quantity) <= 0
                ):
                    continue
                if not any(start <= ev.trade_date <= end for start, end in periods):
                    continue
                # A skipped folio row belongs to this very broker purchase; use it once.
                if skipped_counts.get(ev.id, 0) > 0:
                    skipped_counts[ev.id] -= 1
                    continue
                matched_live = None
                for idx, folio_ev in enumerate(folio_purchases):
                    if idx not in used_live and self._same_purchase(ev, folio_ev):
                        matched_live = idx
                        break
                if matched_live is not None:
                    used_live.add(matched_live)
                    continue
                reason = (
                    "the broker account has a purchase inside a detailed statement period "
                    "that this folio doesn't have"
                )
                self._folio_block_cache[key] = reason
                return reason
        self._folio_block_cache[key] = None
        return None

    def folio_separate(self, account_id: int, instrument_id: int) -> bool:
        """True when the person answered that the broker and folio units are separate."""
        acc = self.ledger.accounts.get(account_id)
        if acc is None or not _live(acc) or account_role(acc) != "broker":
            return False
        return (account_id, instrument_id) in self.ledger.folio_separate

    def folio_choice_stored(self, account_id: int, instrument_id: int) -> bool:
        """Whether any answer (a folio or 'separate units') is stored for this broker and fund."""
        return self.stored_folio(account_id, instrument_id) is not None or self.folio_separate(
            account_id, instrument_id
        )

    def folio_of(self, account_id: int, instrument_id: int) -> int | None:
        """The chosen fund folio for this broker and fund, or None when none/blocked."""
        key = (account_id, instrument_id)
        if key in self._folio_link_cache:
            return self._folio_link_cache[key]
        acc = self.ledger.accounts.get(account_id)
        if (
            acc is None
            or not _live(acc)
            or account_role(acc) != "broker"
            or not acc.owner_pan
        ):
            self._folio_link_cache[key] = None
            return None
        if self.folio_choice_block_reason(account_id, instrument_id) is not None:
            self._folio_link_cache[key] = None
            return None
        target = self.stored_folio(account_id, instrument_id)
        self._folio_link_cache[key] = target
        return target

    def folio_choice_blocked(self, account_id: int, instrument_id: int) -> bool:
        return self.folio_choice_block_reason(account_id, instrument_id) is not None

    def folio_pairs(self, account_id: int) -> tuple[tuple[int, tuple[int, ...]], ...]:
        """Broker + fund pairs where the fund is in the broker and in a holder folio."""
        acc = self.ledger.accounts.get(account_id)
        if acc is None or not _live(acc) or account_role(acc) != "broker":
            return ()
        broker_insts = self._broker_instruments().get(account_id, frozenset())
        folio_insts = {
            iid
            for fid, insts in self._folio_instruments().items()
            if (folio := self.ledger.accounts.get(fid)) is not None
            and _live(folio)
            and folio.owner_pan == acc.owner_pan
            for iid in insts
        }
        stored_insts = {
            iid for (bid, iid) in self.ledger.folio_links if bid == account_id
        } | {
            iid for (bid, iid) in self.ledger.folio_separate if bid == account_id
        }
        out: list[tuple[int, tuple[int, ...]]] = []
        for iid in sorted(broker_insts & (folio_insts | stored_insts)):
            out.append((iid, self.holder_folios_for_instrument(account_id, iid)))
        return tuple(out)

    def same_demat(
        self,
        one: int,
        two: int,
        *,
        instrument_kind: str | None = None,
        instrument_id: int | None = None,
        instrument_isin: str | None = None,
    ) -> bool:
        """Whether two accounts are one demat queue (or covering folios)."""
        if one == two:
            return True
        first = self.ledger.accounts.get(one)
        second = self.ledger.accounts.get(two)
        if first is None or second is None:
            return False
        roles = {account_role(first), account_role(second)}
        if roles <= {"numbered_folio", "unnumbered_folio"}:
            return folio_covers(first.external_id, second.external_id) or folio_covers(
                second.external_id, first.external_id
            )
        if instrument_kind == "mutual_fund" and roles in (
            {"broker", "numbered_folio"},
            {"broker", "unnumbered_folio"},
        ):
            broker_acc = first if account_role(first) == "broker" else second
            folio_acc = second if broker_acc is first else first
            return (
                instrument_id is not None
                and self.folio_of(broker_acc.id, instrument_id) == folio_acc.id
            )
        if instrument_kind is not None and not is_demat_security_kind(
            instrument_kind, instrument_isin
        ):
            return False
        if (
            not first.owner_pan
            or first.owner_pan != second.owner_pan
            or not _live(first)
            or not _live(second)
            or not roles <= {"broker", "demat"}
            or first.kind not in DEPOSITORY_ACCOUNT_KINDS
            or second.kind not in DEPOSITORY_ACCOUNT_KINDS
        ):
            return False
        if roles == {"demat"}:
            return False  # different demat accounts are never one queue
        d1 = first.id if account_role(first) == "demat" else self.demat_of(first.id)
        d2 = second.id if account_role(second) == "demat" else self.demat_of(second.id)
        return d1 is not None and d1 == d2

    def possibly_same_demat(
        self,
        one: int,
        two: int,
        *,
        instrument_kind: str | None = None,
        instrument_id: int | None = None,
        instrument_isin: str | None = None,
    ) -> bool:
        """Whether two accounts may be one demat queue when a broker link is still unknown.

        Used only for conservative "could have used those units" marks (undated units): an
        unknown broker could settle into either of its possible demats, while two known separate
        demats are never merged.
        """
        if self.same_demat(
            one,
            two,
            instrument_kind=instrument_kind,
            instrument_isin=instrument_isin,
            instrument_id=instrument_id,
        ):
            return True
        first = self.ledger.accounts.get(one)
        second = self.ledger.accounts.get(two)
        if first is None or second is None:
            return False
        roles = {account_role(first), account_role(second)}
        if roles <= {"numbered_folio", "unnumbered_folio"}:
            return False
        if instrument_kind is not None and not is_demat_security_kind(
            instrument_kind, instrument_isin
        ):
            return False
        if instrument_kind == "mutual_fund" and roles in (
            {"broker", "numbered_folio"},
            {"broker", "unnumbered_folio"},
        ):
            broker_acc = first if account_role(first) == "broker" else second
            folio_acc = second if broker_acc is first else first
            return (
                instrument_id is not None
                and self.folio_of(broker_acc.id, instrument_id) == folio_acc.id
            )
        if (
            not first.owner_pan
            or first.owner_pan != second.owner_pan
            or not _live(first)
            or not _live(second)
            or not roles <= {"broker", "demat"}
            or first.kind not in DEPOSITORY_ACCOUNT_KINDS
            or second.kind not in DEPOSITORY_ACCOUNT_KINDS
        ):
            return False

        def possible(account: Account) -> set[int]:
            if account_role(account) == "demat":
                return {account.id}
            info = self.info(account.id)
            if info.outside:
                return set()
            if info.demat_id is not None:
                return {info.demat_id}
            return set(info.possible_demats)

        return bool(possible(first) & possible(second))

    def broker_for_unverified_sale(self, account_id: int) -> int | None:
        """The unlinked broker whose demat choice can affect a sale in `account_id`."""
        acc = self.ledger.accounts.get(account_id)
        if acc is None or not acc.owner_pan:
            return None
        if account_role(acc) == "broker":
            info = self.info(account_id)
            if info.unknown:
                return account_id
        # A sale in a demat (or a linked broker) may be using an unlinked broker of the same person
        # that could settle into this account.
        for other in sorted(self.ledger.accounts.values(), key=_account_key):
            if (
                other.id != account_id
                and _live(other)
                and account_role(other) == "broker"
                and other.owner_pan == acc.owner_pan
                and self.info(other.id).unknown
                and acc.id in self.info(other.id).possible_demats
            ):
                return other.id
        if account_role(acc) == "broker":
            info = self.info(account_id)
            if info.demat_id is None and info.possible_demats:
                return account_id
        return None

    def reason_for(self, broker_id: int) -> str:
        cached = self._reasons.get(broker_id)
        if cached is not None:
            return cached
        label = self.label(broker_id) or f"account {broker_id}"
        reason = "Not verified: " + LINK_UNVERIFIED_REASON.format(broker=label)
        self._reasons[broker_id] = reason
        return reason

    def holding_reason_for(self, broker_id: int) -> str:
        cached = self._holding_reasons.get(broker_id)
        if cached is not None:
            return cached
        label = self.label(broker_id) or f"account {broker_id}"
        reason = "Not verified: " + LINK_UNVERIFIED_HOLDING_REASON.format(broker=label)
        self._holding_reasons[broker_id] = reason
        return reason

    def label(self, account_id: int) -> str:
        cached = self._labels.get(account_id)
        if cached is not None:
            return cached
        acc = self.ledger.accounts.get(account_id)
        text = (
            format_account_label(acc.institution, acc.external_id, acc.kind)
            if acc is not None
            else ""
        )
        self._labels[account_id] = text
        return text


def account_links(
    ledger: Ledger,
    *,
    forced: Mapping[int, int | None] | None = None,
    use_cache: bool = True,
) -> AccountLinks:
    """The one link resolver for a ledger (cached when no replay assignment is forced)."""
    if forced is None and use_cache:
        key = (
            "_account_links",
            tuple(sorted(ledger.account_links.items())),
            tuple(sorted(ledger.folio_links.items())),
            tuple(sorted(ledger.folio_separate)),
            ledger.skipped_folio_purchases,
            id(ledger.events),
            len(ledger.events),
        )
        cached = ledger.memo.get(key)
        if isinstance(cached, AccountLinks) and cached.ledger is ledger:
            return cached
        links = AccountLinks(ledger)
        ledger.memo[key] = links
        return links
    return AccountLinks(ledger, forced)


def set_account_link(
    conn: sqlite3.Connection,
    account_id: int,
    holds_in_account_id: int | None,
    *,
    outside: bool = False,
    target_kind: str | None = None,
    instrument_id: int | None = None,
) -> dict[str, object]:
    """Store, replace or remove one broker account's demat or per-fund folio choice.

    A demat link (or `outside`) is for every instrument. A folio link belongs to one broker
    account AND one mutual fund (`instrument_id`); choosing one fund's folio never changes
    another fund's link. Passing None with `instrument_id` removes that fund's folio link;
    passing None without it removes the demat link.
    """
    from chavanni.core.db.connect import write_tx
    from chavanni.core.ledger.user_actions import record_user_action

    broker = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if broker is None:
        raise ValueError("Account not found.")
    if broker["status"] != "active" or broker["superseded_by"] is not None:
        raise ValueError("Only an active broker account can be linked.")
    if account_role_of_fields(broker["kind"], broker["institution"], broker["external_id"]) != "broker":
        raise ValueError("Only a broker account can settle into a demat or fund folio account.")
    owner = broker["owner_pan"]
    if not owner:
        raise ValueError("Give the broker account an owner PAN before linking it.")
    if outside and holds_in_account_id is not None:
        raise ValueError("Choose either a demat account or a demat outside Chavanni, not both.")
    if outside and (target_kind in ("folio", "separate") or instrument_id is not None):
        raise ValueError(
            "A demat outside Chavanni can only be chosen for the demat link, not a fund folio."
        )
    target = None
    if not outside and holds_in_account_id is not None:
        target = conn.execute(
            "SELECT * FROM accounts WHERE id = ?", (int(holds_in_account_id),)
        ).fetchone()
        if target is None:
            raise ValueError("Demat or fund folio account not found.")
        if target["status"] != "active" or target["superseded_by"] is not None:
            raise ValueError("Only an active demat or fund folio account can be linked.")
        target_role = account_role_of_fields(
            target["kind"], target["institution"], target["external_id"]
        )
        if target_role in ("numbered_folio", "unnumbered_folio"):
            inferred = "folio"
        elif target_role == "demat":
            inferred = "demat"
        else:
            raise ValueError("A broker account can only be linked to a demat or fund folio account.")
        if target_kind is not None and target_kind != inferred:
            raise ValueError("A broker account can only be linked to a demat or fund folio account.")
        kind = inferred
        if target["owner_pan"] != owner:
            raise ValueError("Only accounts of the same holder can be linked.")
    elif outside:
        kind = "demat"
    elif target_kind == "separate":
        kind = "separate"
    elif instrument_id is not None or target_kind == "folio":
        kind = "folio"
    else:
        kind = "demat"
    if kind not in ("demat", "folio", "separate"):
        raise ValueError("Unknown link kind.")
    if kind in ("folio", "separate"):
        if instrument_id is None:
            raise ValueError("Choose the mutual fund for this fund folio link.")
        inst = conn.execute(
            "SELECT * FROM instruments WHERE id = ?", (int(instrument_id),)
        ).fetchone()
        if inst is None:
            raise ValueError("Mutual fund not found.")
        if str(inst["kind"]) != "mutual_fund":
            raise ValueError("A fund folio link is only for a mutual fund.")
        from chavanni.core.ledger.isin_history import link_resolution

        resolution = link_resolution(conn)
        canon_id = resolution.survivor(int(inst["id"]))
        canon_row = conn.execute(
            "SELECT kind FROM instruments WHERE id = ?", (canon_id,)
        ).fetchone()
        if canon_row is None or str(canon_row["kind"]) != "mutual_fund":
            raise ValueError("Mutual fund not found.")
        inst_id: int | None = canon_id
    else:
        inst_id = None
    keep_row = outside or target is not None or kind == "separate"
    if keep_row and kind == "folio" and target is None:
        raise ValueError("Choose a fund folio account to link.")
    if kind == "separate" and target is not None:
        raise ValueError("A separate-units answer does not name a fund folio account.")
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        if kind == "demat":
            conn.execute(
                "DELETE FROM account_links WHERE account_id = ? AND target_kind = 'demat'",
                (int(account_id),),
            )
        else:
            # One choice per canonical fund: remove rows stored under any instrument of the
            # same active ISIN-change chain, never leaving an older row behind.
            from chavanni.core.ledger.isin_history import link_resolution

            resolution = link_resolution(conn)
            stale = [
                int(row["id"])
                for row in conn.execute(
                    "SELECT id, instrument_id FROM account_links "
                    "WHERE account_id = ? AND target_kind IN ('folio', 'separate')",
                    (int(account_id),),
                )
                if row["instrument_id"] is not None
                and resolution.survivor(int(row["instrument_id"])) == inst_id
            ]
            for row_id in stale:
                conn.execute("DELETE FROM account_links WHERE id = ?", (row_id,))
        if keep_row:
            conn.execute(
                "INSERT INTO account_links (account_id, target_kind, instrument_id, holds_in_account_id, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    int(account_id),
                    kind,
                    inst_id,
                    None if outside or target is None else int(target["id"]),
                    now,
                ),
            )
        content: dict[str, object] = {
            "account_id": int(account_id),
            "target_kind": kind,
            "instrument_id": inst_id,
            "holds_in_account_id": None if outside or target is None else int(target["id"]),
        }
        if outside:
            content["outside_demat"] = True
        record_user_action(conn, "link", None, content)
    return {
        "account_id": int(account_id),
        "target_kind": kind,
        "instrument_id": inst_id,
        "holds_in_account_id": None if outside or target is None else int(target["id"]),
        "outside_demat": outside,
    }


@dataclass(frozen=True, slots=True)
class ShareLinkGroup:
    """One person's holding group (a share and shares joined to it) with unknown broker links."""

    owner_pan: str
    instruments: frozenset[int]
    # Unknown brokers of the holder with rows of this share group, in account order.
    brokers: tuple[int, ...]
    # All possible choices for these brokers, demat id or None (outside Chavanni).
    combos: tuple[dict[int, int | None], ...]
    too_many: bool


@dataclass(frozen=True, slots=True)
class LinkReplayPlan:
    """The possible demat choices to replay for unknown broker links, per holding group."""

    groups: tuple[ShareLinkGroup, ...]

    @property
    def needs_plan(self) -> bool:
        return bool(self.groups)


_DISPOSAL_TYPES = frozenset(
    {"SELL", "REDEMPTION", "SWITCH_OUT", "SWITCH_OUT_MERGER", "TRANSFER_OUT"}
)
_ACQUISITION_TYPES = frozenset(
    {
        "OPENING_LOT",
        "BUY",
        "DIVIDEND_REINVEST",
        "SWITCH_IN",
        "SWITCH_IN_MERGER",
        "SEGREGATION",
        "SGB_ISSUE",
        "TRANSFER_IN",
        "RSU_VEST",
    }
)


def _share_groups(ledger: Ledger) -> dict[int, frozenset[int]]:
    """Shares joined by saved mergers, demergers, ISIN changes and ISIN links."""
    joined: dict[int, set[int]] = defaultdict(set)
    for iid, actions in ledger.corporate_actions.items():
        for ca in actions:
            if (
                ca.action_kind in ("MERGER", "DEMERGER", "ISIN_CHANGE")
                and ca.new_instrument_id is not None
                and int(ca.new_instrument_id) in ledger.instruments
            ):
                target = int(ca.new_instrument_id)
                joined[iid].add(target)
                joined[target].add(iid)
    raw_links = ledger.instrument_links or ledger.memo.get("_instrument_links")
    if isinstance(raw_links, (list, tuple)):
        for entry in raw_links:
            if len(entry) < 2:
                continue
            old_id, new_id = int(entry[0]), int(entry[1])
            if old_id in ledger.instruments and new_id in ledger.instruments:
                joined[old_id].add(new_id)
                joined[new_id].add(old_id)
    groups: dict[int, frozenset[int]] = {}
    for iid in ledger.instruments:
        if iid in groups:
            continue
        seen: set[int] = set()
        todo = [iid]
        while todo:
            cur = todo.pop()
            if cur in seen or cur not in ledger.instruments:
                continue
            seen.add(cur)
            todo.extend(joined.get(cur, ()))
        group = frozenset(seen)
        for member in group:
            groups[member] = group
    return groups


def link_replay_plan(ledger: Ledger, cutoff) -> LinkReplayPlan | None:
    """The possible demat choices to replay for unknown broker links, per holding group.

    Only a share (and the shares joined to it) with rows in at least one unlinked broker and
    whose purchases are in more than one demat group can depend on a broker's demat. The
    combinations are counted per holding group, only with the unlinked brokers that have rows
    of that share (or a joined share).
    """
    # Fast path: one demat with one broker is the only "only demat" known link; anything with
    # more than one possible choice for a broker needs the plan.
    demats_by_pan: dict[str, int] = defaultdict(int)
    brokers_by_pan: dict[str, int] = defaultdict(int)
    for acc in ledger.accounts.values():
        if not _live(acc) or not acc.owner_pan:
            continue
        role = account_role(acc)
        if role == "demat":
            demats_by_pan[acc.owner_pan] += 1
        elif role == "broker":
            brokers_by_pan[acc.owner_pan] += 1
    if not any(
        demats_by_pan.get(pan, 0) > 1
        or (demats_by_pan.get(pan, 0) == 1 and brokers_by_pan[pan] >= 2)
        for pan in brokers_by_pan
    ):
        return None
    base = account_links(ledger)
    share_groups = _share_groups(ledger)

    rows: dict[tuple[str, frozenset[int]], set[int]] = defaultdict(set)
    acquisitions: dict[tuple[str, frozenset[int]], set[tuple[str, int]]] = defaultdict(set)
    acquisition_accounts: dict[tuple[str, frozenset[int]], set[int]] = defaultdict(set)
    disposals: set[tuple[str, frozenset[int]]] = set()
    for ev in ledger.events:
        if ev.trade_date > cutoff or ev.event_type == "REVERSAL":
            continue
        acc = ledger.accounts.get(ev.account_id)
        inst = ledger.instruments.get(ev.instrument_id)
        if (
            acc is None
            or inst is None
            or not acc.owner_pan
            or not _live(acc)
            or not is_demat_security(inst)
            or account_role(acc) not in ("demat", "broker")
        ):
            continue
        group = share_groups.get(ev.instrument_id, frozenset({ev.instrument_id}))
        key = (acc.owner_pan, group)
        rows[key].add(acc.id)
        if ev.event_type in _ACQUISITION_TYPES:
            acquisition_accounts[key].add(acc.id)
            role = account_role(acc)
            if role == "demat":
                account_group = ("demat", acc.id)
            else:
                demat = base.info(acc.id).demat_id
                account_group = (
                    ("demat", demat) if demat is not None else ("account", acc.id)
                )
            acquisitions[key].add(account_group)
        if ev.event_type in _DISPOSAL_TYPES:
            disposals.add(key)

    groups: list[ShareLinkGroup] = []
    for key in sorted(rows, key=lambda k: (k[0], sorted(k[1]))):
        pan, share_group = key
        if key not in disposals or (
            len(acquisitions.get(key, ())) <= 1
            and len(acquisition_accounts.get(key, ())) <= 1
        ):
            continue
        brokers = tuple(
            sorted(
                (
                    aid
                    for aid in rows[key]
                    if _live(ledger.accounts.get(aid))
                    and account_role(ledger.accounts[aid]) == "broker"
                    and base.info(aid).unknown
                ),
                key=lambda aid: _account_key(ledger.accounts[aid]),
            )
        )
        if not brokers:
            continue
        choices = [base.possible_choices(broker_id) for broker_id in brokers]
        count = 1
        too_many = False
        for candidates in choices:
            count *= max(1, len(candidates))
            if count > 8:
                too_many = True
                break
        if too_many:
            groups.append(
                ShareLinkGroup(
                    owner_pan=pan,
                    instruments=share_group,
                    brokers=brokers,
                    combos=(),
                    too_many=True,
                )
            )
            continue
        combos: list[dict[int, int | None]] = []
        todo: list[dict[int, int | None]] = [{}]
        for broker_id, cands in zip(brokers, choices, strict=True):
            next_todo: list[dict[int, int | None]] = []
            for combo in todo:
                for demat in cands:
                    next_todo.append({**combo, broker_id: demat})
            todo = next_todo
        combos = todo
        groups.append(
            ShareLinkGroup(
                owner_pan=pan,
                instruments=share_group,
                brokers=brokers,
                combos=tuple(combos),
                too_many=False,
            )
        )
    if not groups:
        return None
    return LinkReplayPlan(groups=tuple(groups))

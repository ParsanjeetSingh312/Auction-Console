"""
room.py
The auction, owned by the server.

Phase 2 put the auction in the browser, which was the right call at the time:
one operator, one screen, and `localStorage` made a refresh survivable. It
stops being the right call the moment a second person joins. Ten franchises
cannot watch one block from ten copies of the state, "franchises may not start
the auction" is unenforceable where the franchise owns the state, and there is
nowhere to put a bid lock when every client holds its own ledger.

So this module owns it. There is exactly one `AuctionRoom` per process, it is
the only thing that may change the auction, and every client is a subscriber.
The browser engine survives untouched for `/console`, which is now explicitly
the *offline* path.

Three properties are load-bearing and worth stating plainly.

**Serialisation.** Every mutating method runs under one `asyncio.Lock`. Two
franchises pressing bid in the same tick do not interleave; one wins, the other
sees the raised price and is told it was outbid. The lock is coarse on purpose
-- an auction is a sequence of single decisions, and making it concurrent would
buy throughput nobody needs at the cost of exactly the bug that matters.

**Staleness.** A lock alone is not enough. Both bidders can still be *serialised*
into applying a bid to a lot that has moved, which is how you get two teams
paying the same price for one player. So a bid may carry the `lot_version` it
was made against, and one made against a superseded lot is refused rather than
applied. The lock decides who goes first; the version decides whether going
first was still meaningful.

**Authority over identity.** No client message says who sent it. The seat is
assigned when a connection joins and held here, keyed by connection. A message
is attributed by the socket it arrived on, so a franchise cannot bid as another
franchise or call itself the auctioneer -- there is no field in which to lie.

Money is ₹ lakh throughout, matching the frontend exactly. The increment ladder
and the legality rules below are deliberate transcriptions of `format.ts` and
`useAuctionEngine.ts`; if either side changes, both must.
"""
from __future__ import annotations

import asyncio
import copy
import re
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from config.settings import get_settings

from auction import rules as rulebook
from auction.rules import (
    MARQUEE_PLAYERS,
    MARQUEE_REVEAL_SECONDS,
    MAX_TEAMS,
    MINI_TEAMS,
    RuleViolation,
    SquadPosition,
    check_bid_amount,
    jump_options,
    rules_list,
    slot_plan,
    validate_setup,
)
from auction.schemas import supported_message_types
from auction import flow as flowbook
from auction import leaderboard
from auction import setup_options

logger = logging.getLogger("auction.room")


#: Called as hook(room, kind, data) on every room event: "lot_open", "sold",
#: "unsold", "finished". Synchronous and lock-held, so a hook only schedules
#: work (auction/ai_auctioneer.py registers one). A failing hook is logged and
#: never stops the room.
EVENT_HOOKS: list[Callable[["AuctionRoom", str, dict[str, Any]], None]] = []

#: How many auctioneer calls the room keeps for late joiners.
FEED_LIMIT = 40


def _current_task() -> "asyncio.Task[Any] | None":
    """`asyncio.current_task()` outside a running loop, without the exception."""
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None

# --------------------------------------------------------------------- #
# Rules, transcribed from the client
# --------------------------------------------------------------------- #

BASE_PRICE_FLOOR = 30  # format.ts BASE_PRICE_FLOOR
MAX_LOG = 400
MAX_UNDO = 60

# --------------------------------------------------------------------- #
# The clock
#
# Four numbers, and between them they are the whole of the bidding lifecycle.
#
#   OPEN_SECONDS      a lot with no bid on it. Lapses into UNSOLD.
#   CLOSE_SECONDS     a lot with a bid standing. Lapses into SOLD.
#   TIMEOUT_SECONDS   a franchise has spent a lifeline. The thirty seconds are
#                     the thinking window, so lapsing also means SOLD -- a
#                     strategy timer nobody answered is still nobody answering.
#   TIMEOUTS_PER_TEAM how many of those a franchise gets for the whole auction.
#
# They are carried in `rules` and broadcast, not compiled into the client,
# because the dial, the lifeline counter and the room must not be able to
# disagree about how long ten seconds is.
# --------------------------------------------------------------------- #

# Sourced from the rulebook (auction/rules.py), which holds every
# non-negotiable number in one place. Re-exported here because older callers
# and tests read them off this module.
OPEN_SECONDS = rulebook.ACTION_SECONDS
CLOSE_SECONDS = rulebook.ACTION_SECONDS
TIMEOUT_SECONDS = rulebook.BUFFER_SECONDS
TIMEOUTS_PER_TEAM = rulebook.BUFFERS_PER_TEAM

DEFAULT_TEAMS: list[dict[str, Any]] = [
    {"id": 1, "name": "Mumbai", "code": "MUM", "color": "#123E8C"},
    {"id": 2, "name": "Chennai", "code": "CHE", "color": "#B58200"},
    {"id": 3, "name": "Bengaluru", "code": "BLR", "color": "#A62B22"},
    {"id": 4, "name": "Kolkata", "code": "KOL", "color": "#5C3B8F"},
    {"id": 5, "name": "Delhi", "code": "DEL", "color": "#1E86A8"},
    {"id": 6, "name": "Punjab", "code": "PBK", "color": "#B2354F"},
    {"id": 7, "name": "Rajasthan", "code": "RAJ", "color": "#C4557E"},
    {"id": 8, "name": "Hyderabad", "code": "HYD", "color": "#C2622A"},
    {"id": 9, "name": "Lucknow", "code": "LKO", "color": "#1E7A5E"},
    {"id": 10, "name": "Ahmedabad", "code": "AHM", "color": "#2B4F6E"},
]

# Rule 1: the room never seats more franchises than the rulebook allows.
assert len(DEFAULT_TEAMS) <= MAX_TEAMS

# Every room opens with the ten IPL sides. A host who wants more seats adds
# fictional franchises of their own (`add_franchise`), as many as they like --
# which replaced the two retired IPL names, Kochi and Pune, that a mini room
# used to hard-code as its eleventh and twelfth seats.
ALL_TEAMS: list[dict[str, Any]] = DEFAULT_TEAMS

#: Colours handed to fictional franchises added without one, in order. Chosen
#: to sit apart from the ten IPL kits above so a new side never reads as one.
FICTIONAL_COLORS = [
    "#E07A1F", "#3B4BA0", "#0F9D8A", "#B03A9C", "#7A8B1F", "#C2185B",
    "#00838F", "#8D5524", "#5E35B1", "#2E7D32", "#D84315", "#455A64",
]

_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")
_CODE = re.compile(r"^[A-Z]{2,4}$")

DEFAULT_RULES = rulebook.DEFAULT_RULES

# Playing XI shape. Not a hard constraint of the auction -- it is how the
# post-auction report picks a side, and a side with no keeper is not a side.
XI_SIZE = 11
XI_MAX_OVERSEAS = 4


def increment_for(bid: int) -> int:
    """
    The standard step: a flat 0.25 Cr at every price (rule 4).

    Takes the bid for the signature the ladder used to have, so callers did not
    need to change when it stopped depending on the price.
    """
    return rulebook.BID_INCREMENT


def role_short(role: str) -> str:
    """Four-way short code, matching the client's `roleShort`."""
    text = (role or "").strip().lower()
    if "keeper" in text or text == "wk":
        return "WK"
    if "all" in text:
        return "AR"
    if "bowl" in text:
        return "BOWL"
    return "BAT"


money = rulebook.money


# --------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------- #


@dataclass
class Player:
    id: int
    name: str
    role: str
    role_short: str
    country: str | None
    overseas: bool
    base: int
    rating: float | None
    uncapped: bool = False
    # Marquee, prime or emerging: AUCTEAM's tier for this player, worked out
    # once at load (`AuctionRoom.load_players`). What the auction flow reads.
    tier: str = "prime"


@dataclass
class Record:
    status: Literal["available", "sold", "unsold"] = "available"
    team_id: int | None = None
    price: int | None = None
    # The log sequence of the sale, so standings can replay the order of
    # buys (auction/leaderboard.py). Restored by undo with the record.
    seq: int | None = None
    # When the lot was settled (epoch seconds) and how many times this player
    # had already gone unsold before it. The ledger is capped at MAX_LOG lines,
    # so the per-franchise report reads its timeline -- auction length, the
    # moments, comebacks from the unsold pile -- from here instead. Restored by
    # undo with the record.
    ts: float | None = None
    unsold_count: int = 0


# What a running countdown means, and the switch `_fire` turns on.
#
#   opening   nobody has bid yet. Lapses into UNSOLD.
#   closing   a bid stands. Lapses into SOLD, to the highest bidder, however
#             many franchises are still in the contest.
#   timeout   a lifeline is burning. Settles exactly as `closing` does.
#
# There is deliberately no state in which a lot stops having a deadline. An
# earlier draft held a contested lot open until every rival withdrew, which
# read well and worked badly: five franchises bidding on one player produced a
# lot that no amount of waiting would settle, and the auctioneer had to close
# every contested lot by hand. The buffer settles the lot; withdrawing only
# gets there sooner.
#: "presenting" runs before "opening" for a marquee player: every client is
#: playing the reveal, so the lot is held and nobody may bid, fold or call a
#: buffer until it ends. When it lapses the ordinary opening window starts.
Clock = Literal["presenting", "opening", "closing", "timeout"]

#: Refused while a marquee reveal is playing.
_PRESENTING = "The player is being presented — bidding opens when the reveal ends."


@dataclass
class Lot:
    player_id: int
    bid: int
    bidder_id: int | None = None
    # Bumped on every change to this lot. A bid quoting an older value is
    # answering a question the room has already moved past.
    version: int = 0
    # The countdown. None only while the auctioneer holds the lot manually --
    # which cannot currently happen, but a lot without a clock has to be a
    # representable state or every read of `deadline` needs a special case.
    clock: Clock | None = None
    # Unix time the countdown fires.
    deadline: float | None = None
    # The franchise whose lifeline is burning, while `clock` is "timeout".
    timeout_by: int | None = None
    # Franchises that have bid on this lot and not withdrawn. One is an
    # uncontested lot the clock may settle; two or more is a live contest.
    contenders: list[int] = field(default_factory=list)
    # Franchises that folded on this lot (rule 6). Barred from bidding on it.
    folded: list[int] = field(default_factory=list)


@dataclass
class Seat:
    client_id: str
    role: Literal["auctioneer", "franchise", "spectator"]
    team_id: int | None = None
    display_name: str | None = None
    # The rules_version this seat acknowledged in the briefing (rule 7).
    acked_version: int | None = None
    # The account holding the seat, in a room that requires accounts.
    account_id: int | None = None


@dataclass
class Snapshot:
    """Everything `undo` has to put back."""

    records: dict[int, Record]
    lot: Lot | None
    log: list[dict[str, Any]]
    seq: int
    phase: str
    # Lifelines are part of what undo has to put back: reversing the sale that
    # a timeout was spent defending, and not returning the timeout, would quietly
    # charge a franchise for an action the room has just agreed did not happen.
    timeouts: dict[int, int] = field(default_factory=dict)


@dataclass
class RoomError(Exception):
    """A refusal the client should see. Never a stack trace."""

    message: str
    about: str | None = None

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


#: How long a running auction may be without its auctioneer before it no longer
#: holds its bidders. Long enough for a dropped laptop to come back; short
#: enough that a room its auctioneer walked out of traps nobody.
ABANDONED_AFTER_SECONDS = 15 * 60


@dataclass
class AuctionRoom:
    # Which auction this is, when the server is running more than one
    # (auction/rooms.py). The default room is MAIN, a mega auction.
    code: str = "MAIN"
    kind: Literal["mega", "mini"] = "mega"
    # The auctioneer account that created this room, when an account did
    # (accounts/). Such a room seats by account, not by password: its chair is
    # this account's alone, and its franchise seats are for delegate accounts.
    # None for MAIN, which keeps the password-gated chair.
    owner_account_id: int | None = None
    # Which kind of account created and runs it: an auctioneer room (an
    # Auctioneer account's) or a delegate room (a Delegate account running an
    # auction of its own). The chair goes to an account of that kind -- the
    # creating one -- and the franchise seats to Delegate accounts either way.
    room_type: Literal["auctioneer", "delegate"] = "auctioneer"
    # This opening of the room. A code can be opened again once a room closes;
    # passes are paid per opening (accounts/passes.py), so they key on this.
    instance: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    # The pass paid to create this room, refunded if no auctioneer ever sits
    # in it (auction/ws.py). None when it was free (MAIN, an admin's room).
    create_ref: str | None = None
    rules: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULT_RULES))
    # Bumped on every setup change; acknowledgements quote it (rule 7).
    rules_version: int = 1
    teams: list[dict[str, Any]] = field(default_factory=lambda: copy.deepcopy(DEFAULT_TEAMS))

    players: dict[int, Player] = field(default_factory=dict)
    records: dict[int, Record] = field(default_factory=dict)

    phase: Literal["lobby", "waiting", "live", "finished"] = "lobby"
    lot: Lot | None = None
    log: list[dict[str, Any]] = field(default_factory=list)
    seq: int = 0
    version: int = 0
    countdown_ends_at: float | None = None
    # When bidding opened and when the auction was closed, for the report's
    # "auction length". Cleared by reset.
    started_at: float | None = None
    finished_at: float | None = None
    # The most recent sale, for the "SOLD TO" banner every screen shows. Set by
    # the hammer, cleared by undo so a reversed sale is never announced again.
    last_sale: dict[str, Any] | None = None
    # Online: when the next random draw happens (Unix time), between lots.
    next_draw_at: float | None = None
    # What the auctioneer has said: the AI auctioneer's calls, newest last.
    auctioneer_feed: list[dict[str, Any]] = field(default_factory=list)
    _feed_seq: int = 0
    # The AI auctioneer: "presiding", "thinking" over a call, or "idle"; and
    # whether the human in the chair has paused it.
    ai_status: str = "idle"
    ai_paused: bool = False

    # Whether the auctioneer has saved Auction Setup for this room. Until they
    # have, their screen opens the setup form by itself.
    setup_saved: bool = False
    # The (tier, role) of recent lots, oldest first: what the flow reads to
    # keep one tier or one role from running on (auction/flow.py).
    draw_history: list[tuple[str, str]] = field(default_factory=list)
    # A generated lot: player ids still to come up, in order, ahead of the
    # ordinary flow; and what it is a lot of. Empty when none is running.
    lot_queue: list[int] = field(default_factory=list)
    lot_plan: dict[str, Any] | None = None
    # A break called by the auctioneer: when it began, an optional note, and
    # the clock it stopped so resuming can put it back. None while running.
    on_break: dict[str, Any] | None = None

    seats: dict[str, Seat] = field(default_factory=dict)
    # team_id -> the account bidding for it. Unlike a seat it outlives the
    # connection while the auction runs: closing the tab is not a way out of
    # the room, nor a way to SCOUT (see `team_held_by`).
    bidders: dict[int, int] = field(default_factory=dict)
    # Whose account each connection is, for `bidders`. Kept for every room;
    # Seat.account_id is set only where seats are given out by account.
    _accounts: dict[str, int] = field(default_factory=dict, repr=False)
    # account -> the rules_version it last acknowledged, so a bidder brought
    # back to a running auction is not made to read the rules again mid-lot.
    _acked: dict[int, int] = field(default_factory=dict, repr=False)
    # When the auctioneer's chair last emptied (Unix time). None while taken.
    chair_empty_since: float | None = None
    undo_stack: list[Snapshot] = field(default_factory=list)

    # team_id -> strategic buffers not yet spent, for this auction.
    timeouts: dict[int, int] = field(default_factory=dict)

    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _loaded: bool = False

    # The clock. One task, one token, one way to speak -- see "The clock" below.
    _clock_task: asyncio.Task[None] | None = field(default=None, repr=False)
    _clock_token: int = field(default=0, repr=False)
    _broadcast: Callable[[], Awaitable[None]] | None = field(default=None, repr=False)

    # The random draw: one pending task at a time, superseded by token.
    _draw_task: asyncio.Task[None] | None = field(default=None, repr=False)
    _draw_token: int = field(default=0, repr=False)

    def __post_init__(self) -> None:
        self._refill_timeouts()

    # ---------------------------------------------------------------- #
    # Roster
    # ---------------------------------------------------------------- #

    def load_players(self, rows: list[dict[str, Any]]) -> int:
        """
        Take the player pool from SQLite.

        Called once at startup. The same substitution the client makes is made
        here: two thirds of the dataset has no `base_price`, and bidding needs
        a number, so the floor stands in. Both sides must agree on that or the
        opening bid would differ between the room and the console.
        """
        self.players.clear()
        self.records.clear()

        # The tiers are AUCTEAM's (aucteam/tiers.py), curated names included,
        # so the flow's Marquee is the Marquee on an AUCTEAM card. A store that
        # cannot be read costs the curated list, not the pool: every player
        # still gets a derived tier.
        from aucteam import tiers as aucteam_tiers

        try:
            from aucteam import store as aucteam_store

            overrides = aucteam_store.load_overrides()
        except Exception:  # noqa: BLE001 - derive every tier instead
            overrides = {}

        for index, row in enumerate(rows, start=1):
            pid = row.get("id") or index
            role = str(row.get("role") or "Batter")
            self.players[pid] = Player(
                id=pid,
                name=str(row.get("player_name") or "Unknown"),
                role=role,
                role_short=role_short(role),
                country=row.get("country"),
                overseas=bool(row.get("overseas")),
                base=int(row.get("base_price") or BASE_PRICE_FLOOR),
                rating=row.get("rating"),
                uncapped=str(row.get("cap_status") or "").upper() == "UNCAPPED",
                tier=setup_options.TIER_BY_CODE.get(
                    aucteam_tiers.resolve_tier(row, overrides)[0], "prime"
                ),
            )
            self.records[pid] = Record()

        # Maximum Players 0 means "the whole pool": pin it to the pool's size so
        # the lot limit always has a real number behind it.
        if not self.rules.get("max_players"):
            self.rules["max_players"] = len(self.players)
        self._loaded = True
        logger.info("Auction room loaded %d players", len(self.players))
        return len(self.players)

    # ---------------------------------------------------------------- #
    # Derived readings
    # ---------------------------------------------------------------- #

    def squad_of(self, team_id: int) -> list[Player]:
        return [
            self.players[pid]
            for pid, rec in self.records.items()
            if rec.status == "sold" and rec.team_id == team_id and pid in self.players
        ]

    def summary_for(self, team_id: int) -> dict[str, Any]:
        """
        A franchise's position.

        The purse is the budget: `max_bid` is simply what is left of it, with
        nothing held back for the rest of the squad. The field is kept (the
        clients and SCOUT read it as "the most this team may bid") but it now
        always equals `left`. Same arithmetic as the client's `summaries`.
        """
        squad = self.squad_of(team_id)
        spent = sum(
            rec.price or 0
            for rec in self.records.values()
            if rec.status == "sold" and rec.team_id == team_id
        )
        left = self.rules["purse"] - spent
        overseas = sum(1 for p in squad if p.overseas)
        uncapped = sum(1 for p in squad if p.uncapped)
        return {
            "spent": spent,
            "left": left,
            "size": len(squad),
            "overseas": overseas,
            "uncapped": uncapped,
            "overseas_needed": max(0, self.rules["min_overseas"] - overseas),
            "uncapped_needed": max(0, self.rules["min_uncapped"] - uncapped),
            "max_bid": max(0, left),
        }

    def blocked_reason(self, team_id: int, player: Player, amount: int) -> str | None:
        """Why this team may not go to `amount` on this player. None if they may."""
        summary = self.summary_for(team_id)
        if summary["size"] >= self.rules["max_squad"]:
            return f"squad full ({self.rules['max_squad']})"
        if player.overseas and summary["overseas"] >= self.rules["max_overseas"]:
            return f"overseas full ({self.rules['max_overseas']})"

        # This signing, with its real flags. An overseas or uncapped player
        # pays down an obligation; anyone else uses up a place it may need.
        plan = slot_plan(
            self.rules,
            size=summary["size"],
            overseas=summary["overseas"],
            uncapped=summary["uncapped"],
            signing_overseas=player.overseas,
            signing_uncapped=player.uncapped,
        )
        owed = plan.overseas_needed + plan.uncapped_needed
        if owed > plan.slots_free:
            need = []
            if plan.overseas_needed:
                need.append(f"{plan.overseas_needed} overseas")
            if plan.uncapped_needed:
                need.append(f"{plan.uncapped_needed} uncapped")
            return f"keep squad places for {' and '.join(need)}"
        # The whole purse may be bid; nothing is held back for later places.
        if amount > summary["left"]:
            return f"over budget — {money(max(0, summary['left']))} purse left"
        return None

    @property
    def next_ask(self) -> int:
        """What the next bid costs. The opening ask is the base itself."""
        if not self.lot:
            return 0
        return rulebook.next_ask(
            self.players[self.lot.player_id].base,
            self.lot.bid,
            self.lot.bidder_id is not None,
            self.rules["increment"],
        )

    def counts(self) -> dict[str, int]:
        sold = sum(1 for r in self.records.values() if r.status == "sold")
        unsold = sum(1 for r in self.records.values() if r.status == "unsold")
        return {
            "available": len(self.records) - sold - unsold,
            "sold": sold,
            "unsold": unsold,
            "spent": sum(r.price or 0 for r in self.records.values() if r.status == "sold"),
        }

    def team_by_id(self, team_id: int | None) -> dict[str, Any] | None:
        if team_id is None:
            return None
        return next((t for t in self.teams if t["id"] == team_id), None)

    # ---------------------------------------------------------------- #
    # Seats and access control
    # ---------------------------------------------------------------- #

    def seat_of(self, client_id: str) -> Seat:
        seat = self.seats.get(client_id)
        if seat is None:
            raise RoomError("Join the room before sending anything else.", about="seat")
        return seat

    def _require_auctioneer(self, client_id: str, action: str) -> Seat:
        """
        The RBAC gate.

        Every privileged action passes through here, so there is one place that
        decides what "auctioneer" means rather than a check copied into eight
        handlers, one of which will eventually be wrong.
        """
        seat = self.seat_of(client_id)
        if seat.role != "auctioneer":
            raise RoomError(
                f"Only the auctioneer can {action}.",
                about=action,
            )
        return seat

    def _require_franchise(self, client_id: str, action: str) -> Seat:
        seat = self.seat_of(client_id)
        if seat.role != "franchise" or seat.team_id is None:
            raise RoomError(f"Only a franchise can {action}.", about=action)
        return seat

    def _require_briefed(self, seat: Seat, action: str) -> None:
        """
        Rule 7. A franchise acts only under rules it has read.

        Compared against the *current* version, so a host change between the
        acknowledgement and this action sends the franchise back to the
        briefing instead of letting it bid under numbers it never saw.
        """
        if seat.acked_version != self.rules_version:
            changed = seat.acked_version is not None
            raise RoomError(
                f"Read and acknowledge the auction briefing before you {action} — "
                + ("the rules have changed since you last read them." if changed else "it is waiting for you."),
                about="briefing",
            )

    def is_briefed(self, team_id: int) -> bool:
        return any(
            s.role == "franchise" and s.team_id == team_id and s.acked_version == self.rules_version
            for s in self.seats.values()
        )

    async def acknowledge_rules(self, client_id: str, rules_version: int) -> None:
        """Record that this franchise has read the briefing for these rules."""
        seat = self._require_franchise(client_id, "acknowledge the briefing")
        async with self._lock:
            if rules_version != self.rules_version:
                raise RoomError(
                    "The rules changed while you were reading — review the "
                    "updated briefing and acknowledge again.",
                    about="briefing",
                )
            if seat.acked_version == self.rules_version:
                return
            seat.acked_version = self.rules_version
            if client_id in self._accounts:
                self._acked[self._accounts[client_id]] = self.rules_version
            team = self.team_by_id(seat.team_id)
            self._note(f"{team['code']} acknowledged the briefing")
            self.version += 1

    def _check_auctioneer_password(self, password: str | None) -> None:
        """
        The one seat that must be earned, not merely claimed.

        Every other seat is first-come, which is right for a franchise and wrong
        for the person who can start the auction, put players up and bring the
        hammer down. Because identity here is just the socket you hold, without
        this gate anyone who can reach the room could take control of it -- the
        access-control finding this password answers.

        The secret lives in `settings.AUCTIONEER_PASSWORD`, read from the
        server's environment. It is never sent to a client and never logged. An
        unset password LOCKS the chair rather than opening it: refusing every
        login until one is configured is the safe direction, and the message says
        what to do about it. The comparison is constant-time so a wrong guess
        leaks nothing through how long the rejection took.
        """
        import secrets

        required = get_settings().AUCTIONEER_PASSWORD
        if not required:
            raise RoomError(
                "Auctioneer login is not configured. Set AUCTIONEER_PASSWORD in "
                "the backend .env and restart the server.",
                about="auth",
            )
        if not secrets.compare_digest(password or "", required):
            raise RoomError("Incorrect auctioneer password.", about="auth")

    async def join(
        self,
        client_id: str,
        role: str,
        team_id: int | None,
        display_name: str | None,
        password: str | None = None,
        account_id: int | None = None,
        account_role: str | None = None,
        account_admin: bool = False,
    ) -> Seat:
        """
        Claim a seat, if it is free.

        The chair is single-occupancy and so is each franchise, because two
        people bidding as Mumbai is indistinguishable from one person bidding
        twice. A refused claim is an error, not a silent downgrade to
        spectator: someone who asked to be Mumbai should be told Mumbai is
        taken rather than left wondering why their buttons do nothing.
        """
        async with self._lock:
            # A room an account created seats by account. What a connection may
            # claim is what its account allows -- an auctioneer account the
            # chair of the room it created, a delegate account a franchise
            # seat -- so a code or a password in the wrong hands opens nothing.
            # The account comes from the session the socket was opened with
            # (auction/ws.py), never from the message.
            # An administrator account may take any seat it asks for -- still
            # one connection per chair and one seat per account.
            by_account = self.owner_account_id is not None
            if by_account and role == "auctioneer" and not account_admin:
                if account_role != self.room_type:
                    raise RoomError(
                        "Only an Auctioneer account can run an auctioneer room. Log in with one."
                        if self.room_type == "auctioneer"
                        else "Only the Delegate account that created this room can run it.",
                        about="join",
                    )
                if account_id != self.owner_account_id:
                    raise RoomError(
                        "Only the account that created this room can take its chair.",
                        about="join",
                    )
            # The account running a room does not also bid in it, and an
            # account bidding in a room does not also run it.
            if by_account and account_id is not None:
                other_role = "franchise" if role == "auctioneer" else "auctioneer"
                if any(
                    s.account_id == account_id and s.client_id != client_id and s.role == other_role
                    for s in self.seats.values()
                ):
                    raise RoomError(
                        "Your account is running this room, so it cannot also take a franchise seat."
                        if role == "franchise"
                        else "Your account holds a franchise seat in this room, so it cannot also run it.",
                        about="join",
                    )
            if by_account and role == "franchise":
                # Delegate and Free accounts bid, each paying a Delegate pass
                # for the seat (auction/ws.py); Auctioneer accounts run rooms.
                if account_role not in ("delegate", "member") and not account_admin:
                    raise RoomError(
                        "Auctioneer accounts run rooms rather than bid. Join with a Delegate or Free account.",
                        about="join",
                    )
                held = next(
                    (s for s in self.seats.values()
                     if s.account_id == account_id and s.client_id != client_id and s.role == "franchise"),
                    None,
                )
                if held is not None:
                    team = self.team_by_id(held.team_id) or {}
                    raise RoomError(
                        f"Your account already holds {team.get('name', 'a franchise')} in this room.",
                        about="join",
                    )

            if role == "auctioneer":
                # Earn the chair before anything else about the claim is
                # considered. A wrong or missing password is refused here, before
                # occupancy is even checked. A room seated by account has
                # already checked the account above instead.
                if not by_account and not account_admin:
                    self._check_auctioneer_password(password)
                taken = any(
                    s.role == "auctioneer" and s.client_id != client_id
                    for s in self.seats.values()
                )
                if taken:
                    raise RoomError("The auctioneer's chair is already taken.", about="join")
                seat = Seat(
                    client_id=client_id,
                    role="auctioneer",
                    display_name=display_name,
                    account_id=account_id if by_account else None,
                )

            else:
                if team_id is None or self.team_by_id(team_id) is None:
                    raise RoomError("Pick a franchise that exists.", about="join")
                # Rule 1. The team list is capped too, but seats are what
                # actually compete, so the limit is checked where they are made.
                franchises = sum(
                    1 for s in self.seats.values()
                    if s.role == "franchise" and s.client_id != client_id
                )
                if franchises >= self.rules["max_teams"]:
                    raise RoomError(
                        f"The room is full — at most {self.rules['max_teams']} franchises.",
                        about="join",
                    )
                taken = any(
                    s.role == "franchise" and s.team_id == team_id and s.client_id != client_id
                    for s in self.seats.values()
                )
                if taken:
                    team = self.team_by_id(team_id)
                    raise RoomError(
                        f"{team['name']} is already being played.", about="join"
                    )
                # Re-joining keeps the acknowledgement already given for these
                # rules, so a dropped connection does not force a re-read.
                previous = self.seats.get(client_id)
                seat = Seat(
                    client_id=client_id,
                    role="franchise",
                    team_id=team_id,
                    display_name=display_name,
                    acked_version=previous.acked_version if previous else self._acked.get(account_id),
                    account_id=account_id if by_account else None,
                )

            self.seats[client_id] = seat
            if account_id is not None:
                self._accounts[client_id] = account_id
            self.bidders = {
                team: holder for team, holder in self.bidders.items()
                if team != seat.team_id and holder != account_id
            }
            if seat.role == "auctioneer":
                self.chair_empty_since = None
            elif account_id is not None and seat.team_id is not None:
                self.bidders[seat.team_id] = account_id
            label = (
                "the auctioneer"
                if seat.role == "auctioneer"
                else self.team_by_id(seat.team_id)["name"]
            )
            self._note(f"{label} joined the room")
            self.version += 1
            return seat

    async def leave(self, client_id: str) -> None:
        async with self._lock:
            seat = self.seats.pop(client_id, None)
            self._accounts.pop(client_id, None)
            if seat is None:
                return
            if seat.role == "auctioneer":
                self.chair_empty_since = time.time()
            elif self.phase != "live":
                self.bidders.pop(seat.team_id, None)
            label = (
                "the auctioneer"
                if seat.role == "auctioneer"
                else (self.team_by_id(seat.team_id) or {}).get("name", "a franchise")
            )
            self._note(f"{label} left the room")
            self.version += 1

    def _seat_bidders(self) -> None:
        """Only those seated now are bidding: an auction starting, or starting over."""
        self.bidders = {
            seat.team_id: self._accounts[client_id]
            for client_id, seat in self.seats.items()
            if seat.role == "franchise" and seat.team_id is not None and client_id in self._accounts
        }

    def team_held_by(self, account_id: int) -> int | None:
        """
        The franchise this account is bidding for in a running auction, or None.

        Such an account stays in the room until the auction ends, connected or
        not. An auction whose auctioneer has been gone for
        ABANDONED_AFTER_SECONDS holds nobody.
        """
        if self.phase != "live":
            return None
        gone = self.chair_empty_since
        if gone is not None and time.time() - gone > ABANDONED_AFTER_SECONDS:
            return None
        return next((team for team, holder in self.bidders.items() if holder == account_id), None)

    def connected_team_ids(self) -> set[int]:
        return {s.team_id for s in self.seats.values() if s.team_id is not None}

    # ---------------------------------------------------------------- #
    # Ledger
    # ---------------------------------------------------------------- #

    def _append(self, kind: str, what: str, amount: int | None = None) -> None:
        self.seq += 1
        self.log.insert(
            0,
            {"seq": self.seq, "kind": kind, "what": what, "amount": amount, "ts": time.time()},
        )
        del self.log[MAX_LOG:]

    def _note(self, what: str) -> None:
        self._append("note", what)

    def _checkpoint(self) -> None:
        """Snapshot before a mutation, so undo has somewhere to go back to."""
        self.undo_stack.append(
            Snapshot(
                records=copy.deepcopy(self.records),
                lot=copy.deepcopy(self.lot),
                log=list(self.log),
                seq=self.seq,
                phase=self.phase,
                timeouts=dict(self.timeouts),
            )
        )
        del self.undo_stack[:-MAX_UNDO]

    # ---------------------------------------------------------------- #
    # The clock
    #
    # A lot is never just a price any more; it is a price with a deadline. One
    # `asyncio.Task` holds that deadline and `_arm` is the only thing that
    # starts one, so "what is the room waiting for?" has a single answer
    # instead of four.
    #
    # It is one deadline with a label rather than three timers on purpose.
    # Three timers is three cancellation paths and three chances to leave one
    # running behind a lot that has already sold. `lot.clock` says what the
    # countdown *means* and `_fire` is a switch on it and nothing else.
    #
    # **The staleness guard.** `_clock_token` is bumped by every arm and every
    # disarm. A task quotes the token it was spawned with, and is checked
    # against the room's *after* taking the lock -- so a bid that landed in the
    # microseconds between the sleep expiring and the lock being granted voids
    # the settlement rather than racing it. Cancellation alone cannot do this:
    # a task already past its sleep and queued on the lock is not cancellable,
    # and would otherwise wake and sell a lot somebody had just bid on. Same
    # argument as `lot.version` for bids -- the lock decides who goes first,
    # the token decides whether going first still meant anything.
    # ---------------------------------------------------------------- #

    def set_broadcaster(self, broadcast: Callable[[], Awaitable[None]]) -> None:
        """
        Install the function the clock speaks through.

        Every other change in this module is made and returned, and `ws.py`
        decides who is told. A settlement the *clock* made has no request to
        answer, so it needs its own way out. One callable, installed once, is
        the smallest hole to cut for that; leaving it None keeps every rule
        here testable without a socket.
        """
        self._broadcast = broadcast

    def configure_seats(self, count: int) -> None:
        """
        Size the room: the first `count` franchises, and the seat limit with
        them. Called once, when a room is opened and before anyone sits.
        """
        if not 1 <= count <= len(ALL_TEAMS):
            raise ValueError(f"A room opens with 1 to {len(ALL_TEAMS)} franchises, not {count}.")
        self.teams = copy.deepcopy(ALL_TEAMS[:count])
        self.rules["max_teams"] = count
        self._refill_timeouts()

    async def add_franchise(
        self, client_id: str, name: str, code: str, color: str | None = None
    ) -> dict[str, Any]:
        """
        Seat a fictional franchise of the host's invention. No upper limit.

        Only before bidding starts: a franchise that arrives mid-auction would
        find the pool half sold and every rival's purse already committed. The
        name and code must be unique in the room -- the code is how the ledger
        and the report find a team's lines (`report_card._team_ledger`), so it
        is letters only, two to four of them.
        """
        self._require_auctioneer(client_id, "add a franchise")
        name = " ".join((name or "").split())
        code = (code or "").strip().upper()
        async with self._lock:
            if self.phase not in ("lobby", "waiting"):
                raise RoomError("Franchises can only be added before the auction starts.", about="franchise")
            if not 2 <= len(name) <= 28:
                raise RoomError("A franchise name is 2 to 28 characters.", about="franchise")
            if not _CODE.match(code):
                raise RoomError("A franchise code is 2 to 4 letters, like GOA or BLZ.", about="franchise")
            if any(t["name"].casefold() == name.casefold() for t in self.teams):
                raise RoomError(f"There is already a franchise called {name}.", about="franchise")
            if any(t["code"] == code for t in self.teams):
                raise RoomError(f"The code {code} is already taken.", about="franchise")
            fictional = sum(1 for t in self.teams if t.get("fictional"))
            if not (color and _HEX.match(color)):
                color = FICTIONAL_COLORS[fictional % len(FICTIONAL_COLORS)]

            team = {
                "id": max((t["id"] for t in self.teams), default=0) + 1,
                "name": name,
                "code": code,
                "color": color,
                "fictional": True,
            }
            self.teams.append(team)
            self.rules["max_teams"] = len(self.teams)
            self.timeouts[team["id"]] = self.rules["timeouts_per_team"]
            self._note(f"{name} ({code}) joins the auction as a new franchise")
            self.version += 1
            return dict(team)

    async def remove_franchise(self, client_id: str, team_id: int) -> None:
        """Take a fictional franchise out again, before the auction starts."""
        self._require_auctioneer(client_id, "remove a franchise")
        async with self._lock:
            if self.phase not in ("lobby", "waiting"):
                raise RoomError("Franchises can only be removed before the auction starts.", about="franchise")
            team = self.team_by_id(team_id)
            if team is None:
                raise RoomError("No such franchise.", about="franchise")
            if not team.get("fictional"):
                raise RoomError("The ten IPL franchises stay; only added franchises can be removed.", about="franchise")
            if any(s.role == "franchise" and s.team_id == team_id for s in self.seats.values()):
                raise RoomError(f"{team['name']} is being played; it can be removed once its seat is empty.", about="franchise")
            self.teams = [t for t in self.teams if t["id"] != team_id]
            self.rules["max_teams"] = len(self.teams)
            self.timeouts.pop(team_id, None)
            self._note(f"{team['name']} ({team['code']}) removed from the auction")
            self.version += 1

    def _refill_timeouts(self) -> None:
        """Every franchise back to a full set of lifelines."""
        self.timeouts = {t["id"]: self.rules["timeouts_per_team"] for t in self.teams}

    def timeouts_left(self, team_id: int) -> int:
        return self.timeouts.get(team_id, self.rules["timeouts_per_team"])

    def _arm(self, clock: Clock, seconds: float) -> None:
        """Start the countdown, replacing whatever was running. Lock held."""
        if self.lot is None:
            return
        self._clock_token += 1
        self.lot.clock = clock
        self.lot.deadline = time.time() + seconds
        # A normal window means no buffer is running, so nobody is holding the
        # room. Cleared here, in the one place every clock starts, so a bid or
        # fold that ends a buffer can never leave the old attribution behind.
        if clock != "timeout":
            self.lot.timeout_by = None
        self._spawn(self._clock_token, seconds)

    def _disarm(self) -> None:
        """Stop the countdown. Lock held. Safe when nothing is armed."""
        self._clock_token += 1
        task, self._clock_task = self._clock_task, None
        # Never cancel the task we are running inside: `_fire` reaches here
        # through `_hammer_down`, and a task cancelling itself raises at its
        # next await instead of finishing the sale it is in the middle of.
        if task is not None and task is not _current_task():
            task.cancel()
        if self.lot is not None:
            self.lot.clock = None
            self.lot.deadline = None
            self.lot.timeout_by = None

    def _spawn(self, token: int, seconds: float) -> None:
        task, self._clock_task = self._clock_task, None
        if task is not None and task is not _current_task():
            task.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No loop -- a synchronous test driving the room directly. Every
            # rule still holds; only automatic settlement is absent, and the
            # auctioneer's gavel settles the lot exactly as it always did.
            return
        self._clock_task = loop.create_task(self._run_clock(token, seconds))

    async def _run_clock(self, token: int, seconds: float) -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            return

        async with self._lock:
            if token != self._clock_token or self.lot is None or self.phase != "live":
                return  # superseded -- a bid, a timeout, or the gavel got here first
            self._fire()

        # Outside the lock: broadcasting is I/O to an arbitrary number of
        # sockets, and holding the auction still for it would let one slow peer
        # delay everybody else's next bid.
        await self._announce()

    def _fire(self) -> None:
        """The countdown lapsed. Lock held, lot present, phase live."""
        assert self.lot is not None
        if self.lot.clock == "presenting":
            # The reveal has played; now the lot opens like any other.
            self._arm("opening", self.rules["open_seconds"])
            self.lot.version += 1
            self.version += 1
            return
        if self.lot.clock == "opening":
            self._pass_over("no bid in %ds" % self.rules["open_seconds"])
            return
        if self.lot.bidder_id is None:
            # A buffer called before anyone bid, and nobody bid in it. The last
            # recorded bid is no bid, so the player goes unsold.
            self._pass_over("no bid after the %ds buffer" % self.rules["timeout_seconds"])
            return

        # "closing" and "timeout" both lapse into a sale, however many
        # franchises are in the contest. Ten seconds of silence from all of
        # them is the room agreeing, and the highest bid is what it agreed to.
        try:
            self._hammer_down(how="on the clock")
        except RoomError as exc:
            # The standing bidder can no longer take the lot. It should not be
            # reachable -- a bid is checked on the way in and nothing between
            # then and here spends a purse -- but an exception escaping into a
            # background task would freeze the lot with nobody to tell.
            logger.warning("clock could not settle lot: %s", exc.message)
            self._pass_over(exc.message)

    def _hammer_down(self, *, how: str | None = None, checkpoint: bool = True) -> None:
        """
        Knock the lot down to the standing bidder. Lock held, lot present.

        Shared by the auctioneer's gavel, the clock and a resolving withdrawal,
        so no two of them can settle a lot differently. It raises rather than
        returning a failure: the gavel has a client to answer and the clock has
        a fallback, and neither wants a silent no-op.

        `checkpoint=False` is for a caller that has already taken one. A
        withdrawal that ends a contest is *one* action and must cost *one*
        undo: without this, `withdraw` would snapshot before removing the
        contender and this would snapshot again after, so the auctioneer's
        first undo would land in a half-applied state -- the sale reversed but
        the withdrawal still standing -- and only the second would get back to
        the contest. An undo that needs pressing twice to mean anything is
        worse than no undo, because the intermediate state looks legitimate.
        """
        lot = self.lot
        assert lot is not None
        if lot.bidder_id is None:
            raise RoomError("No bids — mark it unsold instead.", about="sell")

        player = self.players[lot.player_id]
        team = self.team_by_id(lot.bidder_id)

        # Re-check legality at the hammer. It cannot fail in this design, but a
        # rule enforced only on the way in is a rule waiting to be bypassed.
        blocked = self.blocked_reason(lot.bidder_id, player, lot.bid)
        if blocked:
            raise RoomError(
                f"{team['name']} cannot take this lot: {blocked}", about="sell"
            )

        # Taken only after every refusal above, so a raised hammer leaves no
        # orphan snapshot on the undo stack.
        if checkpoint:
            self._checkpoint()
        before = self.records.get(player.id) or Record()
        self.records[player.id] = Record(
            status="sold", team_id=lot.bidder_id, price=lot.bid,
            ts=time.time(), unsold_count=before.unsold_count,
        )
        self._append(
            "sold",
            f"{player.name} → {team['code']}" + (f" {how}" if how else ""),
            lot.bid,
        )
        self.records[player.id].seq = self.seq
        self.last_sale = {
            "seq": self.seq,
            "player_id": player.id,
            "player": player.name,
            "team_id": team["id"],
            "team": team["name"],
            "team_code": team["code"],
            "price": lot.bid,
            "base": player.base,
        }
        self._emit("sold", dict(self.last_sale))
        self._disarm()
        self.lot = None
        self.version += 1
        self._schedule_draw(get_settings().DRAW_GAP_SECONDS)

    def _pass_over(self, why: str | None = None, *, checkpoint: bool = True) -> None:
        """
        Mark the lot unsold. Lock held, lot present.

        `checkpoint=False` as in `_hammer_down`: one action, one undo entry.
        """
        lot = self.lot
        assert lot is not None
        player = self.players[lot.player_id]
        if checkpoint:
            self._checkpoint()
        before = self.records.get(player.id) or Record()
        self.records[player.id] = Record(
            status="unsold", ts=time.time(), unsold_count=before.unsold_count + 1
        )
        self._append("unsold", f"{player.name} unsold" + (f" — {why}" if why else ""))
        self._emit("unsold", {"player_id": player.id, "player": player.name, "base": player.base, "why": why})
        self._disarm()
        self.lot = None
        self.version += 1
        self._schedule_draw(get_settings().DRAW_GAP_SECONDS)

    async def _announce(self) -> None:
        """Tell every client what the clock just did."""
        if self._broadcast is None:
            return
        try:
            await self._broadcast()
        except Exception:
            logger.exception("clock broadcast failed")

    # ---------------------------------------------------------------- #
    # Auctioneer actions
    # ---------------------------------------------------------------- #

    async def open_waiting_room(self, client_id: str, countdown_seconds: int) -> None:
        self._require_auctioneer(client_id, "open the waiting room")
        async with self._lock:
            if self.phase not in ("lobby", "waiting"):
                raise RoomError("The auction has already started.", about="open_waiting_room")
            self.phase = "waiting"
            self.countdown_ends_at = time.time() + countdown_seconds
            minutes = max(1, round(countdown_seconds / 60))
            self._note(f"Waiting room open — {minutes} min to join")
            self.version += 1

    async def start_auction(self, client_id: str | None, blockers: list[str] | None = None) -> None:
        """
        Begin.

        Reachable from `waiting` (countdown run out, or the auctioneer's manual
        override) and straight from `lobby`, because an auctioneer who has
        everyone in the room already should not have to sit through a timer to
        prove it.

        `blockers` is the waiting room's start gate (accounts/invites.py, read
        by auction/ws.py): one sentence per invited delegate who has not yet
        claimed, sat down and acknowledged the rules. Any one refuses the start.
        `client_id=None` is the room starting itself, once the last invitee
        acknowledges in an open waiting room.
        """
        if client_id is not None:
            self._require_auctioneer(client_id, "start the auction")
        elif self.offline:
            # An offline room moves only when its auctioneer moves it.
            raise RoomError("An offline auction is started by its auctioneer.", about="start_auction")
        if blockers:
            more = f" (and {len(blockers) - 1} more)" if len(blockers) > 1 else ""
            raise RoomError(
                f"Waiting for your delegates: {blockers[0]}{more}.",
                about="start_auction",
            )
        async with self._lock:
            if self.phase == "live":
                raise RoomError("The auction is already running.", about="start_auction")
            if self.phase == "finished":
                raise RoomError("The auction has finished.", about="start_auction")
            if not self._loaded or not self.players:
                raise RoomError(
                    "No player pool loaded — run POST /api/v1/ingest first.",
                    about="start_auction",
                )
            self._checkpoint()
            self._seat_bidders()
            self.phase = "live"
            if self.started_at is None:
                self.started_at = time.time()
            self.countdown_ends_at = None
            self._note("Auction started")
            self.version += 1
            if self.lot is None:
                self._schedule_draw(get_settings().FIRST_DRAW_SECONDS)

    async def put_up(self, client_id: str, player_id: int) -> None:
        self._require_auctioneer(client_id, "put a player up")
        if self.auto_draw:
            raise RoomError(
                "The AI auctioneer is bringing players to the block. Take over to put one up by hand.",
                about="put_up",
            )
        async with self._lock:
            if self.phase != "live":
                raise RoomError("The auction is not running.", about="put_up")
            self._require_running("put a player up")
            if self.lot is not None:
                raise RoomError("Settle the current lot first.", about="put_up")

            player = self.players.get(player_id)
            if player is None:
                raise RoomError("No such player.", about="put_up")

            record = self.records[player_id]
            if record.status == "sold":
                raise RoomError(f"{player.name} is already sold.", about="put_up")

            # Maximum Players: the auction's lot limit. Counted from settled
            # lots, so re-auctioning an unsold player does not cost a second
            # place -- only reaching a new player does.
            settled = sum(1 for r in self.records.values() if r.status != "available")
            limit = self.rules.get("max_players") or len(self.players)
            if record.status == "available" and settled >= limit:
                raise RoomError(
                    f"The lot limit is reached — {limit} players have gone under the hammer.",
                    about="put_up",
                )

            self._checkpoint()
            # A hand-picked player who was waiting in a generated lot has had
            # his turn; he does not come up a second time from the queue.
            if player.id in self.lot_queue:
                self.lot_queue.remove(player.id)
            self._open_lot(player)

    def _open_lot(self, player: Player, how: str = "") -> None:
        """Put `player` on the block and start his clock. Lock held, no lot."""
        record = self.records[player.id]
        self.draw_history.append((self.tier_of(player), player.role_short))
        del self.draw_history[:-flowbook.HISTORY]
        # Opening ask is the base itself: the first bidder pays base, and
        # only the second onwards climbs the ladder.
        self.lot = Lot(player_id=player.id, bid=player.base, bidder_id=None, version=0)
        record.status = "available"
        self._append("note", f"{player.name} on the block{how}", player.base)
        self._emit("lot_open", {"player_id": player.id, "player": player.name, "base": player.base})
        # The clock starts the instant the player appears, not when the
        # auctioneer gets round to asking for bids. That is the point of
        # the rule: an unwanted lot costs the room ten seconds, not
        # however long it takes somebody to decide nobody wants him.
        #
        # A marquee player is the one exception: the room is watching his
        # reveal, so the lot is held for it first and the ten seconds
        # start when it ends (see _fire). Nobody loses bidding time to it.
        # Offline there is no clock at all: the lot stays on the block until
        # the auctioneer logs the sale or passes the player over.
        if self.offline:
            pass
        elif player.name in MARQUEE_PLAYERS:
            self._arm("presenting", MARQUEE_REVEAL_SECONDS)
        else:
            self._arm("opening", self.rules["open_seconds"])
        self.version += 1

    async def sell(self, client_id: str) -> None:
        """
        The gavel, brought down early.

        The clock would settle this lot on its own within ten seconds, so
        this is now an override rather than the only way a lot closes: an
        auctioneer who can see the room has finished bidding should not have to
        wait out a buffer nobody is going to use.
        """
        self._require_auctioneer(client_id, "sell a lot")
        async with self._lock:
            if not self.lot:
                raise RoomError("Nothing is on the block.", about="sell")
            self._require_running("sell a lot")
            self._hammer_down()

    async def mark_unsold(self, client_id: str) -> None:
        """Pass over the lot now, rather than waiting for the opening buffer."""
        self._require_auctioneer(client_id, "mark a lot unsold")
        async with self._lock:
            if not self.lot:
                raise RoomError("Nothing is on the block.", about="unsold")
            self._require_running("pass a player over")
            self._pass_over()

    async def undo(self, client_id: str) -> None:
        self._require_auctioneer(client_id, "undo")
        async with self._lock:
            if not self.undo_stack:
                raise RoomError("Nothing to undo.", about="undo")
            self._require_running("undo")
            snap = self.undo_stack.pop()
            self.records = snap.records
            self.lot = snap.lot
            self.log = snap.log
            self.seq = snap.seq
            self.phase = snap.phase  # type: ignore[assignment]
            if snap.timeouts:
                self.timeouts = dict(snap.timeouts)

            # The restored deadline is in the past by definition, so it is not
            # restored -- a lot handed back with 0.2 seconds on it would settle
            # again before anyone in the room could react to seeing it return.
            # The buffer it gets is a fresh full one, matched to whether a bid
            # stands on it.
            self._disarm()
            self._cancel_draw()
            self.last_sale = None
            if self.lot is not None and self.phase == "live" and not self.offline:
                if self.lot.bidder_id is not None:
                    self._arm("closing", self.rules["close_seconds"])
                else:
                    self._arm("opening", self.rules["open_seconds"])

            self._note("Undone")
            self.version += 1
            if self.lot is None and self.phase == "live":
                self._schedule_draw(get_settings().DRAW_GAP_SECONDS)

    async def finish(self, client_id: str) -> None:
        self._require_auctioneer(client_id, "finish the auction")
        async with self._lock:
            if self.phase == "finished":
                raise RoomError("Already finished.", about="finish")
            self._checkpoint()
            self._disarm()
            self._cancel_draw()
            self.on_break = None
            self._clear_lot_queue()
            self.phase = "finished"
            self.finished_at = time.time()
            self.lot = None
            self._note("Auction closed")
            self.version += 1
            self._emit("finished", {})

    async def reset(self, client_id: str) -> None:
        """
        Back to an empty lobby, keeping the pool and everyone's seat.

        Seats are deliberately kept: the people in the room are still in the
        room, and making ten franchises re-pick their teams after a practice
        run would be a worse experience than the reset is worth. The undo stack
        goes, because undoing across a reset would restore an auction that no
        longer exists.

        What it clears, in the order the client cares about: the lot and any
        bid standing on it, the clock running underneath it, every franchise's
        lifelines, every player's status back to available -- which is what
        restores the purses, since a purse here is derived from what a
        franchise has bought and never stored -- and the ledger.
        """
        self._require_auctioneer(client_id, "reset the room")
        async with self._lock:
            # Disarmed first. A clock left running across a reset would wake up
            # inside a fresh lobby holding a token from the auction before it;
            # the token check would refuse it, but stopping the task is honest
            # where relying on the guard is merely lucky.
            self._disarm()
            for pid in self.records:
                self.records[pid] = Record()
            self.lot = None
            self.log = []
            self.seq = 0
            self.undo_stack = []
            self._refill_timeouts()
            self._cancel_draw()
            self.last_sale = None
            self.auctioneer_feed = []
            self.ai_paused = False
            self.ai_status = "idle"
            self.on_break = None
            self.draw_history = []
            self._clear_lot_queue()
            self._seat_bidders()
            self.phase = "lobby"
            self.started_at = None
            self.finished_at = None
            self.countdown_ends_at = None
            self._note("Room reset — pool, purses and lifelines restored")
            self.version += 1

    async def set_rules(
        self,
        client_id: str,
        purse: int,
        max_squad: int,
        min_squad: int,
        max_overseas: int,
        max_players: int | None = None,
        min_overseas: int | None = None,
        marking_scheme: list[str] | None = None,
        flow: list[str] | None = None,
    ) -> None:
        """
        Change the auction's setup from the host's panel.

        **One save, three sections.** The numbers below, the auctioneer's
        marking scheme (what each franchise's report is graded on) and the
        auction flow (the order tiers of the pool come up in). The last two are
        optional so an older client sending only the numbers still works; an
        omitted one keeps its current value.

        **Uniform by construction (rule 2).** There is one `rules` dict and no
        per-team copy, so the merge below changes the budget and caps of every
        franchise at once. Everything derived from it -- `max_bid`, the places
        reserved for overseas and uncapped minimums, `squad n/max` -- is
        recomputed from this dict on the next broadcast.

        **Propagation.** The caller (`ws._dispatch`) broadcasts the full state
        after this returns, so every connected client replaces its rules in the
        same frame. `rules_version` is bumped, which invalidates every
        franchise's acknowledgement: the briefing reappears for all of them.

        Refused while a player is on the block -- changing the budget under a
        live bid would reprice a contest mid-flight -- and refused when it would
        make a squad that already exists illegal (see `validate_setup`).
        """
        self._require_auctioneer(client_id, "change the auction rules")

        proposed: dict[str, int] = {
            "purse": purse,
            "max_squad": max_squad,
            "min_squad": min_squad,
            "max_overseas": max_overseas,
            "max_players": self.rules.get("max_players", 0) if max_players is None else max_players,
            "min_overseas": self.rules["min_overseas"] if min_overseas is None else min_overseas,
        }

        try:
            new_scheme = (
                None if marking_scheme is None else setup_options.validate_scheme(marking_scheme)
            )
            new_flow = None if flow is None else setup_options.validate_flow(flow)
        except setup_options.SetupError as exc:
            raise RoomError(str(exc), about="rules") from exc

        async with self._lock:
            if self.lot is not None:
                raise RoomError(
                    "Settle the player on the block before changing the rules.",
                    about="rules",
                )
            squads = []
            for team in self.teams:
                summary = self.summary_for(team["id"])
                squads.append(
                    SquadPosition(
                        code=team["code"],
                        size=summary["size"],
                        overseas=summary["overseas"],
                        spent=summary["spent"],
                    )
                )
            try:
                clean = validate_setup(proposed, squads)
            except RuleViolation as exc:
                raise RoomError(str(exc), about="rules") from exc

            settled = sum(1 for r in self.records.values() if r.status != "available")
            if clean.get("max_players") == 0:
                clean["max_players"] = len(self.players)
            if self.players and clean["max_players"] < settled:
                raise RoomError(
                    f"{settled} players have already gone under the hammer; "
                    f"Maximum Players cannot be {clean['max_players']}.",
                    about="rules",
                )

            # What a franchise bids under: the numbers, and what it is marked
            # on. A change to either sends every franchise back to the briefing.
            # The flow is the auctioneer's own running order, so changing it
            # alone does not interrupt anybody.
            numbers_changed = any(self.rules.get(key) != value for key, value in clean.items())
            scheme_changed = new_scheme is not None and new_scheme != self.rules.get("marking_scheme")
            flow_changed = new_flow is not None and new_flow != self.rules.get("flow")
            first_save = not self.setup_saved

            self.rules.update(clean)
            if new_scheme is not None:
                self.rules["marking_scheme"] = new_scheme
            if new_flow is not None:
                self.rules["flow"] = new_flow
            self.setup_saved = True
            if numbers_changed or scheme_changed or first_save:
                self.rules_version += 1
            if numbers_changed or first_save:
                self._note(
                    f"Rules set — {money(self.rules['purse'])} budget, squad "
                    f"{self.rules['min_squad']}-{self.rules['max_squad']}, overseas "
                    f"{self.rules['min_overseas']}-{self.rules['max_overseas']}, "
                    f"{self.rules['max_players']} players"
                )
            if scheme_changed:
                labels = setup_options.scheme_labels(self.rules["marking_scheme"])
                self._note(
                    "Marking scheme set — " + " > ".join(labels)
                    if labels else "Marking scheme set — AUCTONIQ's own rating"
                )
            if flow_changed:
                self._note("Auction flow set — " + " > ".join(setup_options.flow_labels(self.rules["flow"])))
            self.version += 1

    # ---------------------------------------------------------------- #
    # Mode: online or offline, and who holds the chair
    # ---------------------------------------------------------------- #

    @property
    def offline(self) -> bool:
        """Placards in the room: no clock, no bids here, the auctioneer logs sales."""
        return self.rules.get("mode") == "offline"

    @property
    def auto_draw(self) -> bool:
        """
        Whether the room brings players to the block by itself.

        It does while the AI auctioneer holds the chair of an online room. A
        manual auctioneer brings each player up by hand -- a named player, the
        next one in the flow, or the next of a generated lot -- and can hand
        the chair to the AI, or take it back, at any point in the auction.
        """
        return (
            not self.offline
            and get_settings().AUTO_DRAW
            and self.rules.get("auctioneer") == "ai"
        )

    def tier_of(self, player: Player) -> str:
        return flowbook.tier_of(player)

    def _require_running(self, action: str) -> None:
        """Refuse an action while the auction is paused for a break. Lock held."""
        if self.on_break is not None:
            raise RoomError(
                f"The auction is paused for a break — resume it before you {action}.",
                about="break",
            )

    def _clear_lot_queue(self) -> None:
        self.lot_queue = []
        self.lot_plan = None

    def _next_player(self) -> tuple[Player | None, str]:
        """
        Who comes to the block next, and how to say so in the ledger. Lock held.

        A generated lot runs first, in its own order; otherwise the auction
        flow picks from everyone still to come. None once nobody is left or the
        lot limit is reached.
        """
        pool = self._drawable()
        if not pool:
            self._clear_lot_queue()
            return None, ""
        by_id = {p.id: p for p in pool}
        while self.lot_queue:
            player = by_id.get(self.lot_queue.pop(0))
            if player is not None:
                label = (self.lot_plan or {}).get("label", "lot")
                if not self.lot_queue:
                    self.lot_plan = None
                return player, f" ({label} lot)"
        self.lot_plan = None
        player = flowbook.pick(
            pool, self.rules.get("flow") or setup_options.DEFAULT_FLOW, self.draw_history,
        )
        return player, " (auction flow)"

    def _drawable(self) -> list[Player]:
        """Players still to come up, or none once the lot limit is reached."""
        settled = sum(1 for r in self.records.values() if r.status != "available")
        limit = self.rules.get("max_players") or len(self.players)
        if settled >= limit:
            return []
        return [p for p in self.players.values() if self.records[p.id].status == "available"]

    def _schedule_draw(self, seconds: float) -> None:
        """Draw the next player after `seconds`. Lock held. A no-op unless due."""
        if (
            not self.auto_draw or self.phase != "live" or self.lot is not None
            or self.on_break is not None
        ):
            return
        self._cancel_draw()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop: a synchronous caller, as with the clock
        self.next_draw_at = time.time() + seconds
        self._draw_task = loop.create_task(self._run_draw(self._draw_token, seconds))

    def _cancel_draw(self) -> None:
        self._draw_token += 1
        self.next_draw_at = None
        task, self._draw_task = self._draw_task, None
        if task is not None and task is not _current_task():
            task.cancel()

    async def _run_draw(self, token: int, seconds: float) -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            return
        async with self._lock:
            if (
                token != self._draw_token or self.phase != "live" or self.lot is not None
                or self.on_break is not None or not self.auto_draw
            ):
                return  # superseded: an undo, a finish, a break, a takeover
            self.next_draw_at = None
            self._draw_task = None
            player, how = self._next_player()
            if player is None:
                # Every player has been under the hammer, or the lot limit is
                # reached: the auction is over, and it closes itself.
                self._checkpoint()
                self._disarm()
                self.phase = "finished"
                self._note("Auction closed: every player has been drawn")
                self.version += 1
                self._emit("finished", {})
            else:
                self._checkpoint()
                self._open_lot(player, how)
        await self._announce()

    async def draw_next(self, client_id: str) -> None:
        """
        A manual auctioneer's one-click draw: bring up the next player of the
        generated lot, or the next one in the auction flow.
        """
        self._require_auctioneer(client_id, "bring up the next player")
        if self.auto_draw:
            raise RoomError(
                "The AI auctioneer is bringing players to the block. Take over to draw by hand.",
                about="draw",
            )
        async with self._lock:
            if self.phase != "live":
                raise RoomError("The auction is not running.", about="draw")
            self._require_running("bring up the next player")
            if self.lot is not None:
                raise RoomError("Settle the current lot first.", about="draw")
            player, how = self._next_player()
            if player is None:
                raise RoomError(
                    "Nobody is left to bring up: every player has been under the hammer, "
                    "or the lot limit is reached.",
                    about="draw",
                )
            self._checkpoint()
            self._open_lot(player, how)

    async def generate_lot(self, client_id: str, category: str, size: int) -> int:
        """
        Queue a lot of one role -- batters, bowlers, all-rounders or keepers --
        to come to the block next, in the manual chair or the AI's.

        The players are chosen and ordered by the auction flow, so a lot of
        bowlers still leads with the tiers the auctioneer put first. It
        replaces any lot already queued. Returns how many players it holds.
        """
        self._require_auctioneer(client_id, "generate a lot")
        label = setup_options.LOT_CATEGORIES.get(category)
        if label is None:
            raise RoomError("A lot is batters, bowlers, all-rounders or wicket-keepers.", about="lot")
        async with self._lock:
            if self.phase != "live":
                raise RoomError("A lot is generated once the auction is running.", about="lot")
            pool = [p for p in self._drawable() if p.role_short == category]
            if not pool:
                raise RoomError(f"No {label.lower()} are left to come up.", about="lot")
            lot = flowbook.build_lot(
                pool, self.rules.get("flow") or setup_options.DEFAULT_FLOW, size,
            )
            self.lot_queue = [p.id for p in lot]
            self.lot_plan = {"category": category, "label": label, "total": len(lot)}
            self._note(f"{label} lot generated — {len(lot)} players, in the auction flow's order")
            self.version += 1
            # Between lots in the AI's chair the next draw is normally already
            # due, and it will read this queue. If none is pending, start one.
            if self.lot is None and self.auto_draw and self._draw_task is None:
                self._schedule_draw(get_settings().FIRST_DRAW_SECONDS)
            return len(lot)

    async def clear_lot(self, client_id: str) -> None:
        """Drop the generated lot; the ordinary auction flow resumes."""
        self._require_auctioneer(client_id, "clear the lot")
        async with self._lock:
            if not self.lot_queue:
                raise RoomError("No lot is queued.", about="lot")
            label = (self.lot_plan or {}).get("label", "The")
            self._clear_lot_queue()
            self._note(f"{label} lot cleared — back to the auction flow")
            self.version += 1

    # ---------------------------------------------------------------- #
    # Breaks
    # ---------------------------------------------------------------- #

    async def take_break(self, client_id: str, note: str | None = None) -> None:
        """
        Pause the auction for a break. The human in the chair's call, whoever
        is bringing players up.

        Everything that moves stops: the lot's clock is stopped where it was,
        the next draw is cancelled, and no franchise may bid, fold or call a
        buffer. Every screen is told (`state.break`). Nothing is settled or
        lost -- a lot on the block is still on the block when play resumes.
        """
        self._require_auctioneer(client_id, "pause the auction")
        async with self._lock:
            if self.phase != "live":
                raise RoomError("Only a running auction can be paused.", about="break")
            if self.on_break is not None:
                raise RoomError("The auction is already paused.", about="break")
            held: dict[str, Any] = {}
            if self.lot is not None and self.lot.clock is not None:
                held = {
                    "clock": self.lot.clock,
                    "timeout_by": self.lot.timeout_by,
                    "left": max(0.0, (self.lot.deadline or time.time()) - time.time()),
                }
            self._disarm()
            self._cancel_draw()
            self.on_break = {
                "since": time.time(),
                "note": " ".join((note or "").split())[:80] or None,
                **held,
            }
            if self.lot is not None:
                self.lot.version += 1
            self._note("Auction paused for a break")
            self.version += 1

    async def end_break(self, client_id: str) -> None:
        """
        Resume after a break.

        A lot that was on the block gets a fresh full window -- the same
        choice `undo` makes, for the same reason: a clock handed back with
        half a second on it settles before anyone has looked up. A decision
        buffer is the exception, because its franchise paid a lifeline for it:
        it resumes with the time it had left.
        """
        self._require_auctioneer(client_id, "resume the auction")
        async with self._lock:
            if self.on_break is None:
                raise RoomError("The auction is not paused.", about="break")
            held, self.on_break = self.on_break, None
            self._note("Auction resumed")
            if self.phase == "live" and self.lot is not None and not self.offline:
                if held.get("clock") == "timeout" and held.get("left", 0) > 1:
                    self._arm("timeout", held["left"])
                    self.lot.timeout_by = held.get("timeout_by")
                elif self.lot.bidder_id is not None:
                    self._arm("closing", self.rules["close_seconds"])
                else:
                    self._arm("opening", self.rules["open_seconds"])
                self.lot.version += 1
            self.version += 1
            if self.phase == "live" and self.lot is None:
                self._schedule_draw(get_settings().FIRST_DRAW_SECONDS)

    # ---------------------------------------------------------------- #
    # Events, the auctioneer's feed, and the AI auctioneer's controls
    # ---------------------------------------------------------------- #

    def _emit(self, kind: str, data: dict[str, Any]) -> None:
        for hook in EVENT_HOOKS:
            try:
                hook(self, kind, data)
            except Exception:  # noqa: BLE001 - a hook must never stop the room
                logger.exception("room event hook failed on %s", kind)

    @property
    def ai_active(self) -> bool:
        """An online room whose chair is the AI auctioneer's."""
        return not self.offline and self.rules.get("auctioneer") == "ai"

    def post_feed(self, kind: str, text: str, **extra: Any) -> dict[str, Any]:
        """Add one auctioneer call to the feed. Broadcast by the caller."""
        self._feed_seq += 1
        entry = {"id": self._feed_seq, "kind": kind, "text": text, "at": time.time(), **extra}
        self.auctioneer_feed.append(entry)
        del self.auctioneer_feed[:-FEED_LIMIT]
        self.version += 1
        return entry

    async def ai_control(self, client_id: str, action: str) -> None:
        """
        The human in the chair, and the AI auctioneer beside them.

            pause / resume   silence the AI's calls, or let it speak again
                             (the room runs on either way)
            take_over        the human runs the room: the AI stops bringing
                             players up and the auctioneer does it by hand
            hand_back        the AI runs the room again, from where it stands

        Take over and hand back work at any point in the auction, as often as
        the auctioneer likes: a run of batters can be broken by hand, and the
        AI picked up again once the room has seen its bowlers. A lot already on
        the block is untouched by either -- the change shows in who brings up
        the next one.
        """
        self._require_auctioneer(client_id, "steer the AI auctioneer")
        async with self._lock:
            if self.offline:
                raise RoomError("The AI auctioneer runs online rooms.", about="ai")
            if action in ("pause", "resume") and not self.ai_active:
                raise RoomError("This room is not run by the AI auctioneer.", about="ai")
            if action == "pause":
                self.ai_paused = True
                self._note("AI auctioneer paused")
            elif action == "resume":
                self.ai_paused = False
                self._note("AI auctioneer resumed")
            elif action == "take_over":
                if not self.ai_active:
                    raise RoomError("You are already running the room by hand.", about="ai")
                self.rules["auctioneer"] = "manual"
                self.ai_paused = False
                self.ai_status = "idle"
                self._cancel_draw()
                self._note("The auctioneer took over from the AI")
            elif action == "hand_back":
                if self.ai_active:
                    raise RoomError("The AI auctioneer is already running the room.", about="ai")
                self.rules["auctioneer"] = "ai"
                self.ai_paused = False
                self.ai_status = "presiding"
                self._note("The AI auctioneer is running the room again")
                if self.phase == "live" and self.lot is None:
                    self._schedule_draw(get_settings().FIRST_DRAW_SECONDS)
            else:
                raise RoomError("Pause, resume, take over or hand back.", about="ai")
            self.version += 1

    def _require_online(self, action: str) -> None:
        if self.offline:
            raise RoomError(
                f"This is an offline auction: bids are made by placard in the room, so you cannot {action} here.",
                about="offline",
            )

    async def set_mode(self, client_id: str, mode: str, auctioneer: str) -> None:
        """
        Choose how the room runs: online (bids on screen, on the clock) or
        offline (placards in the room), and in an online room whether a person
        or the AI auctioneer holds the chair. Fixed once the auction starts:
        switching mid-auction would change what a lot is halfway through it.
        """
        self._require_auctioneer(client_id, "change how the room runs")
        try:
            mode, auctioneer = rulebook.validate_mode(mode, auctioneer)
        except RuleViolation as exc:
            raise RoomError(str(exc), about="mode") from exc
        async with self._lock:
            if self.phase not in ("lobby", "waiting"):
                raise RoomError("The mode is set before the auction starts.", about="mode")
            if mode == self.rules.get("mode") and auctioneer == self.rules.get("auctioneer"):
                return
            self.rules["mode"] = mode
            self.rules["auctioneer"] = auctioneer
            # The briefing changes with the mode, so every franchise reads it again.
            self.rules_version += 1
            self._note(
                "Offline auction: placards in the room, sales logged by the auctioneer"
                if mode == "offline"
                else f"Online auction, run by the {'AI' if auctioneer == 'ai' else 'manual'} auctioneer"
            )
            self.version += 1

    async def record_sale(self, client_id: str, team_id: int, price: int) -> None:
        """
        Offline: log the sale the room just made by placard -- who bought the
        player on the block, and for how much. Checked exactly as an online bid
        would be (purse, squad, overseas, places kept for minimums), then
        knocked down by the same hammer, so History, Results and the stats
        cannot tell an offline sale from an online one. One undo reverses it.
        """
        self._require_auctioneer(client_id, "log a sale")
        async with self._lock:
            if not self.offline:
                raise RoomError("Online lots are sold by bidding. Use the gavel instead.", about="record_sale")
            if self.phase != "live":
                raise RoomError("The auction is not running.", about="record_sale")
            if self.lot is None:
                raise RoomError("Nothing is on the block.", about="record_sale")
            self._require_running("log a sale")
            team = self.team_by_id(team_id)
            if team is None:
                raise RoomError("Choose a franchise in this room.", about="record_sale")
            player = self.players[self.lot.player_id]
            if price < player.base:
                raise RoomError(
                    f"{player.name}'s base price is {money(player.base)}; the sale cannot be lower.",
                    about="record_sale",
                )
            if price > self.rules["purse"]:
                raise RoomError("That is more than a whole purse.", about="record_sale")
            blocked = self.blocked_reason(team_id, player, price)
            if blocked:
                raise RoomError(f"{team['name']} cannot buy {player.name}: {blocked}.", about="record_sale")
            self._checkpoint()
            self.lot.bid = price
            self.lot.bidder_id = team_id
            self._hammer_down(how="in the room", checkpoint=False)

    # ---------------------------------------------------------------- #
    # Bidding
    # ---------------------------------------------------------------- #

    async def bid(
        self,
        client_id: str,
        amount: int | None = None,
        lot_version: int | None = None,
    ) -> int:
        """
        Place a bid for the connection's own franchise.

        This is the one method where concurrency is a real hazard, and it is
        guarded twice. The lock serialises processing, so two simultaneous bids
        become an ordered pair rather than a torn read. The version check then
        refuses the loser if the lot moved underneath it -- without that, both
        bids would be applied in turn and the second would silently overwrite
        the first at the same price.

        `amount` is the jumpbid: a franchise naming its own figure to skip the
        ladder. It is checked, never trusted -- it must clear the current ask,
        must be a whole number of lakh, and must be inside the bidder's purse.
        """
        seat = self._require_franchise(client_id, "bid")
        self._require_online("bid")
        team_id = seat.team_id
        assert team_id is not None  # guaranteed by _require_franchise

        async with self._lock:
            self._require_briefed(seat, "bid")
            if self.phase != "live":
                raise RoomError("The auction is not running.", about="bid")
            if self.on_break is not None:
                raise RoomError("The auction is paused for a break — bidding reopens when it resumes.", about="break")
            if not self.lot:
                raise RoomError("Nothing is on the block.", about="bid")
            if self.lot.clock == "presenting":
                raise RoomError(_PRESENTING, about="bid")

            if lot_version is not None and lot_version != self.lot.version:
                raise RoomError(
                    "Someone bid first — the price has moved.", about="bid"
                )

            if self.lot.bidder_id == team_id:
                raise RoomError("You already hold the bid.", about="bid")
            if team_id in self.lot.folded:
                raise RoomError(
                    "You withdrew from this player — you cannot bid on him again.",
                    about="bid",
                )

            player = self.players[self.lot.player_id]
            # Rule 4: the standard ask is the base, then +0.25 Cr; a jump must
            # clear the ask and land on the 0.25 Cr grid.
            try:
                target, jump = check_bid_amount(
                    amount,
                    base=player.base,
                    current=self.lot.bid,
                    has_bid=self.lot.bidder_id is not None,
                    increment=self.rules["increment"],
                )
            except RuleViolation as exc:
                raise RoomError(str(exc), about="bid") from exc

            blocked = self.blocked_reason(team_id, player, target)
            if blocked:
                raise RoomError(blocked, about="bid")

            team = self.team_by_id(team_id)
            self._checkpoint()
            self.lot.bid = target
            self.lot.bidder_id = team_id
            self.lot.version += 1

            self._append(
                "bid",
                f"{team['code']} {'jumps to' if jump else 'bids'}",
                target,
            )

            # Bidding puts you in the contest, and stays that way until you
            # withdraw. It is what the clock consults before knocking a lot
            # down: one contender is a lot the buffer may settle, two is a
            # contest that only a withdrawal resolves.
            if team_id not in self.lot.contenders:
                self.lot.contenders.append(team_id)

            # Every bid resets the buffer to a full ten seconds, from
            # whichever clock was running -- a timeout somebody just spent a
            # lifeline on. That is the intended trade: a
            # lifeline buys the room thirty seconds to think, and the moment
            # somebody acts on the thinking, the ordinary rule resumes.
            self._arm("closing", self.rules["close_seconds"])

            self.version += 1
            return target

    # ---------------------------------------------------------------- #
    # Withdrawal
    # ---------------------------------------------------------------- #

    async def withdraw(self, client_id: str) -> int:
        """
        Fold: step out of the player on the block (rule 6).

        Any franchise that is not leading may fold, whether or not it has bid.
        A folded franchise cannot bid on this player again; the next player
        puts it back in contention.

        **Settling early.** After the fold, the room counts the connected
        franchises still able to act -- neither leading nor folded:

          none, a bid stands   the contest is over: sold to the leader now.
          none, no bid         nobody wants him: unsold now.
          some                 the auction carries on. A closing window gets a
                               fresh full buffer, so a fold never shortens
                               anyone else's thinking time. If the folder was
                               holding a decision buffer, the buffer ends and
                               the standard timer resumes. An opening window is
                               not extended.

        **The leader may not fold.** Stepping back from your own standing bid
        is retracting it -- a different act, and the one the host's undo is for.

        Returns how many franchises can still act on this lot.
        """
        seat = self._require_franchise(client_id, "withdraw")
        self._require_online("withdraw")
        team_id = seat.team_id
        assert team_id is not None  # guaranteed by _require_franchise

        async with self._lock:
            self._require_briefed(seat, "withdraw")
            if self.phase != "live":
                raise RoomError("The auction is not running.", about="withdraw")
            if self.on_break is not None:
                raise RoomError("The auction is paused for a break.", about="break")
            if not self.lot:
                raise RoomError("Nothing is on the block.", about="withdraw")
            if self.lot.clock == "presenting":
                raise RoomError(_PRESENTING, about="withdraw")
            if self.lot.bidder_id == team_id:
                raise RoomError(
                    "You hold the bid — withdrawing would retract it. "
                    "Let it stand, or be outbid.",
                    about="withdraw",
                )
            if team_id in self.lot.folded:
                raise RoomError("You have already withdrawn from this player.", about="withdraw")

            self._checkpoint()
            self.lot.folded.append(team_id)
            self.lot.contenders = [t for t in self.lot.contenders if t != team_id]
            self.lot.version += 1

            team = self.team_by_id(team_id)
            self._append("withdraw", f"{team['code']} withdraws")

            still_in = [
                t for t in self.connected_team_ids()
                if t != self.lot.bidder_id and t not in self.lot.folded
            ]
            if not still_in:
                # `checkpoint=False`: the snapshot above covers this whole
                # action, so one undo reverses the fold and its settlement.
                if self.lot.bidder_id is not None:
                    try:
                        self._hammer_down(how="unopposed", checkpoint=False)
                    except RoomError as exc:
                        logger.warning("withdrawal could not settle lot: %s", exc.message)
                        self._pass_over(exc.message, checkpoint=False)
                else:
                    self._pass_over("every franchise withdrew", checkpoint=False)
            elif self.lot.clock == "closing":
                self._arm("closing", self.rules["close_seconds"])
            elif self.lot.clock == "timeout" and self.lot.timeout_by == team_id:
                # The buffer was this franchise's to think in, and it has
                # decided. The standard timer resumes for everyone else.
                if self.lot.bidder_id is not None:
                    self._arm("closing", self.rules["close_seconds"])
                else:
                    self._arm("opening", self.rules["open_seconds"])
                self.lot.timeout_by = None

            self.version += 1
            return len(still_in)

    # ---------------------------------------------------------------- #
    # Lifelines
    # ---------------------------------------------------------------- #

    async def call_timeout(self, client_id: str) -> int:
        """
        Spend a lifeline and freeze the block for thirty seconds.

        Three refusals, and each one is a rule rather than a guard:

        **Only while the closing buffer runs.** A timeout is for answering a
        bid. Before anyone has bid there is nothing to answer, and allowing one
        there would let a franchise freeze a lot nobody wants for half a minute
        at a time.

        **Not by the franchise holding the bid.** The leader already has what
        they want; thirty more seconds of it is a filibuster, not a strategy.
        The lifeline exists for the teams deciding whether to come back at
        them.

        **Not on top of another timeout.** The check that the closing buffer is
        running is also the check that stops two of these stacking into a
        minute, and it is what makes the simultaneous case safe -- see below.

        **The race.** Two franchises pressing this in the same millisecond both
        serialise on `self._lock`. The winner finds `clock == "closing"`,
        spends a lifeline and arms the freeze. The loser then finds
        `clock == "timeout"` and is refused -- with their own lifeline
        untouched, because the decrement happens after the check and under the
        same lock. Neither team is charged for an action the room did not take.
        """
        seat = self._require_franchise(client_id, "call a timeout")
        self._require_online("call a timeout")
        team_id = seat.team_id
        assert team_id is not None  # guaranteed by _require_franchise

        async with self._lock:
            self._require_briefed(seat, "call a decision buffer")
            if self.phase != "live":
                raise RoomError("The auction is not running.", about="timeout")
            if self.on_break is not None:
                raise RoomError("The auction is paused for a break.", about="break")
            if not self.lot:
                raise RoomError("Nothing is on the block.", about="timeout")
            if self.lot.clock == "presenting":
                raise RoomError(_PRESENTING, about="timeout")

            if self.lot.clock == "timeout":
                holder = self.team_by_id(self.lot.timeout_by)
                raise RoomError(
                    f"{holder['code'] if holder else 'Another franchise'} already "
                    "has the room held.",
                    about="timeout",
                )
            # Rule 5: decision time is available whenever a player is up --
            # in the opening window as well as after a bid. Expiry settles to
            # the last recorded bid either way (see `_fire`).
            if self.lot.clock not in ("opening", "closing"):
                raise RoomError("The block is not open for bidding.", about="timeout")
            if team_id in self.lot.folded:
                raise RoomError(
                    "You withdrew from this player — there is nothing to decide.",
                    about="timeout",
                )
            if self.lot.bidder_id == team_id:
                raise RoomError(
                    "You hold the bid — a timeout is for the teams answering it.",
                    about="timeout",
                )

            left = self.timeouts_left(team_id)
            if left <= 0:
                raise RoomError(
                    f"No timeouts left — all {self.rules['timeouts_per_team']} are spent.",
                    about="timeout",
                )

            self._checkpoint()
            self.timeouts[team_id] = left - 1
            self.lot.timeout_by = team_id

            team = self.team_by_id(team_id)
            self._append(
                "timeout",
                f"{team['code']} calls a decision buffer — {left - 1} left",
            )
            self._arm("timeout", self.rules["timeout_seconds"])
            self.version += 1
            return left - 1

    # ---------------------------------------------------------------- #
    # Broadcast shape
    # ---------------------------------------------------------------- #

    def state_payload(self) -> dict[str, Any]:
        """The room as every client sees it. No player pool — see RoomState."""
        connected = self.connected_team_ids()
        now = time.time()

        # Who bought whom, so a client can rebuild squads and the price column
        # without a second request. Sent as [player_id, price] pairs rather than
        # whole player rows: the client already holds the pool from
        # GET /api/v1/players and only needs the auction's verdict on it. Two
        # hundred and fifty pairs is a few kilobytes, where the equivalent in
        # player objects would be most of a megabyte on every bid.
        buys: dict[int, list[list[int]]] = {team["id"]: [] for team in self.teams}
        unsold: list[int] = []
        for pid, rec in self.records.items():
            if rec.status == "sold" and rec.team_id in buys:
                buys[rec.team_id].append([pid, rec.price or 0])
            elif rec.status == "unsold":
                unsold.append(pid)

        teams = []
        for team in self.teams:
            summary = self.summary_for(team["id"])
            teams.append(
                {
                    "id": team["id"],
                    "name": team["name"],
                    "code": team["code"],
                    "color": team["color"],
                    "fictional": bool(team.get("fictional")),
                    "connected": team["id"] in connected,
                    "buys": buys[team["id"]],
                    "timeouts_left": self.timeouts_left(team["id"]),
                    "acknowledged": self.is_briefed(team["id"]),
                    **summary,
                }
            )

        lot = None
        if self.lot:
            player = self.players[self.lot.player_id]
            bidder = self.team_by_id(self.lot.bidder_id)
            lot = {
                "player_id": player.id,
                "player_name": player.name,
                "role": player.role,
                "country": player.country,
                "overseas": player.overseas,
                "rating": player.rating,
                # Which tier of the auction flow he came from.
                "tier": self.tier_of(player),
                "base": player.base,
                "bid": self.lot.bid,
                "bidder_id": self.lot.bidder_id,
                "bidder_code": bidder["code"] if bidder else None,
                "next_ask": self.next_ask,
                "version": self.lot.version,
                "clock": self.lot.clock,
                # The full length of a marquee hold, so a client can place its
                # reveal on the room's timeline: seconds in = this - ends_in.
                "reveal_seconds": (
                    MARQUEE_REVEAL_SECONDS if self.lot.clock == "presenting" else None
                ),
                "deadline": self.lot.deadline,
                # Seconds left as this frame is written. Sent beside the
                # absolute deadline because ten seconds is short enough for
                # clock skew to matter: a client two seconds fast would show a
                # lot expiring while the room still holds it open. Anchoring on
                # this and counting down locally has no skew to accumulate.
                "ends_in": (
                    max(0.0, round(self.lot.deadline - now, 3))
                    if self.lot.deadline is not None
                    else None
                ),
                "timeout_by_id": self.lot.timeout_by,
                "timeout_by_code": (
                    (self.team_by_id(self.lot.timeout_by) or {}).get("code")
                ),
                "contenders": list(self.lot.contenders),
                "contender_codes": [
                    (self.team_by_id(t) or {}).get("code", "?")
                    for t in self.lot.contenders
                ],
                "folded": list(self.lot.folded),
                "folded_codes": [
                    (self.team_by_id(t) or {}).get("code", "?")
                    for t in self.lot.folded
                ],
                "has_bid": self.lot.bidder_id is not None,
                # Why each franchise cannot meet the next ask, or None if it can.
                # Computed here so a station shows the room's own reason --
                # including the places kept for overseas and uncapped minimums --
                # instead of re-deriving it and risking a different answer.
                "blocked": {
                    str(team["id"]): self.blocked_reason(team["id"], player, self.next_ask)
                    for team in self.teams
                },
                "jump_options": jump_options(
                    player.base,
                    self.lot.bid,
                    self.lot.bidder_id is not None,
                    self.rules["jump_steps"],
                ),
            }

        return {
            "type": "state",
            "room": self.code,
            "room_kind": self.kind,
            "room_type": self.room_type,
            "version": self.version,
            # What this server build understands. A client can compare it with
            # what it intends to send and say so plainly, instead of firing a
            # message at a process that predates it and showing nothing.
            "supports": supported_message_types(),
            "phase": self.phase,
            "rules": copy.deepcopy(self.rules),
            "rules_version": self.rules_version,
            "briefing": rules_list(self.rules),
            "teams": teams,
            "lot": lot,
            "log": self.log[:40],
            "unsold": unsold,
            "counts": self.counts(),
            "countdown_ends_at": self.countdown_ends_at,
            # The latest sale, for the SOLD banner; `seq` changes per sale.
            "last_sale": self.last_sale,
            # Live standings for the leaderboard: every franchise's spend, squad,
            # role mix and AUCTONIQ value, and the room's totals.
            "standings": leaderboard.standings(self),
            # Online rooms draw players at random: "random", or "manual" when
            # the auctioneer picks (offline). And when the next draw is due.
            "draw": "random" if self.auto_draw else "manual",
            "next_draw_at": self.next_draw_at,
            # Whether Auction Setup has been saved: until it has, the
            # auctioneer's screen opens the form by itself.
            "setup_saved": self.setup_saved,
            # The catalogue the setup form offers, so the client never hard-codes
            # a factor or a tier the room would refuse.
            "setup_options": {
                "max_factors": setup_options.MAX_FACTORS,
                "factors": [
                    {"key": key, "label": label, "blurb": blurb}
                    for key, (label, blurb) in setup_options.FACTORS.items()
                ],
                "example_scheme": list(setup_options.EXAMPLE_SCHEME),
                "lot_categories": [
                    {"key": key, "label": label}
                    for key, label in setup_options.LOT_CATEGORIES.items()
                ],
            },
            # The auction flow: the tiers in the auctioneer's order, with how
            # many players each still has to come.
            "flow": self._flow_payload(),
            # A generated lot still running: what it is of and how many are left.
            "lot_plan": (
                {**self.lot_plan, "left": len(self.lot_queue)} if self.lot_plan and self.lot_queue else None
            ),
            # A break in progress: when it began and the auctioneer's note.
            "break": (
                {"since": self.on_break["since"], "note": self.on_break.get("note")}
                if self.on_break is not None else None
            ),
            # The auctioneer's calls (the AI auctioneer's, online), newest last,
            # and what the AI is doing.
            "auctioneer_feed": self.auctioneer_feed[-12:],
            "ai": {
                "active": self.ai_active,
                "status": self.ai_status if self.ai_active else "idle",
                "paused": self.ai_paused,
            },
            "connected": len(self.seats),
            # Whether the chair is occupied, so a seat picker can show it as taken
            # -- the same way a franchise tile greys out -- instead of offering a
            # login the room would only refuse.
            "auctioneer_present": any(
                s.role == "auctioneer" for s in self.seats.values()
            ),
        }

    def _flow_payload(self) -> list[dict[str, Any]]:
        available = [p for p in self.players.values() if self.records[p.id].status == "available"]
        counts = {
            row["key"]: row for row in flowbook.tier_counts(self.players.values(), available)
        }
        order = setup_options.validate_flow(
            [key for key in self.rules.get("flow") or [] if key in setup_options.TIERS]
        )
        return [counts[key] for key in order]

    # ---------------------------------------------------------------- #
    # Post-auction report
    # ---------------------------------------------------------------- #

    def report(self) -> dict[str, Any]:
        """
        The closing report: a Playing XI per franchise, ratings, and purse.

        The XI is picked by role first and rating second, because a side chosen
        purely on rating regularly comes out with no keeper and eight batters.
        The shape is one keeper, four batters, two all-rounders and three
        bowlers, with the eleventh slot going to the best player left -- then
        the overseas cap is applied by swapping the weakest overseas pick for
        the strongest Indian outside the side, repeatedly, until it is legal.

        It is a heuristic and it says so. It is not trying to be a selection
        committee; it is trying to make a squad legible at a glance.
        """
        franchises = []

        for team in self.teams:
            squad = sorted(
                self.squad_of(team["id"]),
                key=lambda p: (p.rating if p.rating is not None else 0),
                reverse=True,
            )
            summary = self.summary_for(team["id"])
            xi = self._pick_xi(squad)

            rated = [p.rating for p in squad if p.rating is not None]
            xi_rated = [p.rating for p in xi if p.rating is not None]

            franchises.append(
                {
                    "team": {k: team[k] for k in ("id", "name", "code", "color")},
                    "squad_size": len(squad),
                    "overseas": sum(1 for p in squad if p.overseas),
                    "spent": summary["spent"],
                    "purse": self.rules["purse"],
                    "left": summary["left"],
                    "squad_rating": round(sum(rated) / len(rated), 2) if rated else None,
                    "xi_rating": round(sum(xi_rated) / len(xi_rated), 2) if xi_rated else None,
                    "playing_xi": [self._player_row(p, team["id"]) for p in xi],
                    "bench": [
                        self._player_row(p, team["id"]) for p in squad if p not in xi
                    ],
                    "incomplete": len(squad) < XI_SIZE,
                }
            )

        # Ranked by the side they can actually field, not by what they spent --
        # but a complete side always outranks an incomplete one, whatever the
        # averages say. Sorting on mean rating alone puts a franchise holding
        # one 9.5 and nobody else above a full eleven averaging 9.3, which is
        # exactly backwards: the first cannot take the field at all.
        franchises.sort(
            key=lambda f: (not f["incomplete"], f["xi_rating"] or 0),
            reverse=True,
        )

        counts = self.counts()
        return {
            "generated_at": time.time(),
            "phase": self.phase,
            "rules": dict(self.rules),
            "totals": {
                **counts,
                "purse_pool": self.rules["purse"] * len(self.teams),
            },
            "franchises": franchises,
        }

    def _player_row(self, player: Player, team_id: int) -> dict[str, Any]:
        record = self.records.get(player.id, Record())
        return {
            "id": player.id,
            "name": player.name,
            "role": player.role,
            "role_short": player.role_short,
            "country": player.country,
            "overseas": player.overseas,
            "rating": player.rating,
            "price": record.price if record.team_id == team_id else None,
        }

    @staticmethod
    def _pick_xi(squad: list[Player]) -> list[Player]:
        """`squad` must already be sorted best-first."""
        if len(squad) <= XI_SIZE:
            return list(squad)

        quota = {"WK": 1, "BAT": 4, "AR": 2, "BOWL": 3}
        chosen: list[Player] = []

        for player in squad:
            if quota.get(player.role_short, 0) > 0:
                quota[player.role_short] -= 1
                chosen.append(player)

        # Any unfilled quota (a squad with no keeper, say) leaves room for the
        # best players not yet picked.
        for player in squad:
            if len(chosen) >= XI_SIZE:
                break
            if player not in chosen:
                chosen.append(player)

        # Overseas cap, applied by substitution rather than by rejection, so a
        # squad that is legal overall always yields a legal XI.
        def overseas_count(side: list[Player]) -> int:
            return sum(1 for p in side if p.overseas)

        while overseas_count(chosen) > XI_MAX_OVERSEAS:
            weakest = min(
                (p for p in chosen if p.overseas),
                key=lambda p: (p.rating if p.rating is not None else 0),
            )
            replacement = next(
                (p for p in squad if not p.overseas and p not in chosen), None
            )
            if replacement is None:
                break  # not enough domestic players to fix it; report as-is
            chosen[chosen.index(weakest)] = replacement

        return chosen[:XI_SIZE]


# One room per process. A multi-room build would key these by an id; there is
# one auction here, and inventing a registry for it now would be machinery
# without a user.
room = AuctionRoom()

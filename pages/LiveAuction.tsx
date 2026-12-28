/**
 * LiveAuction.tsx
 * The `/auction` route: the room, end to end.
 *
 * One socket, one engine adapter, four screens chosen by the room's phase and
 * the seat you hold:
 *
 *              lobby            waiting          live              finished
 *   no seat    seat picker      seat picker      seat picker       report
 *   auctioneer split screen     waiting room     split screen      report
 *   franchise  waiting room     waiting room     block             report
 *
 * The phase comes from the server, so every client changes screen at the same
 * moment — a franchise does not have to be told the auction started, their
 * block simply opens. That is the whole difference between this and Phase 3.
 *
 * The auctioneer is given the split screen during `lobby` rather than a holding
 * page, because that is where the control to open the waiting room lives and
 * because the minutes before an auction are exactly when they want the pool and
 * the Scout in front of them.
 *
 * Two engines are in play and the split is deliberate. `useAuctionEngine` still
 * hydrates the 284-player pool from REST, because that is work the room has no
 * reason to repeat; `useSocketEngine` overlays the auction half with the room's
 * own state. Every view below therefore renders against the live room while
 * being, line for line, the same component the offline console uses.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { motion, useReducedMotion } from "framer-motion";
import gsap from "gsap";
import { Gavel } from "lucide-react";

import { mayLeaveAuction, setHeld, setPresence, useAuctionLock } from "../console/auctionLock";
import { createRoom, currentRoom, DEFAULT_ROOM, enterRoom, leaveRoom, markRoomClaimed, normaliseRoomCode, useRoom } from "../console/auctionRoom";
import { money } from "../console/format";
import { franchiseByCode } from "../console/franchises";
import { cardVariants, gridVariants } from "../console/motion";
import { useSocketEngine } from "../console/socketEngine";
import { useAuctionEngine } from "../console/useAuctionEngine";
import { useScout } from "../console/useScout";
import { useAuctionSocket } from "../hooks/useAuctionSocket";

import ReloadPoolButton from "../components/ReloadPoolButton";
import StadiumBackdrop from "../components/Sections/StadiumBackdrop";
import AdminSplitScreen from "../components/Auction/AdminSplitScreen";
import PostAuctionReport from "../components/Auction/PostAuctionReport";
import SocketBlock from "../components/Auction/SocketBlock";
import AuctiqNav from "../components/Global/AuctiqNav";
import WaitingRoom from "../components/Auction/WaitingRoom";
import AuctionBriefing from "../components/Auction/AuctionBriefing";
import LiveMarquee from "../components/Marquee/LiveMarquee";
import RoomGate from "../components/Auction/RoomGate";
import BreakBanner from "../components/Auction/setup/BreakBanner";
import SoldBanner from "../components/Auction/fx/SoldBanner";

import "../console/console.css";

interface Toast {
  id: number;
  message: string;
  kind?: "err";
}

/**
 * The night theme, applied once around every screen this route can show.
 *
 * `LiveAuctionInner` returns from seven different places — the join form, the
 * waiting room, the block, the report, and the error states — so wrapping the
 * component rather than each return is the only way to cover them all without
 * seven identical edits that a future eighth return would silently miss.
 *
 * Nothing inside is touched: no props, no logic, no markup. `.console-dark`
 * redefines console.css's palette tokens for this subtree and the backdrop is a
 * fixed layer behind it.
 */
export default function LiveAuction() {
  /*
    An invite's link (`/auction/live?room=CODE`, from the bell after a pass is
    claimed) takes this tab into that room. auctionRoom.ts reads `?room=` only
    on a fresh page load, so an in-app navigation is handled here.
  */
  const location = useLocation();
  const navigate = useNavigate();
  useEffect(() => {
    const params = new URLSearchParams(location.search);
    const code = normaliseRoomCode(params.get("room"));
    if (!params.has("room")) return;
    if (code) enterRoom(code);
    params.delete("room");
    const rest = params.toString();
    navigate({ pathname: location.pathname, search: rest ? `?${rest}` : "" }, { replace: true });
  }, [location.search, location.pathname, navigate]);

  return (
    <div className="console-dark">
      <StadiumBackdrop variant="console" />
      {/* The site menu, so the room is never a dead end. */}
      <AuctiqNav placement="static" />
      <LiveAuctionInner />
    </div>
  );
}

function LiveAuctionInner() {
  const local = useAuctionEngine();
  const socket = useAuctionSocket();
  const engine = useSocketEngine(local, socket);
  const scout = useScout();

  const [toasts, setToasts] = useState<Toast[]>([]);
  const toastId = useRef(1);
  const toastTimers = useRef<number[]>([]);

  const notify = useCallback((message: string, kind?: "err") => {
    const id = toastId.current++;
    setToasts((prev) => [...prev, { id, message, kind }]);
    const timer = window.setTimeout(
      () => setToasts((prev) => prev.filter((toast) => toast.id !== id)),
      kind === "err" ? 4200 : 2600,
    );
    toastTimers.current.push(timer);
  }, []);

  useEffect(
    () => () => {
      for (const timer of toastTimers.current) window.clearTimeout(timer);
    },
    [],
  );

  useEffect(() => {
    document.title = "AUCTONIQ · Live Bidding";
  }, []);

  /*
    Every refusal from the room becomes a toast.

    The room answers a rejected bid asynchronously, so there is no call site to
    return it to — this is the one place it can surface. Dismissed immediately
    after so the same message can be raised again on the next attempt, which
    during a contested lot is common.
  */
  const { error, dismissError } = socket;
  useEffect(() => {
    if (!error) return;
    notify(error, "err");
    dismissError();
  }, [error, notify, dismissError]);

  const { isLoadingRoster, rosterError } = local;
  const { checkHealth } = scout;
  useEffect(() => {
    if (isLoadingRoster || rosterError) return;
    checkHealth();
  }, [isLoadingRoster, rosterError, checkHealth]);

  const leaveSeat = useCallback(() => {
    // Dropping a seat means disconnecting. The room frees it when the socket
    // closes and there is no "release my seat" message to send, so a reload is
    // still the mechanism.
    //
    // What the reload cannot carry is the *intent*. Local state does not
    // survive one, and the finished-phase branch below is evaluated before the
    // seat is looked at — so a plain reload dropped the seat and then rendered
    // the auction report again, which is the screen the user was trying to
    // leave. From the outside the button did nothing at all.
    //
    // So the intent goes in the URL, which is the one thing that does survive.
    // `replace` rather than `assign`: the seat has been given up, and a back
    // button that appears to return you to it is a lie.
    if (!mayLeaveAuction()) return; // bidding in a running auction
    const url = new URL(window.location.href);
    url.searchParams.set("seat", "pick");
    window.location.replace(url.toString());
  }, []);

  const phase = socket.state?.phase ?? "lobby";
  const role = socket.seat?.role ?? null;

  /*
    A bidder is held in the room while the auction runs (console/auctionLock.ts),
    and one who comes back after a refresh is put straight back in their seat.
    The first tries can meet their own old connection still closing, so it is
    tried a few times; after that the room's own reason stands on the picker.
  */
  const here = useRoom();
  const { held } = useAuctionLock();
  const { claimSeat, status } = socket;
  const teamId = socket.seat?.team_id ?? null;
  const code = here.code ?? DEFAULT_ROOM;
  useEffect(() => {
    setPresence(role === "auctioneer" || role === "franchise" ? role : null);
    return () => setPresence(null);
  }, [role]);
  useEffect(() => {
    if (role === "auctioneer") setHeld(null);
    else if (role === "franchise" && teamId !== null) setHeld(phase === "live" ? { room: code, teamId } : null);
  }, [role, teamId, phase, code]);
  useEffect(() => {
    if (role === null && socket.state && phase !== "live") setHeld(null);
  }, [role, phase, socket.state]);
  useEffect(() => {
    if (role !== null || phase !== "live" || status !== "open" || held?.room !== code) return;
    let tries = 0;
    const claim = () => {
      tries += 1;
      if (tries <= 4) claimSeat({ role: "franchise", teamId: held.teamId });
    };
    claim();
    const timer = window.setInterval(claim, 2000);
    return () => window.clearInterval(timer);
  }, [role, phase, status, held, code, claimSeat]);

  /*
    The layer every screen below renders on top of itself: the toasts, and the
    marquee reveal. The reveal is mounted for anyone holding a seat while the
    auction is live, franchises and auctioneer alike, so the whole room sees a
    marquee player arrive together -- the room holds the lot until it ends.
  */
  const toastLayer = (
    <>
      {role !== null && phase === "live" && <LiveMarquee socket={socket} />}
      {/* An offline sale, announced on every screen in the room. */}
      <SoldBanner socket={socket} />
      {/* A break called by the auctioneer, announced on every screen in the room. */}
      <BreakBanner socket={socket} />
      <div className="toasts" aria-live="polite">
        {toasts.map((toast) => (
          <div key={toast.id} className={`toast${toast.kind === "err" ? " err" : ""}`}>
            {toast.message}
          </div>
        ))}
      </div>
    </>
  );

  /*
    Whether the auctioneer has stepped out of the waiting room and back into
    the console.

    Local state, not a room message, and that distinction is the whole design.
    Which screen one auctioneer is looking at is nobody else's business: the
    room's `phase` is shared truth that moves every client at once, and using
    it here would mean an auctioneer glancing at the pool dragged ten
    franchises out of their waiting room with them. So `phase` stays "waiting"
    for everyone; only this browser renders something different.

    Reset whenever the phase changes. Each new waiting period should open on
    the waiting room — that is the screen that answers "is everyone here yet",
    and it is the reason the phase exists. The override is a deliberate step
    away from it, not a preference to be remembered.
  */
  const [inControlRoom, setInControlRoom] = useState(false);
  useEffect(() => {
    setInControlRoom(false);
  }, [phase]);

  /*
    The room this tab is in (console/auctionRoom.ts), and what sends it back to
    the Live Bidding entry: a code the server will not serve, or -- for an
    auctioneer creating a room -- a login it turned away. Either way the tab
    leaves the room and the entry says why.

    A room this tab created and has not yet got the chair of is still
    "creating": the first error from it is the login being refused, since a
    room nobody else knows the code to has nothing else to refuse.
  */
  const room = useRoom();
  const [gateNotice, setGateNotice] = useState<string | null>(null);
  const { roomError, queueSeat } = socket;
  useEffect(() => {
    if (!room.chosen || !roomError) return;
    setGateNotice(roomError);
    queueSeat(null);
    leaveRoom();
  }, [room.chosen, roomError, queueSeat]);

  const creating = room.chosen && room.creating && role !== "auctioneer";
  useEffect(() => {
    if (role === "auctioneer" && room.creating) markRoomClaimed();
  }, [role, room.creating]);
  useEffect(() => {
    if (!creating || !error) return;
    setGateNotice(error);
    queueSeat(null);
    leaveRoom();
  }, [creating, error, queueSeat]);
  useEffect(() => {
    if (room.chosen) setGateNotice(null);
  }, [room.chosen]);

  /*
    The auctioneer closed this room to start the next auction under a fresh
    code (auction/ws.py `new_auction`). The auctioneer follows it straight
    in: the new code opens as a new room through the same create path as the
    entry's "Create room", chair and all. Everyone else is taken back to the
    entry, told what happened, with the new code already in "Join a room" --
    joining stays their decision.
  */
  const [nextRoom, setNextRoom] = useState<string | null>(null);
  const { roomClosed } = socket;
  const roomType = socket.state?.room_type;
  useEffect(() => {
    if (!roomClosed) return;
    if (role === "auctioneer" && roomClosed.nextRoom) {
      setNextRoom(null);
      queueSeat({ role: "auctioneer" });
      createRoom(roomType === "delegate" ? "delegate" : "auctioneer", roomClosed.nextRoom);
      return;
    }
    setNextRoom(roomClosed.nextRoom || null);
    // The message names the new code; "Join a room" has it filled in too,
    // for an account that can join.
    setGateNotice(roomClosed.message);
    queueSeat(null);
    leaveRoom();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [roomClosed]);

  /*
    Leaving a finished room goes back to the entry, not to the room's seats.
    The auction is over: its seat picker could only offer a chair in a room
    that will not bid again ("The chair is taken").
  */
  const leaveFinishedRoom = useCallback(() => {
    queueSeat(null);
    leaveRoom();
  }, [queueSeat]);

  /*
    Someone who just clicked "Leave seat" is asking for the seat picker, not for
    whatever screen the room's phase would otherwise dictate.

    `leaveSeat` sets `?seat=pick` before reloading; this reads it back. It is
    deliberately conjoined with `role === null` rather than trusted on its own,
    so the parameter cannot be used to skip past a seat somebody actually
    holds — a stale one left in the address bar after re-claiming a seat simply
    stops applying.
  */
  const leaving =
    role === null && new URLSearchParams(window.location.search).get("seat") === "pick";

  /* ---------------- the way in: create or join a room ---------------- */

  if (!room.chosen) {
    return (
      <>
        {toastLayer}
        <RoomGate socket={socket} notice={gateNotice} nextRoom={nextRoom} />
      </>
    );
  }

  /* ---------------- the report ---------------- */

  // `!leaving` is what makes "Leave seat" work on this screen. Without it the
  // report claims every seatless visitor, including the one who just asked to
  // stop being seated, and the branch below is never reached.
  if (phase === "finished" && !(role === "auctioneer" && inControlRoom) && !leaving) {
    return (
      <>
        <PostAuctionReport
          onLeave={leaveFinishedRoom}
          // Only the auctioneer is offered the next auction, and the room
          // enforces that regardless -- this just avoids showing a franchise a
          // button that would be refused. It closes this room and opens the
          // next one under a fresh code (see the roomClosed effect above).
          onReset={role === "auctioneer" ? socket.startNewAuction : undefined}
          // Same door as the waiting room's, for the same reason. An auctioneer
          // reviewing the report still wants the pool and the ledger, and
          // "finished" is a phase of the room, not a reason to strand the
          // person running it on one screen.
          onEnterControlRoom={
            role === "auctioneer" ? () => setInControlRoom(true) : undefined
          }
          /*
            Only the chair gets the download controls. Franchises read the
            report on screen and are sent their own PDF by the auctioneer —
            the person running the room stays the one who decides what leaves
            it, and a franchise pulling all ten documents is the same
            cross-franchise leak the reports themselves are written to avoid.
          */
          canDownloadReports={role === "auctioneer"}
        />
        {toastLayer}
      </>
    );
  }

  /* ---------------- no seat yet ---------------- */

  if (role === null) {
    return (
      <>
        <SeatPicker engine={engine} local={local} socket={socket} />
        {toastLayer}
      </>
    );
  }

  /* ---------------- auctioneer ---------------- */

  if (role === "auctioneer") {
    // The waiting room is shown to the auctioneer too, so they can watch the
    // franchises arrive — it is the only screen that shows who is actually in.
    //
    // `inControlRoom` is the way back out. Without it this branch was
    // unconditional, and the only other control on that screen is "Leave
    // seat", which drops the chair: an auctioneer who opened the waiting room
    // could reach the pool again only by surrendering their seat and
    // re-claiming it. The waiting room is still what they see first, every
    // time — it is simply no longer a room with one exit.
    if (phase === "waiting" && !inControlRoom) {
      return (
        <>
          <WaitingRoom
            socket={socket}
            onLeave={leaveSeat}
            onEnterControlRoom={() => setInControlRoom(true)}
          />
          {toastLayer}
        </>
      );
    }

    return (
      <>
        <AdminSplitScreen
          engine={engine}
          scout={scout}
          onNotice={notify}
          socket={socket}
          /*
            Supplied only while the room is actually waiting, so the control
            bar grows a "Waiting room" button exactly when there is a waiting
            room to go back to. The door swings both ways or it is still a
            lock-out, just facing the other direction.
          */
          onReturnToWaitingRoom={
            phase === "waiting" ? () => setInControlRoom(false) : undefined
          }
          /*
            And the same door back to the report, so stepping into the console
            after the hammer is not itself a one-way trip. Both of these are the
            same piece of state seen from the other side; which label the
            control bar shows depends only on which screen the override is
            currently hiding.
          */
          onReturnToReport={
            phase === "finished" ? () => setInControlRoom(false) : undefined
          }
        />
        {toastLayer}
      </>
    );
  }

  /* ---------------- franchise ---------------- */

  /*
    Rule 7, the mandatory briefing. A franchise that has not acknowledged the
    room's current rules sees them instead of the waiting room or the block --
    before the auction and, if the host changes the rules between lots, again
    mid-auction. The room refuses bids from an unbriefed franchise regardless;
    this is where it is told why.
  */
  if (socket.state && !socket.briefed) {
    return (
      <>
        <AuctionBriefing socket={socket} onLeave={leaveSeat} />
        {toastLayer}
      </>
    );
  }

  if (phase !== "live") {
    return (
      <>
        <WaitingRoom socket={socket} onLeave={leaveSeat} />
        {toastLayer}
      </>
    );
  }

  return (
    <>
      <SocketBlock socket={socket} engine={engine} onLeave={leaveSeat} />
      {toastLayer}
    </>
  );
}

/**
 * The lobby.
 *
 * One chair and up to twelve seats. The asymmetry is deliberate and visible:
 * there is exactly one auctioneer and they can do things nobody else can, so
 * the chair is the large panel and the franchises are a board beneath it.
 *
 * Seats already taken are shown as taken rather than hidden, because a
 * franchise arriving to find their team greyed out learns something ("someone
 * else is playing Mumbai") that a missing tile does not tell them.
 *
 * Each seat carries a hint of its franchise's colour (console/franchises.ts):
 * a wash from the top, a bar along the top edge, the code in the team colour.
 * A hint, not a fill -- a dozen full-colour tiles would read as a dozen kits.
 *
 * Motion: Framer Motion brings the chair and the seats in and lifts a seat
 * under the pointer; GSAP sweeps one pass of light across the chair on arrival
 * and counts each purse up. Every final value is in the DOM from the first
 * render, so a page that never ticks still reads correctly.
 */
function SeatPicker({
  engine,
  local,
  socket,
}: {
  engine: ReturnType<typeof useSocketEngine>;
  local: ReturnType<typeof useAuctionEngine>;
  socket: ReturnType<typeof useAuctionSocket>;
}) {
  const connecting = socket.status !== "open";
  // The chair is occupied by someone else (this picker only renders for the
  // seatless), so it is shown as taken rather than offering a login the room
  // would refuse.
  const auctioneerPresent = socket.state?.auctioneer_present ?? false;
  const [loginOpen, setLoginOpen] = useState(false);
  // A private room seats its auctioneer by account: the account that created
  // it takes the chair with no password, and the server refuses anyone else.
  // The main room keeps its password login.
  const privateRoom = currentRoom().code !== null;
  const reduced = useReducedMotion();
  const sweepRef = useRef<HTMLSpanElement>(null);

  // One pass of light across the chair as the page arrives.
  useEffect(() => {
    const el = sweepRef.current;
    if (!el || reduced) return;
    const tween = gsap.fromTo(
      el,
      { xPercent: -120 },
      { xPercent: 220, duration: 1.6, ease: "power2.inOut", delay: 0.35 },
    );
    return () => {
      tween.kill();
    };
  }, [reduced]);

  const chairOpen = !connecting && !auctioneerPresent;
  const teams = socket.state?.teams ?? [];
  // Note: `[display:block]` rather than Tailwind's `block` throughout this
  // picker. console.css has a bare `.block` rule (the console's "on the block"
  // panel: padding and a bottom border) that the utility collides with -- it is
  // what drew stray rules under the chair's title and description.

  return (
    <div className="min-h-screen bg-surface bg-dots px-5 py-10 sm:px-8 sm:py-14">
      {/*
        The seat picker assembles on arrival: heading, the room, the auctioneer's
        chair, the franchise board. The board is not itself a stagger child --
        its seats carry their own per-index spring, and nesting the two would
        compound the delays.
      */}
      <motion.div
        className="mx-auto w-full max-w-[1280px]"
        variants={gridVariants}
        initial="initial"
        animate="animate"
      >
        <motion.header
          className="mb-8 flex flex-wrap items-start justify-between gap-4"
          variants={cardVariants}
        >
          <div>
            <span className="font-ui text-[11px] font-semibold uppercase tracking-[0.2em] text-slate-faint">
              Live bidding interface
            </span>
            <h1 className="mt-1.5 font-head text-[34px] font-bold leading-tight text-slate-ink">
              Take your seat
            </h1>
            <p className="mt-1.5 max-w-xl font-ui text-[14px] leading-relaxed text-slate-muted">
              {local.isLoadingRoster
                ? "Loading the player pool…"
                : `${local.players.length} players · ${money(engine.rules.purse)} a franchise · squad cap ${engine.rules.maxSquad}`}
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <ConnectionPill status={socket.status} />
            <ReloadPoolButton
              loading={local.isLoadingRoster}
              onReload={local.reloadRoster}
              className="flex items-center gap-1.5 rounded-lg border border-line bg-surface-card px-3 py-1.5 font-ui text-[10px] font-semibold uppercase tracking-[0.1em] text-slate-body transition-colors hover:border-slate-faint/60 hover:text-slate-ink disabled:cursor-not-allowed disabled:opacity-60"
            />
            <Link
              to="/"
              className="rounded-lg border border-line bg-surface-card px-3 py-1.5 font-ui text-[10px] font-semibold uppercase tracking-[0.1em] text-slate-body transition-colors hover:border-slate-faint/60 hover:text-slate-ink"
            >
              ← AUCTONIQ
            </Link>
          </div>
        </motion.header>

        <RoomBar socket={socket} />

        {/* The chair. */}
        <motion.button
          variants={cardVariants}
          whileHover={chairOpen && !reduced ? { y: -3 } : undefined}
          whileTap={chairOpen && !reduced ? { scale: 0.99 } : undefined}
          type="button"
          disabled={connecting || auctioneerPresent}
          onClick={() => (privateRoom ? socket.claimSeat({ role: "auctioneer" }) : setLoginOpen(true))}
          title={
            auctioneerPresent
              ? "The auctioneer's chair is already taken"
              : privateRoom
                ? "Take the chair of a room your account created"
                : "Auctioneer login"
          }
          className="seat-chair group relative mb-10 grid w-full overflow-hidden rounded-2xl border border-line text-left disabled:cursor-not-allowed md:grid-cols-[minmax(0,1fr)_260px]"
        >
          <span aria-hidden className="seat-chair__rule" />
          <span aria-hidden ref={sweepRef} className="seat-chair__sweep" />

          <span className="relative [display:block] p-7 sm:p-9">
            <span className="flex items-center gap-2.5 font-ui text-[11px] font-semibold uppercase tracking-[0.2em] text-slate-faint">
              <span
                aria-hidden
                className={`h-2 w-2 rounded-full ${auctioneerPresent ? "bg-amber-400" : "bg-emerald-400"}`}
              />
              {auctioneerPresent
                ? "Occupied"
                : privateRoom
                  ? "One seat · the creating account only"
                  : "One seat · password protected"}
            </span>
            <span className="mt-3 [display:block] font-ui text-[clamp(28px,3.4vw,40px)] font-semibold uppercase leading-none tracking-[0.2em] text-slate-ink">
              Auctioneer
            </span>
            <span className="mt-4 [display:block] max-w-xl font-ui text-[15px] leading-relaxed text-slate-muted">
              Split-screen control. Run the lots, read the data, and watch the bidding
              without choosing between them.
            </span>
            <span className="mt-6 flex flex-wrap gap-2.5">
              {["Run the lots", "Read the data", "Watch every paddle"].map((item) => (
                <span
                  key={item}
                  className="rounded-md border border-line px-3 py-1.5 font-ui text-[11.5px] font-medium uppercase tracking-[0.12em] text-slate-body"
                >
                  {item}
                </span>
              ))}
            </span>
            <span className="mt-7 flex items-center gap-2 font-ui text-[13px] font-semibold uppercase tracking-[0.16em] text-slate-ink">
              {auctioneerPresent ? (
                "The chair is taken"
              ) : (
                <>
                  {privateRoom ? "Take the chair" : "Log in to take the chair"}
                  <span className="transition-transform duration-200 group-hover:translate-x-1.5">
                    →
                  </span>
                </>
              )}
            </span>
          </span>

          {/* The emblem: a gavel in a ring. Decorative. */}
          <span
            aria-hidden
            className="relative hidden items-center justify-center border-l border-line md:flex"
          >
            <span className="seat-chair__emblem">
              <Gavel strokeWidth={1.25} className="h-16 w-16" />
            </span>
          </span>
        </motion.button>

        <motion.div className="mb-4 flex items-baseline justify-between" variants={cardVariants}>
          <span className="font-ui text-[13px] font-semibold uppercase tracking-[0.18em] text-slate-muted">
            Franchises
          </span>
          <span className="font-ui text-[11px] uppercase tracking-[0.14em] text-slate-faint">
            bid for one team
          </span>
        </motion.div>

        <div
          className={`grid grid-cols-2 gap-3 sm:grid-cols-3 sm:gap-4 ${
            teams.length > 10 ? "lg:grid-cols-6" : "lg:grid-cols-5"
          }`}
        >
          {teams.map((team, index) => (
            <FranchiseSeat
              key={team.id}
              team={team}
              index={index}
              disabled={connecting || team.connected}
              reduced={!!reduced}
              onClaim={() => socket.claimSeat({ role: "franchise", teamId: team.id })}
            />
          ))}
        </div>
      </motion.div>

      {loginOpen && (
        <AuctioneerLoginModal socket={socket} onClose={() => setLoginOpen(false)} />
      )}
    </div>
  );
}

type SeatTeam = NonNullable<ReturnType<typeof useAuctionSocket>["state"]>["teams"][number];

/** One franchise seat on the board, in a hint of its team's colour. */
function FranchiseSeat({
  team,
  index,
  disabled,
  reduced,
  onClaim,
}: {
  team: SeatTeam;
  index: number;
  disabled: boolean;
  reduced: boolean;
  onClaim: () => void;
}) {
  // Kochi and Pune have no IPL 2026 squad colours; they keep the room's own.
  const colours = franchiseByCode(team.code);
  const primary = colours?.primary ?? team.color;
  const accent = colours?.accent ?? team.color;
  const purseRef = useRef<HTMLSpanElement>(null);

  // The purse counts up once, on arrival. The final figure is already in the
  // DOM; the tween only writes on ticks.
  useEffect(() => {
    const el = purseRef.current;
    if (!el || reduced) return;
    const counter = { v: 0 };
    const tween = gsap.to(counter, {
      v: team.left,
      duration: 1.1,
      delay: 0.25 + index * 0.05,
      ease: "power3.out",
      onUpdate: () => {
        el.textContent = money(counter.v);
      },
      onComplete: () => {
        el.textContent = money(team.left);
      },
    });
    return () => {
      tween.kill();
      el.textContent = money(team.left);
    };
    // Counted once per mount: a purse change after this just renders.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reduced]);

  return (
    <motion.button
      type="button"
      disabled={disabled}
      initial={reduced ? false : { y: 18, scale: 0.97 }}
      animate={{ y: 0, scale: 1 }}
      transition={{ type: "spring", stiffness: 260, damping: 24, delay: reduced ? 0 : 0.15 + index * 0.04 }}
      whileHover={disabled || reduced ? undefined : { y: -5 }}
      whileTap={disabled || reduced ? undefined : { scale: 0.97 }}
      onClick={onClaim}
      title={team.connected ? `${team.name} is already being played` : team.name}
      style={{ ["--team" as string]: primary, ["--team-2" as string]: accent }}
      className={`seat-team group relative flex min-h-[168px] flex-col overflow-hidden rounded-xl border p-5 text-left ${
        team.connected ? "seat-team--taken cursor-not-allowed" : ""
      }`}
    >
      <span aria-hidden className="seat-team__bar" />
      <span className="flex items-center justify-between gap-2">
        <span
          className="font-ui text-[15px] font-bold uppercase tracking-[0.14em]"
          style={{ color: team.connected ? undefined : primary }}
        >
          {team.code}
        </span>
        <span
          aria-hidden
          className="h-2.5 w-2.5 rounded-full"
          style={{
            background: team.connected ? "#64748b" : primary,
            boxShadow: team.connected ? undefined : `0 0 10px ${primary}`,
          }}
        />
      </span>
      <span
        ref={purseRef}
        className="mt-auto [display:block] pt-6 font-num text-[24px] font-bold leading-none tabular-nums text-slate-ink"
      >
        {money(team.left)}
      </span>
      <span className="mt-1 [display:block] font-ui text-[10px] uppercase tracking-[0.12em] text-slate-faint">
        purse
      </span>
      <span className="mt-3 [display:block] border-t border-line pt-3 font-ui text-[11.5px] font-semibold uppercase tracking-[0.14em] text-slate-body">
        {team.connected ? "Taken" : team.name}
      </span>
    </motion.button>
  );
}

const ROOM_BUTTON =
  "rounded-lg border border-line bg-surface-card px-3 py-2 font-ui text-[10px] font-semibold uppercase tracking-[0.1em] text-slate-body transition-colors hover:border-slate-faint/60 hover:text-slate-ink disabled:cursor-not-allowed disabled:opacity-60";

/**
 * Which room this is, and the way out of it.
 *
 * Shown above the seats. Never the room's code: that is on the auctioneer's
 * control panel alone (RoomCodeBadge). Creating and joining rooms happen at the
 * Live Bidding entry (RoomGate), which "Leave room" returns to.
 */
function RoomBar({ socket }: { socket: ReturnType<typeof useAuctionSocket> }) {
  const here = currentRoom();
  const teams = socket.state?.teams.length;

  return (
    <motion.section
      variants={cardVariants}
      className="mb-6 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-line bg-surface-card px-5 py-3.5 shadow-soft"
      aria-label="Auction room"
    >
      <div className="flex min-w-0 flex-wrap items-baseline gap-x-2.5 gap-y-1">
        <span className="font-ui text-[9.5px] font-semibold uppercase tracking-[0.16em] text-slate-faint">
          Auction room
        </span>
        <span className="font-head text-[17px] font-bold leading-none text-slate-ink">
          {here.code ? "Private room" : "Main room"}
        </span>
        {teams ? (
          <span className="font-ui text-[11.5px] text-slate-muted">up to {teams} franchises</span>
        ) : null}
      </div>
      <button
        type="button"
        onClick={() => {
          if (!mayLeaveAuction()) return;
          socket.queueSeat(null);
          leaveRoom();
        }}
        className={ROOM_BUTTON}
      >
        Leave room
      </button>
    </motion.section>
  );
}

/**
 * The auctioneer's login.
 *
 * The chair is the one seat that is password-gated — see
 * `_check_auctioneer_password` in `auction/room.py`. This collects the
 * designation and the password and hands them to `claimSeat`. On success the
 * seat becomes auctioneer and `LiveAuctionInner` swaps this whole picker for the
 * split-screen control panel, so the modal simply disappears; on refusal the
 * room's own message is shown here and the picker stays put for another try.
 *
 * The password is verified server-side and never rendered, logged, or placed in
 * the URL — it lives only in the socket hook's reconnect memory.
 */
function AuctioneerLoginModal({
  socket,
  onClose,
}: {
  socket: ReturnType<typeof useAuctionSocket>;
  onClose: () => void;
}) {
  const [designation, setDesignation] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  // The room answers a rejected login asynchronously on `socket.error`. A child
  // effect runs before the parent's toast effect clears it, so the refusal is
  // captured here and kept in the modal, which stays open for another attempt.
  useEffect(() => {
    if (!socket.error) return;
    setFormError(socket.error);
    setSubmitting(false);
  }, [socket.error]);

  // Escape closes, like the console's other dismissible surfaces.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    setFormError(null);

    if (designation.trim().toUpperCase() !== "AUCTIONEER") {
      setFormError('Enter "AUCTIONEER" as the designation.');
      return;
    }
    if (!password) {
      setFormError("Enter the auctioneer password.");
      return;
    }

    setSubmitting(true);
    // On success the seat flips to auctioneer and this modal unmounts with the
    // whole picker; on failure the effect above brings the refusal back here.
    socket.claimSeat({ role: "auctioneer", password });
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 px-5 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
      aria-label="Auctioneer login"
      onClick={onClose}
    >
      <form
        className="w-full max-w-sm overflow-hidden rounded-xl border border-line bg-surface-card p-6 shadow-soft-lg"
        onClick={(event) => event.stopPropagation()}
        onSubmit={submit}
      >
        <span className="font-ui text-[9.5px] font-semibold uppercase tracking-[0.16em] text-slate-faint">
          Restricted seat
        </span>
        <h2 className="mt-1 font-head text-[22px] font-bold leading-tight text-slate-ink">
          Auctioneer login
        </h2>
        <p className="mt-1.5 font-ui text-[12px] leading-relaxed text-slate-muted">
          The chair runs the room. Enter your designation and the password to take
          control.
        </p>

        <label className="mt-4 block">
          <span className="font-ui text-[10px] font-semibold uppercase tracking-[0.12em] text-slate-body">
            Designation
          </span>
          <input
            autoFocus
            type="text"
            value={designation}
            onChange={(event) => setDesignation(event.target.value)}
            placeholder="AUCTIONEER"
            autoComplete="off"
            className="mt-1 w-full rounded-lg border border-line bg-surface-sunken px-3 py-2 font-ui text-[13px] text-slate-ink outline-none transition-colors focus:border-slate-faint"
          />
        </label>

        <label className="mt-3 block">
          <span className="font-ui text-[10px] font-semibold uppercase tracking-[0.12em] text-slate-body">
            Password
          </span>
          <input
            type="password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            autoComplete="current-password"
            className="mt-1 w-full rounded-lg border border-line bg-surface-sunken px-3 py-2 font-ui text-[13px] text-slate-ink outline-none transition-colors focus:border-slate-faint"
          />
        </label>

        {formError && (
          <p
            role="alert"
            className="mt-3 rounded-lg border border-[#C0453A]/40 bg-[#C0453A]/10 px-3 py-2 font-ui text-[11.5px] leading-relaxed text-[#C0453A]"
          >
            {formError}
          </p>
        )}

        <div className="mt-5 flex items-center justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-line bg-surface-card px-3.5 py-2 font-ui text-[11px] font-semibold uppercase tracking-[0.1em] text-slate-body transition-colors hover:border-slate-faint/60 hover:text-slate-ink"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={submitting}
            className="rounded-lg bg-slate-ink px-4 py-2 font-ui text-[11px] font-semibold uppercase tracking-[0.1em] text-white transition-opacity hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-60"
          >
            {submitting ? "Verifying…" : "Enter control panel"}
          </button>
        </div>
      </form>
    </div>
  );
}

function ConnectionPill({ status }: { status: string }) {
  const tone =
    status === "open" ? "#1E6B47" : status === "closed" ? "#A2382C" : "#8A5A12";
  return (
    <span className="flex items-center gap-1.5 rounded-lg border border-line bg-surface-card px-2.5 py-1.5">
      <span
        aria-hidden
        className={`h-1.5 w-1.5 rounded-full ${status !== "open" ? "animate-pulse" : ""}`}
        style={{ backgroundColor: tone }}
      />
      <span className="font-ui text-[9.5px] uppercase tracking-[0.1em] text-slate-muted">
        {status === "open" ? "room live" : status}
      </span>
    </span>
  );
}

/**
 * AuctionLockGuard.tsx
 * Keeps a bidder in the auction room while the auction runs, on every route.
 *
 * Links, the back button and "Log out" are answered with a warning instead of
 * a page change. Any other way onto another page (a refresh, a typed address, a
 * second tab) leads straight back to the room with the same warning. Closing
 * the tab gets the browser's own "leave site?" prompt, which is as far as a
 * page is allowed to go. See console/auctionLock.ts.
 */
import { useEffect, useRef } from "react";
import { createPortal } from "react-dom";
import { useLocation, useNavigate } from "react-router-dom";

import { useAccount } from "../../console/accountStore";
import {
  dismissLeaveWarning,
  mayLeaveAuction,
  refreshHeld,
  setHeld,
  useAuctionLock,
} from "../../console/auctionLock";
import { currentRoom, DEFAULT_ROOM, enterRoom } from "../../console/auctionRoom";

const ROOM_PATH = "/auction/live";
const isRoomPath = (pathname: string) => /^\/auction(\/live)?\/?$/.test(pathname);

export default function AuctionLockGuard() {
  const { pathname } = useLocation();
  const navigate = useNavigate();
  const { account } = useAccount();
  const { held, warning } = useAuctionLock();
  const accountId = account?.id ?? null;

  // The server's answer, on every page and whenever the account changes.
  useEffect(() => {
    if (accountId === null) setHeld(null);
    else void refreshHeld();
  }, [accountId, pathname]);

  // Anywhere but the room: back to it.
  useEffect(() => {
    if (!held) return;
    const here = currentRoom();
    if (!here.chosen || (here.code ?? DEFAULT_ROOM) !== held.room) enterRoom(held.room);
    if (!isRoomPath(pathname)) {
      navigate(ROOM_PATH, { replace: true });
      mayLeaveAuction();
    }
  }, [held, pathname, navigate]);

  const locked = held !== null && isRoomPath(pathname);
  useEffect(() => {
    if (!locked) return;

    // A second history entry for this same page, so Back lands here rather
    // than unmounting the room and dropping the seat.
    const stay = () => window.history.pushState(window.history.state, "", window.location.href);
    stay();
    const onBack = () => {
      if (!isRoomPath(window.location.pathname)) return; // further back: the effect above returns
      stay();
      mayLeaveAuction();
    };
    // Capture, ahead of React Router's own click handling.
    const onClick = (event: MouseEvent) => {
      const link = (event.target as Element | null)?.closest?.("a[href]") as HTMLAnchorElement | null;
      if (!link || link.hasAttribute("download") || link.target === "_blank") return;
      if (link.origin === window.location.origin && isRoomPath(link.pathname)) return;
      event.preventDefault();
      event.stopPropagation();
      mayLeaveAuction();
    };
    const onUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("popstate", onBack);
    document.addEventListener("click", onClick, true);
    window.addEventListener("beforeunload", onUnload);
    return () => {
      window.removeEventListener("popstate", onBack);
      document.removeEventListener("click", onClick, true);
      window.removeEventListener("beforeunload", onUnload);
    };
  }, [locked]);

  return held && warning ? <LeaveWarning /> : null;
}

function LeaveWarning() {
  const stay = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const before = document.activeElement as HTMLElement | null;
    stay.current?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") dismissLeaveWarning();
      // One control, so focus has nowhere else to go.
      if (event.key === "Tab") event.preventDefault();
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      before?.focus?.();
    };
  }, []);

  return createPortal(
    <div className="fixed inset-0 z-[90] grid place-items-center bg-[#020617]/80 px-4 backdrop-blur-sm">
      <div
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="leave-warning-title"
        aria-describedby="leave-warning-text"
        className="auctiq w-full max-w-[420px] rounded-[14px] border border-auctiq-gold/40 bg-[#0a0f1f] p-6 text-center text-auctiq-text shadow-[0_30px_80px_-20px_rgba(0,0,0,0.85)]"
      >
        <svg viewBox="0 0 24 24" className="mx-auto h-10 w-10 text-auctiq-gold" fill="none" aria-hidden>
          <path
            d="M12 3.5 21.5 20h-19L12 3.5Z M12 10v4.5 M12 17.2v.1"
            stroke="currentColor"
            strokeWidth="1.8"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
        <h2 id="leave-warning-title" className="mt-3 font-auctiq text-[19px] leading-snug">
          The delegate is already in the auction room
        </h2>
        <p id="leave-warning-text" className="mt-2 font-tech text-[13px] leading-relaxed text-auctiq-dim">
          The auction is still running, so you can&rsquo;t leave until it ends. SCOUT is closed to
          delegates until then.
        </p>
        <button
          ref={stay}
          type="button"
          onClick={dismissLeaveWarning}
          className="mt-5 w-full rounded-lg bg-auctiq-gold px-4 py-2.5 font-tech text-[13px] font-semibold text-[#0a0f1f] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-cyan-400"
        >
          Stay in the auction
        </button>
      </div>
    </div>,
    document.body,
  );
}

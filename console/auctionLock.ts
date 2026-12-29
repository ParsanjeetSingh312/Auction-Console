/**
 * auctionLock.ts
 * A bidder stays in the auction room until the auction ends.
 *
 * Two facts, for the whole site. `held` is the running auction this account is
 * bidding in: the live room sets it the moment the auction starts, and the
 * server confirms it on every page (`GET /auction/held`), so a refresh, a typed
 * address or a second tab leads back to the room. `presence` is who this tab is
 * in the room right now, which is how the auctioneer, and only the auctioneer,
 * is offered SCOUT on the Live Bidding pages.
 *
 * The server holds the locks that matter: it refuses SCOUT and every other room
 * to an account that is bidding (api/scout_quota.py, auction/ws.py). A browser
 * cannot be stopped from closing, so this only makes leaving pointless.
 */
import { useSyncExternalStore } from "react";

import { apiUrl } from "./apiBase";

export interface HeldAuction {
  /** The room's code; MAIN for the default room. */
  room: string;
  teamId: number;
}

export type RoomPresence = "auctioneer" | "franchise" | null;

interface LockState {
  held: HeldAuction | null;
  presence: RoomPresence;
  /** The "already in the auction room" warning is on screen. */
  warning: boolean;
}

let state: LockState = { held: null, presence: null, warning: false };
const listeners = new Set<() => void>();

function set(patch: Partial<LockState>): void {
  const next = { ...state, ...patch };
  if (!next.held) next.warning = false;
  if (
    next.presence === state.presence &&
    next.warning === state.warning &&
    next.held?.room === state.held?.room &&
    next.held?.teamId === state.held?.teamId
  ) {
    return;
  }
  state = next;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useAuctionLock(): LockState {
  return useSyncExternalStore(subscribe, () => state, () => state);
}

export function setHeld(held: HeldAuction | null): void {
  set({ held });
}

export function setPresence(presence: RoomPresence): void {
  set({ presence });
}

export function dismissLeaveWarning(): void {
  set({ warning: false });
}

/** True when this account may leave. False, with the warning shown, when it may not. */
export function mayLeaveAuction(): boolean {
  if (!state.held) return true;
  set({ warning: true });
  // The server lets go of an auction its auctioneer has abandoned; if this is
  // one, the answer clears `held` and the warning with it.
  void refreshHeld();
  return false;
}

/** Ask the server which running auction this account is bidding in. */
export async function refreshHeld(): Promise<void> {
  try {
    const response = await fetch(apiUrl("/api/v1/auction/held"));
    if (!response.ok) return;
    const { held } = (await response.json()) as {
      held: { room: string; team_id: number } | null;
    };
    setHeld(held ? { room: held.room, teamId: held.team_id } : null);
  } catch {
    // Unreachable: keep what is known. The server refuses regardless.
  }
}

/**
 * accountStore.ts
 * The signed-in account, for the whole site.
 *
 * The session is an httpOnly cookie the server sets (api/routes_accounts.py):
 * this page can neither read nor forge it, and it rides along on every request
 * and on the auction WebSocket's handshake. What this module holds is only the
 * server's answer to "who am I", fetched once and refreshed on log in and out,
 * so the nav, the account page and Live Bidding all agree without each asking.
 *
 * The role decides what Live Bidding offers, but the server decides what is
 * allowed: hiding a button here is a courtesy, not the lock.
 */
import { useSyncExternalStore } from "react";

import { apiUrl } from "./apiBase";
import { mayLeaveAuction } from "./auctionLock";

export type Role = "auctioneer" | "delegate" | "member";

export interface Account {
  id: number;
  email: string;
  name: string;
  role: Role;
  /** An administrator (granted on the server by email): full access. */
  admin?: boolean;
  created_at: number;
}

/** The tag an account wears. */
export const ROLE_TAG: Record<Role, string> = {
  auctioneer: "AUCTIONEER",
  delegate: "DELEGATE",
  member: "MEMBER",
};

/** The tag an account wears in the header and on its page. */
export function tagFor(account: Account): string {
  return account.admin ? "ADMIN" : ROLE_TAG[account.role];
}

export const ADMIN_BLURB =
  "Administrator: full access. Create and run any auction room, join any room, and use the admin tools.";

/**
 * The kinds of room this account may create (the server decides; this mirrors
 * it): an Auctioneer account auctioneer rooms, a Delegate account delegate
 * rooms it runs itself, an administrator either, a Member neither.
 */
export function roomTypesFor(account: Account | null): ("auctioneer" | "delegate")[] {
  if (!account) return [];
  if (account.admin) return ["auctioneer", "delegate"];
  if (account.role === "auctioneer") return ["auctioneer"];
  if (account.role === "delegate") return ["delegate"];
  return [];
}

/** May this account create auction rooms of any kind? */
export function canCreateRooms(account: Account | null): boolean {
  return roomTypesFor(account).length > 0;
}

/**
 * May this account join a room by code? Delegate and Free accounts to bid
 * (each seat costs a Delegate pass), auctioneers to rejoin their own.
 */
export function canJoinRooms(account: Account | null): boolean {
  return !!account;
}

/** What each role is for, in a line. */
export const ROLE_BLURB: Record<Role, string> = {
  auctioneer:
    "Create auction rooms with gold passes and run them. Generate blue passes for your players. Data room and SCOUT, unlimited.",
  delegate:
    "Bid in an Auctioneer's room, or run a delegate room, with blue passes. AUCTEAM and SCOUT, unlimited.",
  member:
    "The free tier: the data room and 10 SCOUT requests every 2 hours. Bid with a blue pass from your Auctioneer.",
};

/* ------------------------------------------------------------- tiers -- */

/**
 * Who is looking, highest first: ADMIN > AUCTIONEER > DELEGATE > FREE, and a
 * signed-out guest, who sees what the free tier sees.
 */
export type Tier = "admin" | "auctioneer" | "delegate" | "member" | "guest";

export function tierOf(account: Account | null): Tier {
  if (!account) return "guest";
  return account.admin ? "admin" : account.role;
}

export type Feature = "aucteam" | "data" | "scout_unlimited" | "send_passes";

/**
 * The feature matrix. The server holds the locks that matter (AUCTEAM's
 * report, SCOUT's allowance, every pass); this mirrors them so the site
 * shows each tier what it can actually use.
 */
export const ACCESS: Record<Feature, readonly Tier[]> = {
  aucteam: ["admin", "delegate"],
  // Delegates scout through AUCTEAM instead; the data room is not theirs.
  data: ["admin", "auctioneer", "member", "guest"],
  scout_unlimited: ["admin", "auctioneer", "delegate"],
  send_passes: ["admin", "auctioneer"],
};

export function can(account: Account | null, feature: Feature): boolean {
  return ACCESS[feature].includes(tierOf(account));
}

interface State {
  status: "loading" | "ready";
  account: Account | null;
}

let state: State = { status: "loading", account: null };
const listeners = new Set<() => void>();

function set(next: State) {
  state = next;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The server's reason for refusing, as one sentence. */
async function reason(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
    if (Array.isArray(body.detail) && body.detail.length) {
      const first = body.detail[0] as { msg?: string; loc?: unknown[] };
      const field = Array.isArray(first.loc) ? String(first.loc[first.loc.length - 1]) : "";
      const msg = String(first.msg ?? "").replace(/^Value error, /, "");
      if (field === "password" && /at least/.test(msg)) return "Use a password of at least 8 characters.";
      if (field === "name") return msg.startsWith("String should") ? "Enter your name." : msg;
      return msg || "Check the details and try again.";
    }
  } catch {
    // Not JSON; fall through.
  }
  return response.status >= 500 ? "The server could not do that. Try again." : "That did not work. Try again.";
}

async function call(path: string, init?: RequestInit): Promise<Response> {
  return fetch(apiUrl(`/api/v1/accounts${path}`), {
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    ...init,
  });
}

let loading: Promise<void> | null = null;

/** Ask the server who is signed in. Once per page load unless forced. */
export function loadAccount(force = false): Promise<void> {
  if (loading && !force) return loading;
  loading = (async () => {
    try {
      // `/session` rather than `/me`: being signed out is a normal answer here,
      // not a 401 the browser reports as an error on every visit.
      const response = await call("/session");
      set({ status: "ready", account: response.ok ? ((await response.json()).account as Account) : null });
    } catch {
      set({ status: "ready", account: null });
    }
  })();
  return loading;
}

export async function register(details: {
  name: string;
  email: string;
  password: string;
  role: Role;
}): Promise<Account> {
  const response = await call("/register", { method: "POST", body: JSON.stringify(details) });
  if (!response.ok) throw new Error(await reason(response));
  const account = (await response.json()).account as Account;
  set({ status: "ready", account });
  return account;
}

export async function logIn(email: string, password: string): Promise<Account> {
  const response = await call("/login", { method: "POST", body: JSON.stringify({ email, password }) });
  if (!response.ok) throw new Error(await reason(response));
  const account = (await response.json()).account as Account;
  set({ status: "ready", account });
  return account;
}

/** Administrators only: move the account to another email on the admin list. */
export async function changeEmail(newEmail: string, password: string): Promise<Account> {
  const response = await call("/email", {
    method: "POST",
    body: JSON.stringify({ new_email: newEmail, password }),
  });
  if (!response.ok) throw new Error(await reason(response));
  const account = (await response.json()).account as Account;
  set({ status: "ready", account });
  return account;
}

/** False, with the warning shown, for a bidder in a running auction: still logged in. */
export async function logOut(): Promise<boolean> {
  if (!mayLeaveAuction()) return false;
  try {
    await call("/logout", { method: "POST" });
  } finally {
    set({ status: "ready", account: null });
  }
  return true;
}

/** The signed-in account, re-rendering when it changes. Starts the first load. */
export function useAccount(): State {
  if (state.status === "loading" && !loading) void loadAccount();
  return useSyncExternalStore(subscribe, () => state, () => state);
}

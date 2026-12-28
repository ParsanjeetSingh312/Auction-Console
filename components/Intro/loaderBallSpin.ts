/**
 * loaderBallSpin.ts
 * Starts SCOUT's ball in its searching state. Its own file because both the
 * page and the worker need it, and the worker must not import the module that
 * starts the worker.
 */
import { E, type createBall } from "../Scout/scoutBall";

/** SCOUT's "Searching the pool" light programme: two lights chasing the ring. */
const SEARCHING = 1;
/** The spin SCOUT settles at while it thinks. */
const SPIN = 0.9;
const RISE_MS = 700;

/** Grow the ball in and bring it up to speed, as SCOUT does. */
export function startSearching(ball: ReturnType<typeof createBall>, reduced: boolean) {
  ball.P.prog = SEARCHING;
  if (reduced) {
    ball.P.k = 1;
    ball.P.alpha = 1;
    ball.ensure();
    return;
  }
  const t0 = performance.now();
  const rise = () => {
    const e = E.out(Math.min(1, (performance.now() - t0) / RISE_MS));
    ball.P.k = e;
    ball.P.alpha = Math.max(0.01, e);
    ball.P.spin = SPIN * e;
    ball.ensure();
    if (e < 1) requestAnimationFrame(rise);
  };
  rise();
}

/**
 * scoutBall.ts
 * SCOUT's cricket ball: red leather, a stitched seam that spins, a hover over
 * its own shadow and an orbit of stat lights, drawn on a 2D canvas.
 *
 * Moved out of ScoutOrb.tsx, unchanged, so the opening's loading screen shows
 * the very same ball SCOUT shows while it searches. No React, no DOM and no
 * stylesheet in here: the loading screen runs it in a worker, where none of
 * those exist, so the ball keeps turning while the page's own thread is busy
 * building the stadium.
 */
export const CANVAS = 220;
export const BALL_R = 44;

export type Ease = (t: number) => number;
export const clamp01 = (v: number) => (v < 0 ? 0 : v > 1 ? 1 : v);
export const lerp = (a: number, b: number, t: number) => a + (b - a) * t;
const TAU = Math.PI * 2;

function mulberry32(a: number) {
  return function () {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function cubicBezier(x1: number, y1: number, x2: number, y2: number): Ease {
  const cx = 3 * x1, bx = 3 * (x2 - x1) - cx, ax = 1 - cx - bx;
  const cy = 3 * y1, by = 3 * (y2 - y1) - cy, ay = 1 - cy - by;
  const sx = (t: number) => ((ax * t + bx) * t + cx) * t;
  const sy = (t: number) => ((ay * t + by) * t + cy) * t;
  const dx = (t: number) => (3 * ax * t + 2 * bx) * t + cx;
  const solve = (x: number) => {
    let t = x;
    for (let i = 0; i < 8; i++) {
      const e = sx(t) - x;
      if (Math.abs(e) < 1e-6) return t;
      const d = dx(t);
      if (Math.abs(d) < 1e-6) break;
      t -= e / d;
    }
    let lo = 0, hi = 1;
    t = x;
    for (let i = 0; i < 40; i++) {
      const e = sx(t);
      if (Math.abs(e - x) < 1e-6) break;
      if (x > e) lo = t; else hi = t;
      t = (hi - lo) / 2 + lo;
    }
    return t;
  };
  return (x) => (x <= 0 ? 0 : x >= 1 ? 1 : sy(solve(x)));
}

export const E = {
  out: cubicBezier(0.22, 1, 0.36, 1),
  io: cubicBezier(0.65, 0, 0.35, 1),
  in: cubicBezier(0.4, 0, 1, 1),
  fly: cubicBezier(0.5, 0, 0.1, 1),
  grow: cubicBezier(0.3, 0, 0.2, 1),
  vortex: cubicBezier(0.6, 0, 0.2, 1),
  spring: cubicBezier(0.34, 1.4, 0.64, 1),
  card: cubicBezier(0.65, 0, 0.2, 1),
  lin: (t: number) => t,
};

/* ───────────────────────────── cricket ball ───────────────────────────── */
/*
 * Ball-local coordinates: unit sphere. The seam is the great circle in the
 * x = 0 plane, with a stitch row either side of it. It is tilted, spun about
 * the vertical axis and pitched toward the viewer, so the seam sweeps across
 * the face of the ball as it turns.
 */
const SEAM_N = 84;
const SEAM_TILT = 0.5, VIEW_PITCH = 0.32;
const STITCH_X = 0.09;
const SPECKS = (() => {
  const rand = mulberry32(11);
  const out: [number, number, number][] = [];
  for (let i = 0; i < 110; i++) {
    const y = rand() * 2 - 1, a = rand() * TAU, r = Math.sqrt(1 - y * y);
    out.push([Math.cos(a) * r, y, Math.sin(a) * r]);
  }
  return out;
})();
/* The orbit: stat lights on a tilted ring around the ball. */
const ORBIT_N = 54, ORBIT_R = 1.62, ORBIT_TILT = 0.3;

export interface OrbParams {
  k: number; alpha: number; spin: number; rot: number; sweep: number; pop: number;
  vortex: number; gain: number; floor: number; rad: number; prog: number;
}
export const ORB_KEYS = ["k", "alpha", "spin", "sweep", "pop", "vortex", "gain", "floor", "rad"] as const;

const rgba = (r: number, g: number, b: number, a: number) =>
  `rgba(${r | 0},${g | 0},${b | 0},${a <= 0 ? 0 : a >= 1 ? 1 : a.toFixed(3)})`;

export function createBall(
  canvas: HTMLCanvasElement | OffscreenCanvas,
  getSpeed: () => number,
  isReduced: () => boolean,
  /** Backing pixels per CSS pixel. A worker has no window to ask, so it is told. */
  pixelRatio = Math.min(2, (typeof window !== "undefined" && window.devicePixelRatio) || 1),
) {
  const P: OrbParams = { k: 0, alpha: 0, spin: 0, rot: 0, sweep: 0, pop: 1, vortex: 0, gain: 1, floor: 0, rad: 0, prog: 0 };
  const ctx = canvas.getContext("2d") as CanvasRenderingContext2D | OffscreenCanvasRenderingContext2D | null;
  const lit = new Float32Array(ORBIT_N);
  const pw = [1, 0, 0, 0];
  let time = 0, orbitRot = 0, raf = 0, last = 0, dead = false;

  const reset = () => {
    P.k = 0; P.alpha = 0; P.spin = 0; P.rot = 0; P.sweep = 0; P.pop = 1; P.vortex = 0; P.gain = 1; P.floor = 0; P.rad = 0; P.prog = 0;
    lit.fill(0);
    pw[0] = 1; pw[1] = 0; pw[2] = 0; pw[3] = 0;
    time = isReduced() ? 1.2 : 0;
    orbitRot = 0;
  };
  reset();

  if (!ctx) return { P, ensure() {}, reset, destroy() {} };

  const dpr = pixelRatio;
  canvas.width = Math.round(CANVAS * dpr);
  canvas.height = Math.round(CANVAS * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const C0 = CANVAS / 2;
  const cT = Math.cos(SEAM_TILT), sT = Math.sin(SEAM_TILT);
  const cP = Math.cos(VIEW_PITCH), sP = Math.sin(VIEW_PITCH);
  const out = { x: 0, y: 0, z: 0 };
  /** Ball-local point → view space, for the current spin. */
  const xf = (x: number, y: number, z: number, cR: number, sR: number) => {
    const x1 = x * cT - y * sT, y1 = x * sT + y * cT, z1 = z;
    const x2 = x1 * cR + z1 * sR, z2 = -x1 * sR + z1 * cR;
    out.x = x2;
    out.y = y1 * cP - z2 * sP;
    out.z = y1 * sP + z2 * cP;
  };

  const drawSeamRow = (rowX: number, cx: number, cy: number, R: number, cR: number, sR: number, dashed: boolean, col: [number, number, number], width: number, a: number) => {
    const rr = Math.sqrt(1 - rowX * rowX);
    ctx.lineCap = "round";
    let px = 0, py = 0, pz = -1;
    for (let i = 0; i <= SEAM_N; i++) {
      const t = (i / SEAM_N) * TAU;
      xf(rowX, Math.cos(t) * rr, Math.sin(t) * rr, cR, sR);
      const sx = cx + out.x * R, sy = cy - out.y * R, sz = out.z;
      if (i > 0 && sz > 0 && pz > 0 && (!dashed || i % 2 === 0)) {
        ctx.strokeStyle = rgba(col[0], col[1], col[2], a * (0.35 + 0.65 * Math.min(sz, pz)));
        ctx.lineWidth = width * (0.55 + 0.45 * Math.min(sz, pz));
        ctx.beginPath();
        ctx.moveTo(px, py);
        ctx.lineTo(sx, sy);
        ctx.stroke();
      }
      px = sx; py = sy; pz = sz;
    }
  };

  const orbitDot = (j: number, front: boolean, cx: number, cy: number, R: number, ko: number, a: number) => {
    const ang = (j / ORBIT_N) * TAU + orbitRot;
    const ro = ORBIT_R * (0.35 + 0.65 * ko);
    const ox = Math.cos(ang) * ro, oz = Math.sin(ang) * ro;
    const tilt = ORBIT_TILT + Math.sin(time * 0.7) * 0.06;
    const vy = -oz * Math.sin(tilt), vz = oz * Math.cos(tilt);
    if ((vz > 0) !== front) return;
    const depth = (vz / ro + 1) / 2;
    const l = lit[j];
    const g = clamp01(P.sweep * 1.3 - (j / ORBIT_N) * 0.3);
    let al = 0.18 + 0.4 * depth + 0.7 * l * (1 - g) + g * (0.55 + 0.35 * depth);
    al = Math.max(al, P.floor * (0.6 + 0.4 * depth));
    const lg = Math.max(l, g);
    // pale floodlight blue → gold
    const r = lerp(186, 251, lg), gg = lerp(230, 191, lg), b = lerp(253, 36, lg);
    ctx.fillStyle = rgba(r, gg, b, al * a);
    ctx.beginPath();
    ctx.arc(cx + ox * R, cy + vy * R, (1.1 + 1.3 * depth + 1.3 * l) * (1 + P.rad), 0, TAU);
    ctx.fill();
  };

  const draw = (dt: number) => {
    ctx.clearRect(0, 0, CANVAS, CANVAS);
    time += dt;
    P.rot += P.spin * dt * 3.4;
    orbitRot += dt * (0.55 + P.vortex * 4);

    /* light programs, one per thinking label, cross-faded */
    const stepW = dt / 0.35;
    for (let q = 0; q < 4; q++) {
      const d = (q === P.prog ? 1 : 0) - pw[q];
      pw[q] += Math.abs(d) <= stepW ? d : d > 0 ? stepW : -stepW;
    }
    const decay = Math.exp(-dt / 0.45);
    const h0 = (time * 16) % ORBIT_N, h1 = (time * 26) % ORBIT_N;
    const fill = (time * 0.55) % 1;
    for (let j = 0; j < ORBIT_N; j++) {
      let pulse = 0;
      if (pw[0] > 0.001) { // Scouting: one light running the ring
        let dd = Math.abs(j - h0); if (dd > ORBIT_N - dd) dd = ORBIT_N - dd;
        const v = Math.max(0, 1 - dd / 6); pulse = Math.max(pulse, v * v * pw[0]);
      }
      if (pw[1] > 0.001) { // Searching: two lights, opposite, faster
        let d1 = Math.abs(j - h1); if (d1 > ORBIT_N - d1) d1 = ORBIT_N - d1;
        let d2 = Math.abs(j - ((h1 + ORBIT_N / 2) % ORBIT_N)); if (d2 > ORBIT_N - d2) d2 = ORBIT_N - d2;
        const v = Math.max(0, 1 - Math.min(d1, d2) / 4); pulse = Math.max(pulse, v * v * pw[1]);
      }
      if (pw[2] > 0.001) { // Reading the form: a ripple
        const v = Math.pow(Math.sin(time * 3.2 + j * 0.7) * 0.5 + 0.5, 4); pulse = Math.max(pulse, v * pw[2]);
      }
      if (pw[3] > 0.001) { // Building: the ring fills like an over
        const p = j / ORBIT_N, e = fill - p;
        const v = e > 0 ? (e < 0.06 ? 1 : 0.55) : 0; pulse = Math.max(pulse, v * pw[3]);
      }
      lit[j] = Math.max(lit[j] * decay, pulse * P.gain);
    }

    const ek = E.out(clamp01(P.k)) * P.pop;
    if (ek <= 0.001) return;
    const a = P.alpha;
    const bob = isReduced() ? 0 : Math.sin(time * 1.9) * 4.5 * ek;
    const R = BALL_R * ek;
    const cx = C0, cy = C0 - 6 + bob;
    const cR = Math.cos(P.rot + P.vortex * 2), sR = Math.sin(P.rot + P.vortex * 2);
    const ko = clamp01(P.k);

    /* shadow on the turf below: smaller and darker as the ball dips */
    const sh = 1 - bob / 20;
    ctx.fillStyle = rgba(0, 0, 0, 0.42 * a * ek * (0.8 + 0.2 * (1 - sh)));
    ctx.beginPath();
    ctx.ellipse(C0, C0 + BALL_R + 22, R * 0.78 * sh, R * 0.16 * sh, 0, 0, TAU);
    ctx.fill();

    /* floodlight halo, gold once SCOUT has the answer */
    const halo = ctx.createRadialGradient(cx, cy, R * 0.9, cx, cy, R * 1.75);
    halo.addColorStop(0, rgba(lerp(103, 251, P.sweep), lerp(232, 191, P.sweep), lerp(249, 36, P.sweep), (0.16 + 0.22 * P.sweep) * a));
    halo.addColorStop(1, rgba(0, 0, 0, 0));
    ctx.fillStyle = halo;
    ctx.beginPath();
    ctx.arc(cx, cy, R * 1.75, 0, TAU);
    ctx.fill();

    for (let j = 0; j < ORBIT_N; j++) orbitDot(j, false, cx, cy, R, ko, a);

    /* leather */
    const body = ctx.createRadialGradient(cx - R * 0.38, cy - R * 0.42, R * 0.08, cx, cy, R);
    body.addColorStop(0, rgba(255, 128, 110, a));
    body.addColorStop(0.28, rgba(222, 32, 44, a));
    body.addColorStop(0.72, rgba(140, 12, 22, a));
    body.addColorStop(1, rgba(54, 4, 8, a));
    ctx.fillStyle = body;
    ctx.beginPath();
    ctx.arc(cx, cy, R, 0, TAU);
    ctx.fill();

    /* scuffs in the leather, turning with the ball */
    for (const [x, y, z] of SPECKS) {
      xf(x, y, z, cR, sR);
      if (out.z < 0.25) continue;
      ctx.fillStyle = rgba(40, 0, 4, 0.22 * a * out.z);
      ctx.fillRect(cx + out.x * R, cy - out.y * R, 1.2, 1.2);
    }

    /* the seam: cream, turning gold on "Got it" */
    const sc: [number, number, number] = [lerp(246, 252, P.sweep), lerp(230, 200, P.sweep), lerp(204, 60, P.sweep)];
    drawSeamRow(0, cx, cy, R, cR, sR, false, [120, 10, 18], 3.4 * ek, a * 0.8);
    drawSeamRow(-STITCH_X, cx, cy, R, cR, sR, true, sc, 2 * ek, a);
    drawSeamRow(STITCH_X, cx, cy, R, cR, sR, true, sc, 2 * ek, a);

    /* gloss and a floodlight rim */
    const gloss = ctx.createRadialGradient(cx - R * 0.4, cy - R * 0.45, 0, cx - R * 0.4, cy - R * 0.45, R * 0.6);
    gloss.addColorStop(0, rgba(255, 255, 255, 0.42 * a));
    gloss.addColorStop(1, rgba(255, 255, 255, 0));
    ctx.fillStyle = gloss;
    ctx.beginPath();
    ctx.arc(cx, cy, R, 0, TAU);
    ctx.fill();
    ctx.strokeStyle = rgba(lerp(125, 251, P.sweep), lerp(211, 191, P.sweep), lerp(252, 36, P.sweep), (0.45 + 0.4 * P.sweep) * a);
    if (R > 2) {
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.arc(cx, cy, R - 0.6, -0.25 * Math.PI, 0.55 * Math.PI);
      ctx.stroke();
    }

    for (let j = 0; j < ORBIT_N; j++) orbitDot(j, true, cx, cy, R, ko, a);
  };

  const frame = (now: number) => {
    raf = 0;
    if (dead) return;
    const dt = isReduced() ? 0 : Math.max(0, Math.min(0.05, (now - last) / 1000)) * getSpeed();
    last = now;
    draw(dt);
    if (P.alpha > 0.002) raf = requestAnimationFrame(frame);
    else ctx.clearRect(0, 0, CANVAS, CANVAS);
  };

  const ensure = () => {
    if (raf || dead || P.alpha <= 0.002) return;
    last = performance.now();
    raf = requestAnimationFrame(frame);
  };

  const destroy = () => {
    dead = true;
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
  };

  return { P, ensure, reset, destroy };
}

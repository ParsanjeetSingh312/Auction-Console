/**
 * OpeningLoader.tsx
 * The loading screen between "Enter the auction" and the film: SCOUT's
 * searching ball in the middle, a progress bar along the bottom, the way a
 * game loads a level.
 *
 * The bar is real. Each step of the build reports here before it starts (see
 * createIntroStage's `onStep`), so what it names is what is happening.
 *
 * Nothing on it depends on the page's own thread keeping up, because the build
 * it covers is what holds that thread: the ball is drawn in a worker, and the
 * bar and the label move on transforms and opacity, which the compositor runs
 * by itself.
 */
import { useEffect, useRef } from "react";

import { mountLoaderBall } from "./loaderBall";
import "./openingLoader.css";

export interface OpeningLoaderProps {
  /** 0..1. */
  progress: number;
  /** What is being built now. */
  label: string;
  /** Everything is ready: the screen fades out over the film's first frame. */
  leaving: boolean;
  reduced: boolean;
}

export default function OpeningLoader({ progress, label, leaving, reduced }: OpeningLoaderProps) {
  const ball = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!ball.current) return;
    return mountLoaderBall(ball.current, reduced);
  }, [reduced]);

  const percent = Math.round(progress * 100);

  return (
    <div className="opening-loader" data-leaving={leaving || undefined}>
      <div className="opening-loader-ball" ref={ball} aria-hidden />

      <div className="opening-loader-foot">
        <div className="opening-loader-row">
          <span className="opening-loader-label" key={label}>
            {label}
          </span>
          <span className="opening-loader-percent" aria-hidden>
            {percent}%
          </span>
        </div>
        <div
          className="opening-loader-track"
          role="progressbar"
          aria-label="Loading AUCTONIQ"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent}
          aria-valuetext={`${percent}%, ${label}`}
        >
          <span className="opening-loader-fill" style={{ transform: `scaleX(${progress})` }} />
        </div>
      </div>
    </div>
  );
}

/**
 * loaderBall.worker.ts
 * SCOUT's searching ball, drawn off the page's own thread.
 *
 * Building the stadium holds the main thread for hundreds of milliseconds at a
 * time. A ball animated there would freeze on exactly the frames it exists to
 * cover, so it runs here, on a canvas handed over by OpeningLoader.
 */
import { createBall } from "../Scout/scoutBall";
import { startSearching } from "./loaderBallSpin";

interface Start {
  canvas: OffscreenCanvas;
  pixelRatio: number;
  reduced: boolean;
}

self.onmessage = (event: MessageEvent<Start>) => {
  const { canvas, pixelRatio, reduced } = event.data;
  const ball = createBall(canvas, () => 1, () => reduced, pixelRatio);
  startSearching(ball, reduced);
};

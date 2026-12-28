/**
 * loaderBall.ts
 * Puts SCOUT's searching ball on the opening's loading screen: in a worker
 * where the browser allows it, on the page otherwise.
 */
import { CANVAS, createBall } from "../Scout/scoutBall";
import { startSearching } from "./loaderBallSpin";

/**
 * Mount the ball in `host`, filling it. Returns the teardown.
 *
 * The canvas is created here rather than by React because a canvas can be
 * handed to a worker only once, and an effect may run twice on the same node.
 */
export function mountLoaderBall(host: HTMLElement, reduced: boolean): () => void {
  const canvas = document.createElement("canvas");
  canvas.style.cssText = "display:block;width:100%;height:100%";
  host.appendChild(canvas);
  // The drawing is authored at CANVAS px and shown larger, so scale the
  // backing store by both the screen's density and that enlargement.
  const zoom = (host.clientWidth || CANVAS) / CANVAS;
  const pixelRatio = Math.min(3, Math.min(2, window.devicePixelRatio || 1) * zoom);

  if (typeof Worker !== "undefined" && "transferControlToOffscreen" in canvas) {
    try {
      const worker = new Worker(new URL("./loaderBall.worker.ts", import.meta.url), { type: "module" });
      const offscreen = canvas.transferControlToOffscreen();
      worker.postMessage({ canvas: offscreen, pixelRatio, reduced }, [offscreen]);
      return () => {
        worker.terminate();
        canvas.remove();
      };
    } catch (error) {
      console.warn("[OpeningLoader] Worker unavailable, drawing the ball on the page.", error);
      canvas.remove();
      return mountOnPage(host, pixelRatio, reduced);
    }
  }
  canvas.remove();
  return mountOnPage(host, pixelRatio, reduced);
}

function mountOnPage(host: HTMLElement, pixelRatio: number, reduced: boolean): () => void {
  const canvas = document.createElement("canvas");
  canvas.style.cssText = "display:block;width:100%;height:100%";
  host.appendChild(canvas);
  const ball = createBall(canvas, () => 1, () => reduced, pixelRatio);
  startSearching(ball, reduced);
  return () => {
    ball.destroy();
    canvas.remove();
  };
}

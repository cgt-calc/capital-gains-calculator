// Times the frames while the window opens and while it is used, to show where it stutters.
import type { Doing } from "../shell/checks";

const OPENING = 5000;
const AFTER_INPUT = 1000;

/** Reports the time between frames for the opening, and then for each time the user does something. */
export function watchFrames(view: () => Doing, report: (doing: Doing, gaps: number[]) => void): void {
  let doing: Doing = "opening";
  let watching = true;
  let until = performance.now() + OPENING;
  let used = 0;
  let last = 0;
  let gaps: number[] = [];

  /** Reports what was timed so far. The next frames belong to the screen that is open now. */
  function end() {
    if (gaps.length) report(doing, gaps);
    gaps = [];
    doing = view();
  }

  function frame(now: number) {
    // Before the gap is noted, so that a slow change of screen counts towards the new one.
    if (doing !== "opening" && doing !== view()) end();
    if (last) gaps.push(Math.round((now - last) * 100) / 100);
    last = now;
    if (now >= until) {
      end();
      // Something done while the window opened can go on after it.
      until = used + AFTER_INPUT;
      watching = now < until;
    }
    if (watching) requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);

  // shortcut: a delay before the first frame after a key or click is not counted. Add Chromium's
  // event timing if the window feels slow to answer while no frame is late.
  function use() {
    used = performance.now();
    if (doing !== "opening") until = used + AFTER_INPUT;
    if (watching) return;
    watching = true;
    last = 0;
    requestAnimationFrame(frame);
  }
  for (const input of ["pointerdown", "keydown", "wheel", "scroll", "resize"]) {
    addEventListener(input, use, { capture: true, passive: true });
  }
  // A hidden window draws no frames, which is not a stutter.
  document.addEventListener("visibilitychange", () => (last = 0));
}

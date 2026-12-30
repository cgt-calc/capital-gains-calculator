import { mount } from "svelte";
import type { Desktop } from "../shell/preload";
import App from "./App.svelte";
import "@fontsource-variable/source-sans-3";
import "@fontsource-variable/source-serif-4";
import "./theme.css";

declare global {
  interface Window {
    desktop: Desktop;
  }
}

document.documentElement.dataset.platform = window.desktop.platform;
mount(App, { target: document.body });

// Chromium's own mark of the first content on the screen, as a time of day.
new PerformanceObserver((list) => {
  const paint = list.getEntriesByName("first-contentful-paint")[0];
  if (paint) window.desktop.painted(performance.timeOrigin + paint.startTime);
}).observe({ type: "paint", buffered: true });

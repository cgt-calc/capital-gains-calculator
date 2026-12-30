// What the test build measures on a real machine, and the one file that may leave it.
// Nothing here may hold a full path, a user name or the example's figures.
import { randomUUID } from "node:crypto";
import { existsSync, readdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { build, productName } from "../../package.json";

// Milliseconds from the creation of the app's first process, or null when the system does not tell
// when that was.
export interface Start {
  // "first" is the first start of this build on this machine.
  kind: "warm" | "cold" | "first";
  build: string;
  screen: number | null;
  core: number | null;
}

// One play of the motion sample. `hz` is 0 when the system does not tell the screen's rate.
export interface Run {
  core: "idle" | "busy";
  hz: number;
  reduced: boolean;
  gaps: number[];
}

// The frames while the window opened, or while the user did something on one of the screens. `late`
// holds the time before each late frame.
export type Doing = "opening" | "example" | "motion" | "checks";
export interface Use {
  first: boolean;
  doing: Doing;
  hz: number;
  frames: number;
  late: number[];
}

// What happened to the remembered files at one start, and whether the system asked the user before
// each was read. Both are keyed by the file's place.
export interface Reading {
  build: string;
  files: Record<string, string>;
  asked: Record<string, "yes" | "no">;
}

export interface Results {
  format: 1;
  // Tells a start after a restart from any other. It never leaves the machine.
  boot: string;
  // Tells the first start of a build from any other. It never leaves the machine either.
  opened: string;
  starts: Start[];
  animation: Run[];
  uses: Use[];
  readings: Reading[];
  // Keyed by the item's place in HAND_LIST.
  hand: Record<string, { answer: "" | "works" | "does not"; note: string }>;
  words: string;
  verdict: "" | "go on" | "change";
}

export const HAND_LIST = [
  "The three window buttons sit inside the top bar",
  "The top bar lets the desktop's colours through",
  "The menu bar and its shortcuts",
  "Dark mode follows the system",
  "The open window",
  "The save window, and Cancel keeps the old file",
  "A file dragged from Finder shows where it is",
];
export const WORDS_LIMIT = 600;
export const NOTE_LIMIT = 100;

const EMPTY: Results = {
  format: 1,
  boot: "",
  opened: "",
  starts: [],
  animation: [],
  uses: [],
  readings: [],
  hand: {},
  words: "",
  verdict: "",
};

export function loadJson<T>(path: string, empty: T): T {
  return existsSync(path) ? (JSON.parse(readFileSync(path, "utf8")) as T) : structuredClone(empty);
}

/** Replaces the file in one step, so a crash leaves the old one or the new one. */
export function saveJson(path: string, value: unknown): void {
  const partial = `${path}.${randomUUID()}.partial`;
  writeFileSync(partial, JSON.stringify(value, null, 1));
  renameSync(partial, path);
}

/** Reads the results. A file of an earlier build lacks what was added since. */
export const loadResults = (path: string): Results => ({ ...structuredClone(EMPTY), ...loadJson(path, EMPTY) });

const middle = (values: number[]): number => values.toSorted((a, b) => a - b)[values.length >> 1] ?? 0;

export const lateOf = (gaps: number[], hz: number): number[] =>
  gaps.filter((gap) => gap > (1.5 * 1000) / (hz || 60));

/** Passes when the usual gap is the screen's own and at most two frames came late. */
export function judgeRun(run: Run): string {
  const usual = middle(run.gaps);
  const late = lateOf(run.gaps, run.hz).length;
  const figures = `${usual.toFixed(1)} ms at ${run.hz || "an unknown"} Hz, ${late} late of ${run.gaps.length}`;
  if (!run.hz || run.reduced) return `not judged (${run.reduced ? "reduced motion is on" : figures})`;
  const steady = Math.abs(usual - 1000 / run.hz) <= 0.05 * (1000 / run.hz);
  return `${steady && late <= 2 ? "pass" : "missed"} (${figures})`;
}

function judgeStarts(starts: Start[], kind: Start["kind"], screen: number, core: number): string {
  const these = starts.filter((start) => start.kind === kind);
  const timed = these.filter((start) => start.screen !== null && start.core !== null).length;
  // A start with only one of its times does not count towards the five, but can still be too slow.
  const slowest = (part: "screen" | "core") => Math.max(0, ...these.map((start) => start[part] ?? 0));
  const untimed = these.length - timed;
  const figures = `slowest screen ${slowest("screen")} ms, slowest core ${slowest("core")} ms`;
  const missed = slowest("screen") > screen || slowest("core") > core;
  const verdict = missed ? "missed" : timed < 5 ? "incomplete" : "pass";
  return `Start-up, ${kind}: ${timed} of 5, ${verdict} (${figures}${untimed ? `, ${untimed} without a time` : ""})`;
}

/** One line for the opening and for each screen. No limit is agreed for these, so none is judged. */
function describeUses(uses: Use[]): string[] {
  const groups = Object.groupBy(uses, ({ first, doing }) => (first ? `${doing}, first start` : doing));
  return Object.entries(groups).map(([name, these = []]) => {
    const late = these.flatMap((use) => use.late);
    const frames = these.reduce((sum, use) => sum + use.frames, 0);
    // Not Math.max(...late), which fails on a very long list.
    const longest = late.reduce((a, b) => Math.max(a, b), 0);
    return `Frames, ${name}: ${late.length} late of ${frames}${late.length ? `, longest wait ${longest} ms` : ""}`;
  });
}

/** The lines the Checks screen shows and "Copy summary" copies. */
export function summary(results: Results, machine: string): string[] {
  return [
    `cgt-calc test build, ${machine}`,
    ...results.starts
      .filter(({ kind }) => kind === "first")
      .map(({ screen, core }) => `Start-up, first: screen ${screen ?? "?"} ms, core ${core ?? "?"} ms`),
    ...describeUses(results.uses),
    judgeStarts(results.starts, "cold", 1000, 2000),
    judgeStarts(results.starts, "warm", 500, Infinity),
    ...results.animation.map((run, at) => `Animation ${at + 1}, core ${run.core}: ${judgeRun(run)}`),
    ...results.readings.map(({ build, files, asked }, at) => {
      const outcomes = Object.entries(files).map(
        ([place, outcome]) => `${place} ${outcome}, system asked: ${asked[place] ?? "no answer"}`,
      );
      return `Files, start ${at + 1}, build ${build}: ${outcomes.join("; ")}`;
    }),
    ...HAND_LIST.map((item, at) => {
      const { answer, note } = results.hand[at] ?? { answer: "", note: "" };
      return `${item}: ${answer || "no answer"}${note && ` (${note})`}`;
    }),
    `Verdict: ${results.verdict || "no answer"}. ${results.words}`,
  ];
}

// Where macOS itself records something about an app, under the app's own name.
const LIBRARY = [
  "Application Support",
  "Caches",
  "HTTPStorages",
  "Logs",
  "Preferences",
  "Saved Application State",
  "WebKit",
];

/** Names of the files the app keeps, and of the Library entries that carry its name. */
export function keptFiles(folders: Record<string, string>): string[] {
  const own = Object.entries(folders).flatMap(([name, folder]) =>
    readdirSync(folder, { withFileTypes: true }).flatMap((entry) => {
      const shown = `${name}/${entry.name}`;
      return entry.isDirectory()
        ? readdirSync(join(folder, entry.name)).map((inner) => `${shown}/${inner}`)
        : [shown];
    }),
  );
  if (process.platform !== "darwin") return own;
  const library = LIBRARY.flatMap((name) => {
    const folder = join(homedir(), "Library", name);
    if (!existsSync(folder)) return [];
    return readdirSync(folder)
      .filter((entry) => entry.includes(productName) || entry.includes(build.appId))
      .map((entry) => `Library/${name}/${entry}`);
  });
  return [...own, ...library];
}

/** The results file as it leaves the machine. */
export function exported(results: Results, machine: Record<string, string>, kept: string[]): object {
  const { boot: _boot, opened: _opened, ...rest } = results;
  return { ...rest, machine, kept, network: "not measured on this machine" };
}

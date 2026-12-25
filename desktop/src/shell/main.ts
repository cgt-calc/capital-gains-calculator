// The window of the test build, and the Python core it starts beside it.
import { type ChildProcessByStdio, execFileSync, spawn } from "node:child_process";
import { copyFileSync, mkdirSync, statSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, join, sep } from "node:path";
import { createInterface } from "node:readline";
import type { Readable, Writable } from "node:stream";
import { pathToFileURL } from "node:url";
import {
  app,
  BrowserWindow,
  clipboard,
  dialog,
  ipcMain,
  type IpcMainInvokeEvent,
  Menu,
  screen,
  session,
} from "electron";
import { productName } from "../../package.json";
import * as checks from "./checks";
import type { Answer, Checks, Figures } from "./preload";

const mac = process.platform === "darwin";

// The app's own two folders: what it keeps, and what it can fetch or make again.
const [data, cache] = ((): [string, string] => {
  if (mac) {
    const library = join(homedir(), "Library");
    return [join(library, "Application Support", productName), join(library, "Caches", productName)];
  }
  if (process.platform === "win32") {
    const own = join(process.env.LOCALAPPDATA ?? join(homedir(), "AppData", "Local"), productName);
    return [own, join(own, "Cache")];
  }
  return [join(homedir(), ".local", "share", productName), join(homedir(), ".cache", productName)];
})();
const temporary = join(cache, "tmp");
for (const folder of [data, temporary]) mkdirSync(folder, { recursive: true });

// Before anything else: Chromium, the system's libraries and the core would otherwise leave files
// in the home and temporary folders.
for (const name of ["TMPDIR", "TMP", "TEMP", "MAC_CHROMIUM_TMPDIR"]) process.env[name] = temporary;
if (process.platform === "linux") {
  process.env.XDG_CACHE_HOME = cache;
  process.env.XDG_DATA_HOME = join(cache, "share");
}
app.setPath("userData", join(cache, "window"));
app.setPath("sessionData", join(cache, "window"));
// Chromium would otherwise ask the local network for a proxy, which Windows tells it to do. This
// switches off every proxy, even one set in the system's settings, so an app that has to download
// something needs another answer.
app.commandLine.appendSwitch("no-proxy-server");

const resultsFile = join(data, "checks.json");
const filesFile = join(data, "files.json");
const results = checks.loadResults(resultsFile);
const remembered = checks.loadJson<{ format: 1; files: { place: string; path: string }[] }>(filesFile, {
  format: 1,
  files: [],
});

// One measuring pass that ends by itself. With `--again=N` it opens the app again N times.
const checking = app.commandLine.hasSwitch("run-checks");
const again = Number(app.commandLine.getSwitchValue("again"));

// The core: one JSON message a line, each way.
const example = join(process.resourcesPath, "example");
const lookups = { rates: join(cache, "rates.csv"), isins: join(cache, "isins.csv") };
copyFileSync(join(example, "rates.csv"), lookups.rates);
copyFileSync(join(example, "isins.csv"), lookups.isins);
const coreProgram = join(process.resourcesPath, "core", process.platform === "win32" ? "core.exe" : "core");
// Many builds carry the same version, so the age of the core's file tells them apart. The installer
// for Windows keeps no file times, so installing the same build again can count as a new one there.
// A missing core is no reason to stop here: the window then says that the calculation stopped.
const opened = `${app.getVersion()} ${statSync(coreProgram, { throwIfNoEntry: false })?.mtimeMs}`;
const first = results.opened !== opened;
const core: ChildProcessByStdio<Writable, Readable, null> = spawn(coreProgram, {
  stdio: ["pipe", "pipe", "inherit"],
  windowsHide: true,
});
const waiting = new Map<number, { resolve: (result: never) => void; reject: (error: Error) => void }>();
let lastId = 0;
function ask<T>(request: string, values: Record<string, string> = {}): Promise<T> {
  const id = ++lastId;
  return new Promise<T>((resolve, reject) => {
    waiting.set(id, { resolve, reject });
    // Once the core has stopped, only this tells: the stream reports its error a single time.
    core.stdin.write(`${JSON.stringify({ v: 1, id, do: request, with: values })}\n`, (error) => {
      if (error) coreStopped();
    });
  });
}
createInterface({ input: core.stdout }).on("line", (line) => {
  const reply = JSON.parse(line);
  const asked = waiting.get(reply.id);
  waiting.delete(reply.id);
  if ("error" in reply) asked?.reject(new Error(reply.error));
  else asked?.resolve(reply.result as never);
});
function coreStopped(): void {
  for (const { reject } of waiting.values()) reject(new Error("The calculation stopped unexpectedly."));
  waiting.clear();
}
core.on("error", coreStopped).on("exit", coreStopped);
core.stdin.on("error", coreStopped);

function sinceCreation(at: number): number | null {
  const created = process.getCreationTime();
  return created === null ? null : Math.round(at - created);
}
const coreReady = ask("hello").then(() => sinceCreation(Date.now()));

let window: BrowserWindow;
let reading: checks.Reading | undefined;
// The screen asks for this before it reports that it has painted.
let firstFigures: Promise<Figures> | undefined;

const save = (): void => checks.saveJson(resultsFile, results);

const machine = (): Record<string, string> => ({
  system: `${process.platform} ${process.getSystemVersion()}`,
  chip: process.arch,
  model: mac ? sysctl("hw.model") : "",
  build: app.getVersion(),
});

function sysctl(name: string): string {
  return execFileSync("/usr/sbin/sysctl", ["-n", name], { encoding: "utf8" }).trim();
}

function state(): Checks {
  return {
    results,
    files: remembered.files,
    handList: checks.HAND_LIST,
    limits: { words: checks.WORDS_LIMIT, note: checks.NOTE_LIMIT },
    lines: checks.summary(results, Object.values(machine()).filter(Boolean).join(", ")),
    reading,
  };
}

/** Asks where to save until the name ends as the file will, so the path agreed to is the one written. */
async function askWhere(name: string, ending: string): Promise<string | undefined> {
  let defaultPath = join(app.getPath("downloads"), name + ending);
  for (;;) {
    const { canceled, filePath } = await dialog.showSaveDialog(window, {
      defaultPath,
      // Linux asks about replacing a file only when told to; the others always do.
      properties: ["showOverwriteConfirmation", "createDirectory"],
    });
    if (canceled || !filePath) return undefined;
    const chosen = basename(filePath);
    const stem = chosen.toLowerCase().endsWith(ending) ? chosen.slice(0, -ending.length) : chosen;
    if (stem && chosen === stem + ending) return filePath;
    defaultPath = join(dirname(filePath), (stem || chosen) + ending);
  }
}

async function savePdf(): Promise<string> {
  const path = await askWhere("cgt-calc-example", ".pdf");
  if (!path) return "";
  await ask("save-pdf", { path });
  return basename(path);
}

async function saveAs(name: string, ending: string, content: string | Buffer): Promise<string> {
  const path = await askWhere(name, ending);
  if (!path) return "";
  writeFileSync(path, content);
  return basename(path);
}

/** Remembers the file, one for each place, and shows where it is. */
function remember(path: string): Checks {
  const inside = (name: "downloads" | "documents") => path.startsWith(app.getPath(name) + sep);
  const place = inside("downloads") ? "Downloads file" : inside("documents") ? "Documents file" : "Other file";
  remembered.files = [...remembered.files.filter((file) => file.place !== place), { place, path }];
  checks.saveJson(filesFile, remembered);
  return state();
}

async function addFile(): Promise<Checks> {
  const { filePaths } = await dialog.showOpenDialog(window, { properties: ["openFile"] });
  return filePaths[0] ? remember(filePaths[0]) : state();
}

function answer(kind: Answer, value: string, item?: number | string): Checks {
  const yesOrNo = value === "yes" || value === "no";
  if (typeof item === "string") {
    if (kind === "asked" && yesOrNo && reading && Object.hasOwn(reading.files, item)) reading.asked[item] = value;
  } else if (item !== undefined && item in checks.HAND_LIST) {
    const entry = (results.hand[item] ??= { answer: "", note: "" });
    if (kind === "hand" && (value === "works" || value === "does not")) entry.answer = value;
    if (kind === "note") entry.note = value.slice(0, checks.NOTE_LIMIT);
  }
  if (kind === "words") results.words = value.slice(0, checks.WORDS_LIMIT);
  if (kind === "verdict" && (value === "go on" || value === "change")) results.verdict = value;
  save();
  return state();
}

/** Opens the app again, for `passes` measuring passes and then for the user. */
function reopen(passes: number): void {
  app.relaunch({ args: passes > 0 ? ["--run-checks", `--again=${passes - 1}`] : [] });
  app.quit();
}

/** Takes requests from the app's own page only. */
function handle<A extends unknown[]>(name: string, action: (...values: A) => unknown): void {
  ipcMain.handle(name, (event: IpcMainInvokeEvent, ...values: unknown[]) => {
    if (event.senderFrame?.url !== page) throw new Error("Not the app's own page.");
    return action(...(values as A));
  });
}
const pageFile = join(__dirname, "..", "screens", "index.html");
const page = pathToFileURL(pageFile).href;

handle("calculate", () => {
  const figures = ask<Figures>("calculate", { example, ...lookups });
  firstFigures ??= figures;
  return figures;
});
handle("save-pdf", savePdf);
handle("save-picture", async (typeface: string) => {
  const picture = await window.webContents.capturePage();
  return saveAs(`cgt-calc-typeface-${typeface}`, ".png", picture.toPNG());
});
handle("checks", state);
handle("add-file", addFile);
handle("drop-file", (path: string) => (path ? remember(path) : state()));
handle("answer", answer);
const frequency = () => screen.getDisplayMatching(window.getBounds()).displayFrequency;
handle("ran-animation", (run: Omit<checks.Run, "hz">) => {
  results.animation.push({ ...run, hz: frequency() });
  save();
  return state();
});
handle("used", (doing: checks.Doing, gaps: number[]) => {
  const hz = frequency();
  results.uses.push({ first, doing, hz, frames: gaps.length, late: checks.lateOf(gaps, hz) });
  save();
});
handle("reopen", () => reopen(5));
handle("save-results", () => {
  const kept = checks.keptFiles({ data, cache });
  const file = checks.exported(results, machine(), kept);
  return saveAs("cgt-calc-checks", ".json", JSON.stringify(file, null, 1));
});
handle("copy-summary", () => clipboard.writeText(state().lines.join("\n")));

/** Records this start, then reads the remembered files or ends the measuring pass. */
async function afterStart(painted: number): Promise<void> {
  const start = { build: app.getVersion(), screen: sinceCreation(painted), core: await coreReady };
  const boot = mac ? sysctl("kern.bootsessionuuid") : "";
  if (checking) results.starts.push({ kind: "warm", ...start });
  else if (first) results.starts.push({ kind: "first", ...start });
  else if (results.boot && boot !== results.boot) results.starts.push({ kind: "cold", ...start });
  results.boot = boot;
  results.opened = opened;
  if (checking) {
    save();
    // The figures go to whoever started the app, and nowhere else.
    const line = `${JSON.stringify({ pid: process.pid, figures: await firstFigures })}\n`;
    process.stdout.on("error", () => {});
    process.stdout.write(line, () => (app.commandLine.hasSwitch("again") ? reopen(again) : app.quit()));
    return;
  }
  if (remembered.files.length) {
    reading = { build: app.getVersion(), files: {}, asked: {} };
    for (const { place, path } of remembered.files) {
      reading.files[place] = (await ask<{ outcome: string }>("read", { path })).outcome;
    }
    results.readings.push(reading);
  }
  save();
  window.webContents.send("recorded");
}
ipcMain.once("painted", (_event, at: number) => {
  afterStart(at).catch((error: Error) => {
    console.error(error.message);
    if (checking) app.exit(1);
  });
});

function menu(): Menu {
  return Menu.buildFromTemplate([
    ...(mac ? [{ role: "appMenu" as const }] : []),
    {
      label: "File",
      submenu: [
        {
          label: "Save PDF report…",
          accelerator: "CmdOrCtrl+S",
          click: () =>
            void savePdf().catch((error: Error) => dialog.showErrorBox("The report was not saved", error.message)),
        },
        { type: "separator" },
        mac ? { role: "close" } : { role: "quit" },
      ],
    },
    { role: "editMenu" },
    { role: "windowMenu" },
  ]);
}

app.on("window-all-closed", () => app.quit());
app.whenReady().then(async () => {
  // Without this Chromium fetches a spelling dictionary from Google at its first start, even with
  // the spelling check off. It has to come before the first window.
  session.defaultSession.setSpellCheckerLanguages([]);
  session.defaultSession.setSpellCheckerEnabled(false);
  session.defaultSession.setPermissionRequestHandler((_contents, _permission, allow) => allow(false));
  Menu.setApplicationMenu(menu());
  window = new BrowserWindow({
    title: `${productName}: not for users`,
    width: 1000,
    height: 800,
    // The top bar needs this much for its one line.
    minWidth: 760,
    ...(mac && {
      titleBarStyle: "hiddenInset",
      // Centres the 14-point buttons in the top bar, which theme.css makes 44 high.
      trafficLightPosition: { x: 20, y: 15 },
      vibrancy: "under-window",
      backgroundColor: "#00000000",
    }),
    webPreferences: { preload: join(__dirname, "preload.js"), sandbox: true, spellcheck: false },
  });
  window.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  window.webContents.on("will-navigate", (event) => event.preventDefault());
  await window.loadFile(pageFile);
});

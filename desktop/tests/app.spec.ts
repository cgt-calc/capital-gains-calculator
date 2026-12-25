// The packaged app as a user gets it, driven through its own window. APP says where it is installed.
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import {
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { homedir, tmpdir, userInfo } from "node:os";
import { dirname, join, resolve } from "node:path";
import {
  _electron,
  type ElectronApplication,
  expect,
  type Page,
  test as base,
} from "@playwright/test";
import { productName, version } from "../package.json";
import * as checks from "../src/shell/checks";

const program = join(
  process.env.APP ?? "APP is not set",
  { darwin: `Contents/MacOS/${productName}`, win32: `${productName}.exe` }[
    process.platform as string
  ] ?? "start.sh",
);

/** Gives the test a new folder, and removes it once the app has let go of it. */
async function ownFolder(use: (folder: string) => Promise<void>) {
  const folder = mkdtempSync(join(tmpdir(), "cgt-calc-test-"));
  await use(folder);
  rmSync(folder, { recursive: true, maxRetries: 10, retryDelay: 200 });
}

interface Fixtures {
  folder: string;
  // Where the app keeps its files. macOS has no safe way to move them, so there it is unused and
  // playwright.config.ts protects a copy already in use.
  home: string;
  // Makes a file, never in place of another, and removes it at the end.
  make: (path: string) => void;
  open: () => Promise<ElectronApplication>;
  app: ElectronApplication;
  page: Page;
}

const test = base.extend<Fixtures>({
  folder: async ({}, use) => ownFolder(use),
  home: async ({}, use) => ownFolder(use),
  make: async ({}, use) => {
    const made: string[] = [];
    await use((path) => {
      mkdirSync(dirname(path), { recursive: true });
      writeFileSync(path, "made up", { flag: "wx" });
      made.push(path);
    });
    for (const path of made) rmSync(path, { force: true });
  },
  open: async ({ home }, use) => {
    const own: Record<string, string> =
      process.platform === "win32"
        ? { LOCALAPPDATA: home }
        : process.platform === "linux"
          ? { HOME: home, XDG_CONFIG_HOME: join(home, ".config") }
          : {};
    const opened: ElectronApplication[] = [];
    await use(async () => {
      const app = await _electron.launch({
        executablePath: program,
        // Playwright turns Chromium's sandbox off unless told not to.
        chromiumSandbox: true,
        env: { ...(process.env as Record<string, string>), ...own },
      });
      opened.push(app);
      return app;
    });
    for (const app of opened) await app.close();
  },
  app: async ({ open }, use) => use(await open()),
  page: async ({ app }, use) => use(await app.firstWindow()),
});

/** Stands in for the user at the save windows: gives these answers in turn, and "" cancels. */
async function answerSaving(app: ElectronApplication, answers: string[]) {
  await app.evaluate(({ dialog }, answers) => {
    const offered: string[] = [];
    Object.assign(globalThis, { offered });
    dialog.showSaveDialog = (async (_window: unknown, options: Electron.SaveDialogOptions) => {
      offered.push(options.defaultPath ?? "");
      const filePath = answers.shift() ?? "";
      return { canceled: !filePath, filePath };
    }) as typeof dialog.showSaveDialog;
  }, answers);
}

/** The full names the save windows started with. */
const offered = (app: ElectronApplication) =>
  app.evaluate(() => (globalThis as unknown as { offered: string[] }).offered);

test("the example's figures are on the screen", async ({ page }) => {
  await expect(page.getByRole("term")).toHaveText([
    "Number of disposals",
    "Disposal proceeds",
    "Allowable costs",
    "Net gain",
    "Taxable gain",
  ]);
  await expect(page.getByRole("definition")).toHaveText([
    "4",
    "£43,836.90",
    "£18,666.33",
    "£25,170.57",
    "£12,870.57",
  ]);
  await expect(page.getByText("Not for users")).toBeVisible();
});

test("Chromium's sandbox holds the page", async ({ app, page }) => {
  await expect(page.getByRole("definition")).toHaveCount(5);
  const { pid, sandboxed } = await app.evaluate(({ app, BrowserWindow }) => {
    const pid = BrowserWindow.getAllWindows()[0]?.webContents.getOSProcessId();
    return { pid, sandboxed: app.getAppMetrics().find((one) => one.pid === pid)?.sandboxed };
  });
  if (process.platform !== "linux") return expect(sandboxed).toBe(true);
  // Electron does not say on Linux, but the kernel does: a filter on system calls, and a process
  // number of its own in a space where it cannot see the others.
  const status = readFileSync(`/proc/${pid}/status`, "utf8");
  expect(status).toMatch(/^Seccomp:\t2$/m);
  expect(status).toMatch(/^NSpid:\t\d+\t\d+/m);
});

for (const [chosen, there] of [
  ["my.report", "my.report.pdf"],
  ["REPORT.PDF", "REPORT.pdf"],
] as const) {
  test(`${chosen} replaces ${there} only when that is agreed to`, async ({ app, page, folder }) => {
    const old = join(folder, there);
    writeFileSync(old, "an older report");
    const save = page.getByRole("button", { name: "Save PDF report" });

    await answerSaving(app, [join(folder, chosen), "", join(folder, chosen), old]);
    // Asked for directly, as only this ends when a save that should not go on would have ended.
    await expect(page.getByRole("definition")).toHaveCount(5);
    expect(await page.evaluate(() => window.desktop.savePdf())).toBe("");
    // The second window asked for exactly the file that would be written.
    expect((await offered(app)).slice(1)).toEqual([old]);
    expect(readFileSync(old, "utf8")).toBe("an older report");
    expect(readdirSync(folder)).toEqual([there]);

    await save.click();
    await expect(page.getByRole("status").filter({ hasText: `Saved ${there}` })).toBeVisible();
    expect(readdirSync(folder)).toEqual([there]);
    execFileSync("uv", ["run", "--no-sync", "python", join(__dirname, "check_pdf.py"), old]);
  });
}

test("the core itself refuses a name that a report would not get", async ({ app, folder }) => {
  const resources = await app.evaluate(() => process.resourcesPath);
  const core = join(resources, "core", process.platform === "win32" ? "core.exe" : "core");
  const message = { v: 1, id: 1, do: "save-pdf", with: { path: join(folder, "my.report") } };
  const reply = execFileSync(core, { input: `${JSON.stringify(message)}\n`, encoding: "utf8" });
  expect(JSON.parse(reply).error).toContain("must end in .pdf");
});

test("a save after the core has stopped says so", async ({ app, page, folder }) => {
  await expect(page.getByRole("definition")).toHaveCount(5);
  await answerSaving(app, [join(folder, "report.pdf")]);
  await app.evaluate(async () => {
    type Core = import("node:child_process").ChildProcess;
    const handles = (process as unknown as { _getActiveHandles(): Core[] })._getActiveHandles();
    const core = handles.find(({ spawnfile }) => /core(\.exe)?$/.test(spawnfile ?? ""))!;
    await new Promise((stopped) => core.once("close", stopped).kill());
  });
  await page.getByRole("button", { name: "Save PDF report" }).click();
  await expect(page.getByRole("alert")).toContainText("The calculation stopped unexpectedly.");
});

test("only a start with a time counts towards a pass", ({ folder }) => {
  const file = join(folder, "checks.json");
  const line = (kind: "warm" | "cold", times: (number | null)[][]) => {
    const starts = times.map(([screen = null, core = null]) => ({ kind, build: version, screen, core }));
    checks.saveJson(file, { ...checks.loadResults(join(folder, "none")), starts });
    return checks.summary(checks.loadResults(file), "").find((line) => line.includes(kind));
  };
  const judged = (...times: (number | null)[]) =>
    line(
      "warm",
      times.map((time) => [time, time]),
    );
  // The limit for a warm start's screen is 500 ms.
  const slowest = "(slowest screen 500 ms, slowest core 500 ms";
  expect(judged(400, 400, 500, 400, 400)).toBe(`Start-up, warm: 5 of 5, pass ${slowest})`);
  expect(judged(400, 400, 500, 400, null)).toBe(
    `Start-up, warm: 4 of 5, incomplete ${slowest}, 1 without a time)`,
  );
  expect(judged(null, null, null, null, null)).toContain("0 of 5, incomplete");
  expect(judged(501, null)).toContain("1 of 5, missed");

  // Five whole starts within the limits, and one more with only one of its times. That time still
  // shows a miss. The limits for a cold start are 1000 ms and 2000 ms.
  const five = (screen: number, core: number) => Array.from({ length: 5 }, () => [screen, core]);
  expect(line("warm", [...five(400, 450), [501, null]])).toBe(
    "Start-up, warm: 5 of 5, missed (slowest screen 501 ms, slowest core 450 ms, 1 without a time)",
  );
  expect(line("cold", [...five(300, 450), [null, 2001]])).toBe(
    "Start-up, cold: 5 of 5, missed (slowest screen 300 ms, slowest core 2001 ms, 1 without a time)",
  );
  expect(line("cold", [...five(300, 450), [null, 2000]])).toContain("5 of 5, pass");
});

// What the first builds wrote: nothing about frames in use, or about which build was opened.
const start = { build: version, screen: 377, core: 325 };
const older = {
  format: 1,
  boot: "",
  starts: [{ kind: "warm", ...start }],
  animation: [],
  readings: [],
  hand: { 0: { answer: "works", note: "Too wide" } },
  words: "Kept",
  verdict: "change",
};

test("the first start and the frames are told by screen", ({ folder }) => {
  const file = join(folder, "checks.json");
  writeFileSync(file, JSON.stringify(older));
  const results = checks.loadResults(file);
  expect(checks.summary(results, "").filter((line) => /first|Frames/.test(line))).toEqual([]);

  // At 120 Hz a frame comes every 8.33 ms, and counts as late after 12.5 ms.
  expect(checks.lateOf([8.3, 12.5, 12.6, 90], 120)).toEqual([12.6, 90]);
  // Without a rate it is 60 Hz: a frame every 16.67 ms, and late after 25 ms.
  expect(checks.lateOf([25, 25.1], 0)).toEqual([25.1]);
  results.starts.push({ kind: "first", ...start, screen: 2400, core: null });
  const use = { first: false, doing: "motion" as const, hz: 120 };
  results.uses = [
    { ...use, first: true, doing: "opening", frames: 500, late: [12.6, 90] },
    { ...use, frames: 200, late: [] },
    { ...use, frames: 100, late: [30, 20] },
    { ...use, doing: "example", frames: 50, late: [] },
  ];
  expect(checks.summary(results, "").filter((line) => /first|Frames/.test(line))).toEqual([
    "Start-up, first: screen 2400 ms, core ? ms",
    "Frames, opening, first start: 2 late of 500, longest wait 90 ms",
    "Frames, motion: 2 late of 300, longest wait 30 ms",
    "Frames, example: 0 late of 50",
  ]);
  // A first start has no limit, so it is no cold start either, however slow.
  expect(checks.summary(results, "")).toContain(
    "Start-up, cold: 0 of 5, incomplete (slowest screen 0 ms, slowest core 0 ms)",
  );
});

test("a new build adds its first start and a stutter to what an earlier build recorded", async ({
  home,
  open,
}) => {
  test.setTimeout(90_000);
  // On macOS the app uses its real folders, which the tests before this one have used too.
  const ownHome = process.platform !== "darwin";
  if (ownHome) {
    const data = join(home, process.platform === "win32" ? "" : ".local/share", productName);
    mkdirSync(data, { recursive: true });
    writeFileSync(join(data, "checks.json"), JSON.stringify(older));
  }
  const app = await open();
  const page = await app.firstWindow();
  const recorded = async (from: Page) => (await from.evaluate(() => window.desktop.checks())).results;
  /** Waits for the next stretch on this screen, after the first `known`. */
  const ended = async (from: Page, doing: string, known: number) => {
    const found = async () => (await recorded(from)).uses.slice(known).find((use) => use.doing === doing);
    await expect.poll(found, { timeout: 15_000 }).toBeDefined();
    return (await found())!;
  };
  const show = (name: string) => page.getByRole("button", { name, exact: true }).click();

  const before = (await recorded(page)).uses.length;
  const opening = await ended(page, "opening", before);
  await show("Motion");
  // Holds the page up, as a slow piece of code would, until the late frame is drawn. The app times
  // from the first frame after a click, so that one has to come before.
  await page.evaluate(async () => {
    const frame = () => new Promise(requestAnimationFrame);
    await frame();
    const until = performance.now() + 1000;
    while (performance.now() < until);
    await frame();
    await frame();
  });
  await show("Checks");
  const words = page.getByRole("textbox", { name: "What you think of it" });
  await words.pressSequentially(" and typed");
  const motion = await ended(page, "motion", before);
  await ended(page, "checks", before);
  // A frame carries the time it was due, which can be some frames before the page was free again.
  expect(Math.max(0, ...motion.late)).toBeGreaterThan(500);
  // The opening takes five seconds, and what is timed after it starts from nothing.
  expect(motion.frames).toBeLessThan(opening.frames);
  // The screen shows it too, and leaves alone what is being typed.
  await expect(page.getByRole("list", { name: "Summary" })).toContainText("Frames, motion");
  await expect(words).toHaveValue(/ and typed$/);

  const results = await recorded(page);
  if (ownHome) {
    expect(opening.first).toBe(true);
    const { starts, hand, words, verdict } = older;
    expect(results).toMatchObject({ starts: [...starts, { kind: "first" }], hand, words, verdict });
  }
  await app.close();
  const again = await (await open()).firstWindow();
  expect((await ended(again, "opening", (await recorded(again)).uses.length)).first).toBe(false);
  expect((await recorded(again)).starts).toEqual(results.starts);
});

test("the checks run by themselves", async ({ app, page, folder }) => {
  test.setTimeout(90_000);
  const pictures = [join(folder, "source.png"), join(folder, "system.png")];
  await answerSaving(app, [...pictures]);
  // The app would reopen itself out of this test's reach, so this only notes what it asked for.
  await app.evaluate(({ app }) => {
    const { quit } = app;
    app.relaunch = (options) => Object.assign(globalThis, { reopened: options?.args });
    app.quit = () => (app.quit = quit);
  });
  await page.getByRole("button", { name: "Checks", exact: true }).click();
  await page.getByRole("button", { name: "Run checks" }).click();
  await expect
    .poll(() => app.evaluate(() => (globalThis as { reopened?: string[] }).reopened), {
      timeout: 60_000,
    })
    .toEqual(["--run-checks", "--again=4"]);

  const [source, system] = pictures.map((path) => readFileSync(path));
  expect(source?.subarray(1, 4).toString()).toBe("PNG");
  expect(source?.equals(system ?? source)).toBe(false);
  const { results } = await page.evaluate(() => window.desktop.checks());
  const plays = results.animation.slice(-6);
  expect(plays.map(({ core }) => core)).toEqual(["idle", "idle", "idle", "busy", "busy", "busy"]);
  for (const { gaps } of plays) expect(gaps.length).toBeGreaterThan(10);
});

test("remembered files are read at each start, and the results do not say where they are", async ({
  folder,
  home,
  make,
  open,
}) => {
  test.setTimeout(120_000);
  let app = await open();
  let page = await app.firstWindow();
  const show = (name: string) => page.getByRole("button", { name, exact: true }).click();
  const reopen = async () => {
    await app.close();
    app = await open();
    page = await app.firstWindow();
  };

  // macOS may ask before an app reads in these two places, and only a person can answer that. A bare
  // Linux machine has no Documents folder.
  const places = ({ win32: ["downloads", "documents"], linux: ["downloads"] } as const)[
    process.platform as string
  ] ?? [];
  const homes = await app.evaluate(
    ({ app }, places) => places.map((place) => app.getPath(place)),
    places,
  );
  const secretName = `cgt-calc-private-${randomUUID()}`;
  const files = [folder, ...homes].map((place) => join(place, `${secretName}.csv`));
  // The system may ask about one place and not about another.
  const answers = { "Other file": "no", "Downloads file": "yes", "Documents file": "no" };
  const asked = Object.entries(answers).slice(0, files.length);
  files.forEach(make);
  await app.evaluate(({ dialog }, answers) => {
    dialog.showOpenDialog = (async () => ({
      canceled: false,
      filePaths: answers.splice(0, 1),
    })) as typeof dialog.showOpenDialog;
  }, files);
  await show("Checks");
  for (const file of files) {
    await show("Add file…");
    await expect(page.getByText(file)).toBeVisible();
  }

  const newer = process.env.NEWER;
  for (const build of newer ? [version, "0.0.2"] : [version]) {
    await reopen();
    for (const [name, answer] of asked) {
      const file = page.getByRole("group", { name });
      await expect(file).toContainText(`${name}: read`);
      await file.getByRole("button", { name: answer }).click();
    }
    await expect(page.getByRole("group", { name: "Remembered files" })).toBeHidden();
    const { results, lines } = await page.evaluate(() => window.desktop.checks());
    expect(results.readings.at(-1)).toEqual({
      build,
      files: Object.fromEntries(asked.map(([name]) => [name, "read"])),
      asked: Object.fromEntries(asked),
    });
    const told = asked.map(([name, answer]) => `${name} read, system asked: ${answer}`);
    expect(lines.filter((line) => line.startsWith("Files, start")).at(-1)).toContain(told.join("; "));
    if (newer && build === version) {
      await app.close();
      execFileSync(resolve(newer), ["/S"]);
    }
  }

  rmSync(files[0]!);
  await reopen();
  await expect(page.getByText("Other file: not read (ENOENT)")).toBeVisible();

  const saved = join(folder, "results.json");
  await answerSaving(app, [saved]);
  await show("Checks");
  await page.getByRole("textbox", { name: "What you think of it" }).fill("Quick to open");
  await page.getByRole("radio", { name: "Go on" }).check();
  await show("Save results…");
  await expect(page.getByText("Saved results.json")).toBeVisible();
  const text = readFileSync(saved, "utf8");
  const results: checks.Results = JSON.parse(text);
  expect(results).toMatchObject({ words: "Quick to open", verdict: "go on" });
  // The newer build is packed around the same core, and still has a first start of its own.
  if (process.platform !== "darwin") {
    const firsts = results.starts.filter(({ kind }) => kind === "first").map(({ build }) => build);
    expect(firsts).toEqual(newer ? [version, "0.0.2"] : [version]);
  }
  for (const own of ["boot", "opened"]) expect(results).not.toHaveProperty(own);
  const summary = page.getByRole("list", { name: "Summary" }).getByRole("listitem");
  let copied = "";
  // Again if the frames of the last click were added in between.
  await expect(async () => {
    await show("Copy summary");
    await expect(page.getByText("Copied")).toBeVisible();
    copied = await app.evaluate(({ clipboard }) => clipboard.readText());
    expect(copied).toBe((await summary.allInnerTexts()).join("\n"));
  }).toPass();
  for (const secret of [homedir(), home, folder, userInfo().username, secretName, "25,170.57"]) {
    // As JSON writes it, which doubles the backslashes of Windows.
    expect(text + JSON.stringify(copied)).not.toContain(JSON.stringify(secret).slice(1, -1));
  }
});

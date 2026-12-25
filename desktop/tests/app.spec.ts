// The packaged app as a user gets it, driven through its own window. APP says where it is installed.
import { execFileSync } from "node:child_process";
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

const program = join(
  process.env.APP ?? "APP is not set",
  { darwin: `Contents/MacOS/${productName}`, win32: `${productName}.exe` }[
    process.platform as string
  ] ?? "start.sh",
);
// Playwright turns Chromium's sandbox off unless told not to.
const open = () => _electron.launch({ executablePath: program, chromiumSandbox: true });

const test = base.extend<{ app: ElectronApplication; page: Page; folder: string }>({
  app: async ({}, use) => {
    const app = await open();
    await use(app);
    await app.close();
  },
  page: async ({ app }, use) => use(await app.firstWindow()),
  folder: async ({}, use) => use(mkdtempSync(join(tmpdir(), "cgt-calc-test-"))),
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

test("the checks run by themselves",async ({ app, page, folder }) => {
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
  const files = [folder, ...homes].map((home) => join(home, "cgt-calc-private-name.csv"));
  const names = ["Other file", "Downloads file", "Documents file"].slice(0, files.length);
  for (const file of files) {
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(file, "made up");
  }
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
    const outcome = page.getByRole("group", { name: "Remembered files" });
    for (const name of names) await expect(outcome).toContainText(`${name}: read`);
    await show("No");
    await expect(outcome).toBeHidden();
    const { results } = await page.evaluate(() => window.desktop.checks());
    expect(results.readings.at(-1)).toEqual({
      build,
      files: Object.fromEntries(names.map((name) => [name, "read"])),
      asked: "no",
    });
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
  expect(JSON.parse(text)).toMatchObject({ words: "Quick to open", verdict: "go on" });
  const lines = await page.getByRole("list", { name: "Summary" }).getByRole("listitem").allInnerTexts();
  await show("Copy summary");
  await expect(page.getByText("Copied")).toBeVisible();
  const copied = await app.evaluate(({ clipboard }) => clipboard.readText());
  expect(copied).toBe(lines.join("\n"));
  for (const secret of [homedir(), userInfo().username, "cgt-calc-private-name", "25,170.57"]) {
    // As JSON writes it, which doubles the backslashes of Windows.
    expect(text + JSON.stringify(copied)).not.toContain(JSON.stringify(secret).slice(1, -1));
  }
  await app.close();
  for (const file of files.slice(1)) rmSync(file);
});

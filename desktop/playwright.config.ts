import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { defineConfig } from "@playwright/test";
import { productName } from "./package.json";

// On Linux and Windows each test gives the app folders of its own. On macOS the tests use its real
// ones, and would write into the results of a copy already in use. Only the first process looks, as
// the tests make the folder themselves.
const data = join(homedir(), "Library", "Application Support", productName);
if (process.platform === "darwin" && !process.env.CI && !process.env.TEST_WORKER_INDEX && existsSync(data)) {
  throw new Error(`The app has been used on this Mac. Move "${data}" away before you run its tests.`);
}

// One real app at a time: it is timed, and on macOS its folders are shared. A flaky start has to
// show, so no retries.
export default defineConfig({ testDir: "tests", outputDir: "test-results", workers: 1, retries: 0 });

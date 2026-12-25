import { defineConfig } from "@playwright/test";

// One real app at a time: the tests share its two folders. A flaky start has to show, so no retries.
export default defineConfig({ testDir: "tests", outputDir: "test-results", workers: 1, retries: 0 });

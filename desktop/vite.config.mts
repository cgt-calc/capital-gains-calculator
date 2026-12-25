import { svelte } from "@sveltejs/vite-plugin-svelte";
import { defineConfig } from "vite";

// Two builds: `--mode shell` for the program that owns the window, and the screens inside it.
export default defineConfig(({ mode }) =>
  mode === "shell"
    ? {
        build: {
          ssr: true,
          outDir: "dist/shell",
          // A sandboxed preload script can only be CommonJS.
          rolldownOptions: {
            input: ["src/shell/main.ts", "src/shell/preload.ts"],
            output: { format: "cjs", entryFileNames: "[name].js" },
          },
        },
      }
    : {
        root: "src/screens",
        // The page is opened as a file, so its own files need relative addresses.
        base: "./",
        build: { outDir: "../../dist/screens", emptyOutDir: true },
        plugins: [svelte()],
      },
);

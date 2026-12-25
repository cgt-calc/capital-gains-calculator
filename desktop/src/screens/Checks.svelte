<!-- What the test build has to answer on a real computer. -->
<script lang="ts">
  import type { Checks } from "../shell/preload";

  let {
    checks = $bindable(),
    running,
    runChecks,
  }: { checks: Checks; running: boolean; runChecks: () => void } = $props();

  const { desktop } = window;
  let message = $state("");

  /** Keeps the state an action returns, and shows why it failed. */
  async function act(action: Promise<Checks>) {
    try {
      checks = await action;
    } catch (reason) {
      message = (reason as Error).message;
    }
  }

  async function saveResults() {
    try {
      const saved = await desktop.saveResults();
      message = saved ? `Saved ${saved}` : "Nothing was saved";
    } catch (reason) {
      message = (reason as Error).message;
    }
  }

  async function copySummary() {
    await desktop.copySummary();
    message = "Copied";
  }

  function drop(event: DragEvent) {
    event.preventDefault();
    const file = event.dataTransfer?.files[0];
    if (file) act(desktop.dropFile(file));
  }
</script>

<svelte:window ondragover={(event) => event.preventDefault()} ondrop={drop} />

<h1>Checks</h1>
<p class="lead">Use made-up files only, never your own exports.</p>

<section class="step">
  <h2>By itself</h2>
  <p class="body">
    Asks twice where to save a picture of the example: choose a folder and confirm both. Then leave
    the computer alone. The app plays the motion sample six times, then closes and opens five times.
    It is finished when it stays open.
  </p>
  <div class="row"><button class="primary" disabled={running} onclick={runChecks}>Run checks</button></div>
</section>

<section class="step">
  <h2>By hand</h2>
  <ul class="body">
    {#each checks.handList as item, at}
      <li>
        <fieldset>
          <legend>{item}</legend>
          {#each ["works", "does not"] as value}
            <label>
              <input
                type="radio"
                name={`hand-${at}`}
                checked={checks.results.hand[at]?.answer === value}
                onchange={() => act(desktop.answer("hand", value, at))}
              />
              {value === "works" ? "Works" : "Does not"}
            </label>
          {/each}
          <input
            aria-label={`Note: ${item}`}
            placeholder="Note"
            maxlength={checks.limits.note}
            value={checks.results.hand[at]?.note ?? ""}
            onchange={(event) => act(desktop.answer("note", event.currentTarget.value, at))}
          />
        </fieldset>
      </li>
    {/each}
  </ul>
</section>

<section class="step">
  <h2>Remembered files</h2>
  <p class="body">
    Add one example file from Downloads and one from Documents, or drag them here. The app reads both
    each time it opens.
  </p>
  <ul>
    {#each checks.files as { place, path }}<li><b>{place}</b>: <code>{path}</code></li>{/each}
  </ul>
  <div class="row"><button onclick={() => act(desktop.addFile())}>Add file…</button></div>
</section>

<section class="step">
  <h2>How it feels</h2>
  <textarea
    class="body"
    aria-label="What you think of it"
    rows="4"
    maxlength={checks.limits.words}
    value={checks.results.words}
    onchange={(event) => act(desktop.answer("words", event.currentTarget.value))}
  ></textarea>
  <div class="row">
    {#each ["go on", "change"] as value}
      <label>
        <input
          type="radio"
          name="verdict"
          checked={checks.results.verdict === value}
          onchange={() => act(desktop.answer("verdict", value))}
        />
        {value === "go on" ? "Go on" : "Change"}
      </label>
    {/each}
  </div>
</section>

<section class="step">
  <h2>Results</h2>
  <ul class="body" aria-label="Summary">
    {#each checks.lines as line}<li>{line}</li>{/each}
  </ul>
  <p class="muted">
    Nothing is sent by itself. The saved file also holds the time between frames and the names of the
    files this app keeps, but no folder names and no figures.
  </p>
  <div class="row">
    <button class="primary" onclick={saveResults}>Save results…</button>
    <button onclick={copySummary}>Copy summary</button>
    <span role="status">{message}</span>
  </div>
</section>

<style>
  fieldset { display: flex; flex-wrap: wrap; gap: 4px 14px; align-items: center; margin: 0; padding: 9px 0; border: 0; border-top: 1px solid var(--line); }
  legend { float: left; flex: 1 1 100%; padding: 0; }
  fieldset input[aria-label] { flex: 1; min-width: 8rem; }
  input[aria-label], textarea { font: inherit; padding: 5px 9px; border: 1px solid var(--control); border-radius: 8px; background: var(--bg); color: var(--ink); }
  textarea { width: 100%; }
  code { overflow-wrap: anywhere; }
</style>

<!-- Layout E's frame around the made-up example, and the two test screens. -->
<script lang="ts">
  import { tick } from "svelte";
  import type { Checks as State, Figures } from "../shell/preload";
  import Checks from "./Checks.svelte";
  import { watchFrames } from "./frames";
  import Motion from "./Motion.svelte";

  const { desktop } = window;
  const views = { example: "Example", motion: "Motion", checks: "Checks" };

  let view = $state<keyof typeof views>("example");
  let figures = $state<Figures>();
  let checks = $state<State>();
  let error = $state("");
  let saved = $state("");
  let running = $state(false);
  let motion = $state<Motion>();
  // This start's reading, until there is an answer for each file.
  const unanswered = $derived.by(() => {
    const reading = checks?.reading;
    return Object.keys(reading?.files ?? {}).some((place) => !reading?.asked[place]) ? reading : undefined;
  });

  const failed = (reason: Error) => (error = reason.message);
  const loadChecks = () => desktop.checks().then((state) => (checks = state), failed);
  desktop.calculate().then(
    (result) => (figures = result),
    (reason) => {
      failed(reason);
      // No start is recorded then, but the results can still be saved.
      loadChecks();
    },
  );
  desktop.onRecorded(loadChecks);
  watchFrames(
    () => view,
    (doing, gaps) => {
      // Before the start is recorded there is nothing to show yet.
      desktop.used(doing, gaps).then(() => (checks ? loadChecks() : undefined), failed);
    },
  );

  async function savePdf() {
    error = "";
    try {
      saved = await desktop.savePdf();
    } catch (reason) {
      failed(reason as Error);
    }
  }

  const nextPaint = () =>
    new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));

  /** The pictures first, then the motion sample six times, then five real reopenings. */
  async function runChecks() {
    running = true;
    const root = document.documentElement;
    try {
      view = "example";
      await tick();
      for (const typeface of ["source", "system"]) {
        root.dataset.typeface = typeface;
        // The page asks for a typeface's files when it first draws with it.
        await nextPaint();
        await document.fonts.ready;
        await nextPaint();
        await desktop.savePicture(typeface);
      }
      view = "motion";
      await tick();
      for (const core of ["idle", "idle", "idle", "busy", "busy", "busy"] as const) {
        let playing = core === "busy";
        const work = (async () => {
          while (playing) await desktop.calculate();
        })();
        const run = await motion!.play();
        playing = false;
        await work;
        await desktop.ranAnimation({ core, ...run });
      }
      await desktop.reopen();
    } catch (reason) {
      failed(reason as Error);
      running = false;
    }
  }
</script>

<header class="top">
  <b>cgt-calc test build</b>
  <span class="grow">Not for users</span>
  {#if checks && figures}<span role="status">Start recorded</span>{/if}
  {#each Object.entries(views) as [name, title]}
    <button
      aria-current={view === name ? "page" : undefined}
      disabled={running}
      onclick={() => (view = name as typeof view)}>{title}</button
    >
  {/each}
</header>
<main>
  {#if error}<p class="alert" role="alert">{error}</p>{/if}
  {#if unanswered && !running}
    <div class="alert" role="group" aria-label="Remembered files">
      <p>Did the system ask you first, before the app read each file?</p>
      {#each Object.entries(unanswered.files) as [place, outcome]}
        <div class="row" role="group" aria-label={place}>
          <span><b>{place}</b>: {outcome === "read" ? "read" : `not read (${outcome})`}</span>
          {#each ["yes", "no"] as value}
            <button
              aria-pressed={unanswered.asked[place] === value}
              onclick={async () => (checks = await desktop.answer("asked", value, place))}
              >{value === "yes" ? "Yes" : "No"}</button
            >
          {/each}
        </div>
      {/each}
    </div>
  {/if}

  {#if view === "example"}
    <h1>Capital gains for 2020/21</h1>
    <p class="lead">6 April 2020 to 5 April 2021. A made-up example.</p>
    <section class="step"><h2><i>1</i>Your accounts <small>3 accounts</small></h2></section>
    <section class="step"><h2><i>2</i>Sort out <small>Nothing to sort out</small></h2></section>
    <section class="step">
      <h2><i>3</i>Your figures</h2>
      <p class="body hero" aria-live="polite">
        {#if figures}
          The net gain is <b>{figures.gain}</b> from {figures.disposals} disposals.
        {:else if !error}
          Calculating…
        {/if}
      </p>
    </section>
    <section class="step">
      <h2><i>4</i>For your return</h2>
      {#if figures}
        <dl class="body figs">
          <div><dt>Number of disposals</dt><dd>{figures.disposals}</dd></div>
          <div><dt>Disposal proceeds</dt><dd>{figures.proceeds}</dd></div>
          <div><dt>Allowable costs</dt><dd>{figures.costs}</dd></div>
          <div><dt>Net gain</dt><dd>{figures.gain}</dd></div>
          <div><dt>Taxable gain</dt><dd>{figures.taxable}</dd></div>
        </dl>
      {/if}
      <div class="row">
        <button class="primary" disabled={!figures} onclick={savePdf}>Save PDF report…</button>
        {#if saved}<span role="status">Saved {saved}</span>{/if}
      </div>
    </section>
  {:else if view === "motion"}
    <Motion bind:this={motion} />
  {:else if checks}
    <Checks bind:checks {running} {runChecks} />
  {/if}
</main>

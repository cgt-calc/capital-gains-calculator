<!-- The motion sample: one step open at a time, and figures that count to their new values. -->
<script lang="ts">
  import { cubicOut } from "svelte/easing";
  import { prefersReducedMotion, Tween } from "svelte/motion";

  // Other figures than the example's, so that a leak of those cannot be taken for these.
  const before = { gains: 512.4, free: 512.4, taxable: 0 };
  const after = { gains: 19_740.25, free: 12_300, taxable: 7_440.25 };
  const steps = [
    [1, "Your accounts"],
    [2, "Sort out"],
    [3, "Your figures"],
    [4, "For your return"],
  ] as const;

  let open = $state(1);
  let added = $state(false);
  const shown = new Tween(before, {
    easing: cubicOut,
    duration: () => (prefersReducedMotion.current ? 0 : 600),
  });
  const money = (value: number) =>
    value.toLocaleString("en-GB", { style: "currency", currency: "GBP" });

  function show(step: number, withFile: boolean) {
    open = step;
    added = withFile;
    shown.target = withFile ? after : before;
  }

  const wait = (time: number) => new Promise((done) => setTimeout(done, time));

  /** Plays a step change and a figure update, and returns the time between each two frames. */
  export async function play(): Promise<{ gaps: number[]; reduced: boolean }> {
    show(1, false);
    // The last play's movement has to end first.
    await wait(800);
    const gaps: number[] = [];
    setTimeout(() => show(3, false), 300);
    setTimeout(() => show(3, true), 1300);
    await new Promise<void>((done) => {
      const began = performance.now();
      let last = 0;
      requestAnimationFrame(function frame(now) {
        if (last) gaps.push(Math.round((now - last) * 100) / 100);
        last = now;
        if (now - began < 2600) requestAnimationFrame(frame);
        else done();
      });
    });
    return { gaps, reduced: prefersReducedMotion.current };
  }
</script>

<h1>Motion sample</h1>
<p class="lead">Made-up figures. Open a step, or add a file.</p>
{#each steps as [step, title]}
  <section class={["step", { open: open === step }]}>
    <h2>
      <button aria-expanded={open === step} onclick={() => show(step, added)}>
        <i class={{ done: step < open }}>{step < open ? "✓" : step}</i>{title}
      </button>
    </h2>
    <div class="fold">
      <div inert={open !== step}>
        {#if step === 3}
          <p class="hero">You made <b>{money(shown.current.gains)}</b> of gains.</p>
          <div class="meter" aria-hidden="true">
            <i style:flex-grow={shown.current.free}></i>
            <i style:flex-grow={shown.current.taxable}></i>
          </div>
          <p>{money(shown.current.free)} tax-free, {money(shown.current.taxable)} taxable</p>
        {:else}
          <p>This is what step {step} would hold.</p>
        {/if}
        <div class="row">
          <button class="primary" onclick={() => show((step % 4) + 1, added)}>Continue</button>
          <button onclick={() => show(3, !added)}>{added ? "Remove the file" : "Add a file"}</button>
        </div>
      </div>
    </div>
  </section>
{/each}

<style>
  .step { padding: 0; overflow: hidden; transition: box-shadow .3s; }
  .step.open { box-shadow: 0 8px 28px rgb(0 0 0 / .1); }
  h2 button { width: 100%; padding: 14px 22px; border: 0; background: none; font: inherit; text-align: left; }
  h2 i { display: inline-block; }
  h2 i.done { animation: pop .3s cubic-bezier(.3, 1.6, .5, 1); }
  @keyframes pop { from { transform: scale(.55); } }
  /* The height moves between nothing and the content's own without measuring it. */
  .fold { display: grid; grid-template-rows: 0fr; transition: grid-template-rows .3s cubic-bezier(.2, .8, .2, 1); }
  .fold > div { overflow: hidden; min-height: 0; padding: 0 22px; opacity: 0; transition: opacity .2s; }
  .open .fold { grid-template-rows: 1fr; }
  .open .fold > div { opacity: 1; }
  .row { margin-bottom: 20px; }
  .meter { display: flex; gap: 2px; height: 16px; margin: 14px 0 6px; border-radius: 8px; overflow: hidden; }
  .meter i { background: var(--track); }
  .meter i + i { background: var(--bar); }
  /* The still version: every change still shows, but nothing moves. */
  @media (prefers-reduced-motion: reduce) {
    .step, .fold, .fold > div { transition: none; }
    h2 i.done { animation: none; }
  }
</style>

/**
 * WebAudio chime for the native board: plays a short two-note cue when a card
 * enters a needs-action column. Kept free of React and DOM assumptions so a
 * plain `import` in Node stays harmless: every `window` touch is guarded.
 */

const CHIME_PEAK_GAIN = 0.09;
const CHIME_ATTACK_SECONDS = 0.015;
const CHIME_NOTE_SECONDS = 0.2;
const CHIME_TAIL_SECONDS = 0.02;
const CHIME_START_PADDING = 0.01;

/** A rising perfect fourth (A5 → D6), each note 0.2s. */
const CHIME_NOTES: readonly { freq: number; delay: number }[] = [
  { freq: 880, delay: 0 },
  { freq: 1174.66, delay: 0.11 },
];

type AudioContextConstructor = typeof AudioContext;

let sharedContext: AudioContext | null = null;
let detachAudioUnlock: (() => void) | null = null;
/** Set once a real user gesture has let us create/resume the context. */
let audioUnlocked = false;

function audioContextCtor(): AudioContextConstructor | null {
  if (typeof window === "undefined") return null;
  // Safari still ships only the prefixed constructor.
  const scope = window as typeof window & {
    webkitAudioContext?: AudioContextConstructor;
  };
  return scope.AudioContext ?? scope.webkitAudioContext ?? null;
}

/** Whether this runtime exposes a WebAudio implementation at all. */
export function soundSupported(): boolean {
  return audioContextCtor() !== null;
}

function ensureContext(): AudioContext | null {
  if (sharedContext) return sharedContext;
  const Ctor = audioContextCtor();
  if (!Ctor) return null;
  try {
    sharedContext = new Ctor();
  } catch {
    // Autoplay policies or exhausted contexts: stay silent.
    sharedContext = null;
  }
  return sharedContext;
}

/** Create and/or resume the shared context. Safe to call on every gesture. */
export function unlockAudio(): void {
  try {
    const ctx = ensureContext();
    if (ctx) audioUnlocked = true;
    if (ctx && ctx.state === "suspended") {
      void ctx.resume().catch(() => {});
    }
  } catch {
    // Audio is best-effort; never break the board over it.
  }
}

/**
 * Unlock audio on the first real user gesture: a pointerdown, keydown,
 * touchstart or click (assistive technology and programmatic activation may
 * dispatch only a click). Listeners use the capture phase so the context is
 * ready before any card interaction handler runs, and detach themselves after
 * firing. Idempotent: repeat calls share one listener set, and the returned
 * cleanup is safe even when no gesture ever happens.
 */
export function installAudioUnlock(): () => void {
  if (typeof window === "undefined") return () => {};
  if (!detachAudioUnlock) {
    const target = window;

    function detach(): void {
      target.removeEventListener("pointerdown", onGesture, true);
      target.removeEventListener("keydown", onGesture, true);
      target.removeEventListener("touchstart", onGesture, true);
      target.removeEventListener("click", onGesture, true);
      if (detachAudioUnlock === detach) detachAudioUnlock = null;
    }

    function onGesture(): void {
      unlockAudio();
      detach();
    }

    target.addEventListener("pointerdown", onGesture, true);
    target.addEventListener("keydown", onGesture, true);
    target.addEventListener("touchstart", onGesture, true);
    target.addEventListener("click", onGesture, true);
    detachAudioUnlock = detach;
  }
  return () => {
    detachAudioUnlock?.();
  };
}

function scheduleNote(ctx: AudioContext, freq: number, startAt: number): void {
  const osc = ctx.createOscillator();
  const gain = ctx.createGain();
  osc.type = "sine";
  osc.frequency.setValueAtTime(freq, startAt);
  // Exponential ramps need a strictly positive start value.
  gain.gain.setValueAtTime(0.0001, startAt);
  gain.gain.exponentialRampToValueAtTime(
    CHIME_PEAK_GAIN,
    startAt + CHIME_ATTACK_SECONDS,
  );
  gain.gain.exponentialRampToValueAtTime(0.0001, startAt + CHIME_NOTE_SECONDS);
  osc.connect(gain);
  gain.connect(ctx.destination);
  osc.start(startAt);
  osc.stop(startAt + CHIME_NOTE_SECONDS + CHIME_TAIL_SECONDS);
  osc.onended = () => {
    osc.disconnect();
    gain.disconnect();
  };
}

function playTones(ctx: AudioContext): void {
  const start = ctx.currentTime + CHIME_START_PADDING;
  for (const note of CHIME_NOTES) {
    scheduleNote(ctx, note.freq, start + note.delay);
  }
}

/**
 * Play the needs-action chime. Best-effort: an unsupported runtime, a closed
 * context, or a browser that has not seen a gesture yet all stay silent.
 *
 * Pre-gesture arrivals are dropped rather than queued: a suspended context
 * resumed before user activation would keep `resume()` pending and burst every
 * queued cue at once on the first click or keypress.
 *
 * A suspended context after unlock is resumed first and only plays on a
 * successful resume; scheduling into a frozen context would queue the cue and
 * fire it later on an unrelated gesture.
 */
export function playNeedActionChime(): void {
  try {
    if (!audioUnlocked) return;
    const ctx = ensureContext();
    if (!ctx) return;
    if (ctx.state === "suspended") {
      void ctx
        .resume()
        .then(() => playTones(ctx))
        .catch(() => {});
      return;
    }
    playTones(ctx);
  } catch {
    // Never let audio break the board.
  }
}

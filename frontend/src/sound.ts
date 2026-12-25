/** Plays short sounds in the browser: previews of the sounds of a display and generated clips. */

let context: AudioContext | null = null;
let stopCurrent: (() => void) | null = null;

/** Call right in the click handler: browsers only allow sound that starts with a click. */
export const unlockSound = (): void => {
  context ??= new AudioContext();
  if (context.state !== "running") context.resume().catch(() => undefined);
};

/** Stop the sound that plays now; its `playSound` resolves. */
export const stopSound = (): void => stopCurrent?.();

/** Play base64 audio in place of the current one; resolves when it ended or was stopped. */
export const playSound = async (data: string): Promise<void> => {
  unlockSound();
  const ctx = context!;
  stopSound();
  let stopped = false;
  let finish: () => void = () => {
    stopped = true;
  };
  const stop = (): void => finish();
  stopCurrent = stop;
  try {
    const bytes = Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
    let buffer: AudioBuffer;
    try {
      buffer = await ctx.decodeAudioData(bytes.buffer);
    } catch {
      throw new Error("This browser cannot play the format of this sound");
    }
    if (stopped) return;
    await new Promise<void>((resolve) => {
      const node = ctx.createBufferSource();
      node.buffer = buffer;
      node.connect(ctx.destination);
      node.onended = () => resolve();
      finish = () => {
        node.stop();
        resolve();
      };
      node.start();
    });
  } finally {
    if (stopCurrent === stop) stopCurrent = null;
  }
};

/** What a component plays: `toggle` starts a sound or stops it when it already plays. */
export class SoundToggle {
  /** Id of the sound that loads or plays, "" for none. */
  playing = "";
  private _run = 0;

  constructor(private _changed: () => void) {}

  private _set(id: string): void {
    this.playing = id;
    this._changed();
  }

  stop(): void {
    this._run++;
    if (!this.playing) return;
    stopSound();
    this._set("");
  }

  async toggle(id: string, load: () => string | Promise<string>): Promise<void> {
    const same = this.playing === id;
    this.stop();
    if (same) return;
    unlockSound();
    const run = this._run;
    this._set(id);
    try {
      const data = await load();
      if (run === this._run) await playSound(data);
    } finally {
      if (run === this._run) this._set("");
    }
  }
}

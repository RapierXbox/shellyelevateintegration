import { LitElement, css, html, nothing } from "lit";
import { mdiPlay, mdiStop } from "@mdi/js";
import {
  type DeviceSummary,
  ElevateApi,
  type SpeechDefaults,
  type SpeechKind,
  type SpeechSet,
  deviceName,
  errorMessage,
} from "../api";
import { type HaFormSchema, type ValueChangedEvent, onDialogClosed } from "../ha";
import { SoundToggle } from "../sound";
import { dialogStyles, sharedStyles } from "../styles";
import { define, plural, toast, toastError } from "../ui";

interface SpeechForm {
  engine_id?: string;
  language?: string;
  voice?: string;
  phrases?: string;
}

const LABELS: Record<string, string> = {
  engine_id: "Text-to-speech",
  language: "Language",
  voice: "Voice",
  phrases: "Phrases, one per line",
};

const short = (language: string | undefined): string => (language ?? "").toLowerCase().split(/[-_]/)[0];

const linesOf = (text: string | undefined): string[] => [
  ...new Set((text ?? "").split("\n").map((l) => l.trim()).filter(Boolean)),
];

/**
 * Generates a set of spoken thinking sounds ("ähmm", "one second") or a wake sound ("yes?") with a Home
 * Assistant voice. The clips can be played before the chosen ones go to the displays. Call
 * `show(entryIds, kind)`; the first display sets the voice it starts with. Fires `generated`.
 */
export class SeSpeechDialog extends LitElement {
  static properties = {
    api: { attribute: false },
    devices: { attribute: false },
    _open: { state: true },
    _targets: { state: true },
    _defaults: { state: true },
    _languages: { state: true },
    _data: { state: true },
    _busy: { state: true },
    _error: { state: true },
    _kind: { state: true },
    _set: { state: true },
    _chosen: { state: true },
  };

  declare api: ElevateApi;
  declare devices: DeviceSummary[];
  declare _open: boolean;
  declare _targets: string[];
  declare _defaults: SpeechDefaults | null;
  declare _languages: string[];
  declare _data: SpeechForm;
  declare _busy: boolean;
  declare _error: string;
  declare _kind: SpeechKind;
  /** The generated clips, null while the phrases are edited. */
  declare _set: SpeechSet | null;
  declare _chosen: Set<number>;
  private _sound = new SoundToggle(() => this.requestUpdate());

  constructor() {
    super();
    this._kind = "thinking";
    this._set = null;
    this._chosen = new Set();
    this.devices = [];
    this._open = false;
    this._targets = [];
    this._defaults = null;
    this._languages = [];
    this._data = {};
    this._busy = false;
    this._error = "";
  }

  disconnectedCallback(): void {
    super.disconnectedCallback();
    this._sound.stop();
  }

  private _close = (): void => {
    this._sound.stop();
    this._open = false;
  };

  async show(entryIds: string[], kind: SpeechKind = "thinking"): Promise<void> {
    this._targets = entryIds;
    this._kind = kind;
    this._set = null;
    this._chosen = new Set();
    this._defaults = null;
    this._languages = [];
    this._data = {};
    this._error = "";
    this._busy = false;
    this._open = true;
    try {
      const defaults = await this.api.speechDefaults(entryIds[0]);
      this._data = {
        engine_id: defaults.engine_id ?? undefined,
        language: defaults.language,
        voice: defaults.voice ?? undefined,
        phrases: this._phrasesFor(defaults, defaults.language).join("\n"),
      };
      this._defaults = defaults;
      if (defaults.engine_id) await this._loadLanguages(defaults.engine_id);
    } catch (err) {
      this._error = errorMessage(err);
    }
  }

  private _phrasesFor(defaults: SpeechDefaults, language: string | undefined): string[] {
    const phrases = this._kind === "wake" ? defaults.wake_phrases : defaults.phrases;
    return phrases[short(language)] ?? phrases.en ?? [];
  }

  /** Languages of the engine; one it does not speak is replaced by the closest it does. */
  private async _loadLanguages(engineId: string): Promise<void> {
    try {
      const languages = await this.api.ttsLanguages(engineId);
      if (this._data.engine_id !== engineId) return;
      this._languages = languages;
      const current = this._data.language;
      if (!languages.length || (current && languages.includes(current))) return;
      this._setLanguage(
        languages.find((l) => short(l) === short(current)) ?? languages.find((l) => short(l) === "en") ?? languages[0],
      );
    } catch (err) {
      this._error = errorMessage(err);
    }
  }

  /** Another language brings its own phrases unless the user changed them. */
  private _setLanguage(language: string | undefined): void {
    const data = { ...this._data, language };
    if (this._defaults) {
      const untouched = this._data.phrases === this._phrasesFor(this._defaults, this._data.language).join("\n");
      if (untouched) data.phrases = this._phrasesFor(this._defaults, language).join("\n");
    }
    if (language !== this._data.language) data.voice = undefined;
    this._data = data;
  }

  private _changed(e: ValueChangedEvent<SpeechForm>): void {
    e.stopPropagation();
    const next = e.detail.value;
    const before = this._data;
    this._error = "";
    if (next.engine_id !== before.engine_id) {
      this._languages = [];
      this._data = { ...before, engine_id: next.engine_id, voice: undefined };
      if (next.engine_id) this._loadLanguages(next.engine_id);
    } else if (next.language !== before.language) {
      this._setLanguage(next.language);
    } else {
      this._data = { ...before, voice: next.voice, phrases: next.phrases };
    }
  }

  private async _generate(): Promise<void> {
    const { engine_id, language, voice } = this._data;
    if (!engine_id) return;
    this._busy = true;
    this._error = "";
    try {
      const set = await this.api.speechGenerate({
        engine_id,
        language: language ?? null,
        voice: voice ?? null,
        phrases: linesOf(this._data.phrases),
      });
      this._chosen = new Set(this._kind === "wake" ? [0] : set.clips.keys());
      this._set = set;
    } catch (err) {
      this._error = errorMessage(err);
    } finally {
      this._busy = false;
    }
  }

  private async _save(): Promise<void> {
    const set = this._set;
    if (!set) return;
    this._sound.stop();
    this._busy = true;
    this._error = "";
    try {
      const result = await this.api.speechSave({
        entry_ids: this._targets,
        kind: this._kind,
        set_id: set.set_id,
        clips: [...this._chosen],
      });
      const errors = Object.entries(result.results)
        .filter(([, r]) => !r.ok)
        .map(([id, r]) => `${deviceName(this.devices, id)}: ${r.error ?? "failed"}`);
      if (errors.length === this._targets.length) {
        this._error = errors.join("\n");
        return;
      }
      const details = [
        ...errors,
        ...(result.skipped ? [`${plural(result.skipped, "clip")} left out, the file would be too large`] : []),
      ];
      const what = this._kind === "wake" ? "Wake sound" : plural(result.count, "clip");
      const done = this._targets.length - errors.length;
      toast(this, `${what} on ${plural(done, "display")}`, details.length ? "warning" : "success", details);
      this._open = false;
      this.dispatchEvent(new CustomEvent<SpeechKind>("generated", { detail: this._kind }));
    } catch (err) {
      this._error = errorMessage(err);
    } finally {
      this._busy = false;
    }
  }

  private _back = (): void => {
    this._sound.stop();
    this._error = "";
    this._set = null;
  };

  private _choose(index: number, on: boolean): void {
    const chosen = new Set(this._kind === "wake" ? [] : this._chosen);
    if (on) chosen.add(index);
    else chosen.delete(index);
    this._chosen = chosen;
  }

  private _play(index: number, data: string): void {
    this._sound.toggle(String(index), () => data).catch((err) => toastError(this, "", err));
  }

  private _schema(): HaFormSchema[] {
    const { engine_id, language } = this._data;
    return [
      { name: "engine_id", required: true, selector: { tts: {} } },
      ...(this._languages.length
        ? [{ name: "language", required: true, selector: { language: { languages: this._languages } } }]
        : []),
      ...(engine_id && language ? [{ name: "voice", selector: { tts_voice: { engineId: engine_id, language } } }] : []),
      { name: "phrases", required: true, selector: { text: { multiline: true } } },
    ];
  }

  private _renderForm() {
    const max = this._defaults?.max_phrases ?? 30;
    const many = this._targets.length > 1;
    return html`<p class="dialog-text">
        ${this._kind === "wake"
          ? `${many ? "The displays say" : "The display says"} this when the wake word was heard and ${many ? "listen" : "listens"} after it. Listen to the phrases and pick one in the next step.`
          : `While ${many ? "the displays think, they say" : "the display thinks, it says"} one of these at random. Listen to the clips in the next step.`}
      </p>
      <ha-form
        .hass=${this.api.hass}
        .data=${this._data}
        .schema=${this._schema()}
        .disabled=${this._busy}
        .computeLabel=${(s: HaFormSchema) => LABELS[s.name] ?? s.name}
        @value-changed=${this._changed}
      ></ha-form>
      ${linesOf(this._data.phrases).length > max
        ? html`<ha-alert alert-type="warning">At most ${max} phrases.</ha-alert>`
        : nothing}`;
  }

  private _renderClips(set: SpeechSet) {
    const wake = this._kind === "wake";
    return html`<p class="dialog-text">
        ${wake ? "Pick the sound to use. It replaces the one from before." : "Untick the clips that sound wrong. The set replaces the one from before."}
      </p>
      ${set.failed.length
        ? html`<ha-alert alert-type="warning">The voice could not say: ${set.failed.join(", ")}</ha-alert>`
        : nothing}
      <div class="clips">
        ${set.clips.map((clip, i) => {
          const playing = this._sound.playing === String(i);
          return html`<div class="clip">
            <label>
              <input
                type=${wake ? "radio" : "checkbox"}
                name="clip"
                .checked=${this._chosen.has(i)}
                ?disabled=${this._busy}
                @change=${(e: Event) => this._choose(i, (e.target as HTMLInputElement).checked)}
              />
              <span>${clip.name}</span>
            </label>
            <ha-icon-button
              .path=${playing ? mdiStop : mdiPlay}
              .label=${`${playing ? "Stop" : "Play"} ${clip.name}`}
              @click=${() => this._play(i, clip.data_b64)}
            ></ha-icon-button>
          </div>`;
        })}
      </div>`;
  }

  render() {
    const count = linesOf(this._data.phrases).length;
    const max = this._defaults?.max_phrases ?? 30;
    const set = this._set;
    return html`
      <ha-dialog
        .open=${this._open}
        width="medium"
        .headerTitle=${this._kind === "wake" ? "Generate a wake sound" : "Generate a set of thinking sounds"}
        .preventScrimClose=${this._busy}
        @closed=${onDialogClosed(this._close)}
      >
        <div class="stack">
          ${this._error ? html`<ha-alert alert-type="error"><span class="pre">${this._error}</span></ha-alert>` : nothing}
          ${set
            ? this._renderClips(set)
            : this._defaults
              ? this._renderForm()
              : this._error
                ? nothing
                : html`<div class="loading"><ha-spinner></ha-spinner></div>`}
        </div>
        <ha-dialog-footer slot="footer">
          <ha-button
            slot="secondaryAction"
            appearance="plain"
            ?disabled=${this._busy}
            @click=${set ? this._back : this._close}
            >${set ? "Back" : "Cancel"}</ha-button
          >
          ${set
            ? html`<ha-button
                slot="primaryAction"
                .loading=${this._busy}
                ?disabled=${this._busy || !this._chosen.size}
                @click=${this._save}
                >Use on ${this._targets.length > 1 ? plural(this._targets.length, "display") : "the display"}</ha-button
              >`
            : html`<ha-button
                slot="primaryAction"
                .loading=${this._busy}
                ?disabled=${this._busy || !this._data.engine_id || !count || count > max}
                @click=${this._generate}
                >Generate</ha-button
              >`}
        </ha-dialog-footer>
      </ha-dialog>
    `;
  }

  static styles = [
    sharedStyles,
    dialogStyles,
    css`
      .pre {
        white-space: pre-line;
      }
      .clip {
        display: flex;
        align-items: center;
        min-height: 48px;
      }
      .clip label {
        flex: 1;
        display: flex;
        align-items: center;
        gap: var(--ha-space-3);
        min-width: 0;
        overflow-wrap: anywhere;
        cursor: pointer;
      }
      .clip input {
        flex: none;
        width: 18px;
        height: 18px;
        accent-color: var(--primary-color);
      }
    `,
  ];
}

define("sep-speech-dialog", SeSpeechDialog);

declare global {
  interface HTMLElementTagNameMap {
    "sep-speech-dialog": SeSpeechDialog;
  }
}

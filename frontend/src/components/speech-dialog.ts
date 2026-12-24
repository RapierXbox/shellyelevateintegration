import { LitElement, css, html, nothing } from "lit";
import { type DeviceSummary, ElevateApi, type SpeechDefaults, deviceName, errorMessage } from "../api";
import { type HaFormSchema, type ValueChangedEvent, onDialogClosed } from "../ha";
import { dialogStyles, sharedStyles } from "../styles";
import { define, plural, toast } from "../ui";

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
 * Generates spoken thinking sounds ("ähmm", "one second") with a Home Assistant voice and sends them
 * to displays. Call `show(entryIds)`; the first display sets the voice it starts with. Fires `generated`.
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

  constructor() {
    super();
    this.devices = [];
    this._open = false;
    this._targets = [];
    this._defaults = null;
    this._languages = [];
    this._data = {};
    this._busy = false;
    this._error = "";
  }

  async show(entryIds: string[]): Promise<void> {
    this._targets = entryIds;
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
    return defaults.phrases[short(language)] ?? defaults.phrases.en ?? [];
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
      const result = await this.api.speechGenerate({
        entry_ids: this._targets,
        engine_id,
        language: language ?? null,
        voice: voice ?? null,
        phrases: linesOf(this._data.phrases),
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
        ...(result.failed.length ? [`The voice could not say: ${result.failed.join(", ")}`] : []),
        ...(result.skipped ? [`${plural(result.skipped, "clip")} left out, the file would be too large`] : []),
      ];
      const done = this._targets.length - errors.length;
      toast(this, `${plural(result.count, "clip")} on ${plural(done, "display")}`, details.length ? "warning" : "success", details);
      this._open = false;
      this.dispatchEvent(new CustomEvent("generated"));
    } catch (err) {
      this._error = errorMessage(err);
    } finally {
      this._busy = false;
    }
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

  render() {
    const count = linesOf(this._data.phrases).length;
    const max = this._defaults?.max_phrases ?? 30;
    return html`
      <ha-dialog
        .open=${this._open}
        width="medium"
        .headerTitle=${"Generate spoken fillers"}
        .preventScrimClose=${this._busy}
        @closed=${onDialogClosed(() => (this._open = false))}
      >
        <div class="stack">
          ${this._error ? html`<ha-alert alert-type="error"><span class="pre">${this._error}</span></ha-alert>` : nothing}
          ${this._defaults
            ? html`<p class="dialog-text">
                  While ${this._targets.length > 1 ? "the displays think, they say" : "the display thinks, it says"} one of these
                  at random. Replaces the clips from before.
                </p>
                <ha-form
                  .hass=${this.api.hass}
                  .data=${this._data}
                  .schema=${this._schema()}
                  .disabled=${this._busy}
                  .computeLabel=${(s: HaFormSchema) => LABELS[s.name] ?? s.name}
                  @value-changed=${this._changed}
                ></ha-form>
                ${count > max ? html`<ha-alert alert-type="warning">At most ${max} phrases.</ha-alert>` : nothing}`
            : this._error
              ? nothing
              : html`<div class="loading"><ha-spinner></ha-spinner></div>`}
        </div>
        <ha-dialog-footer slot="footer">
          <ha-button slot="secondaryAction" appearance="plain" ?disabled=${this._busy} @click=${() => (this._open = false)}
            >Cancel</ha-button
          >
          <ha-button
            slot="primaryAction"
            .loading=${this._busy}
            ?disabled=${this._busy || !this._data.engine_id || !count || count > max}
            @click=${this._generate}
            >Generate</ha-button
          >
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
    `,
  ];
}

define("sep-speech-dialog", SeSpeechDialog);

declare global {
  interface HTMLElementTagNameMap {
    "sep-speech-dialog": SeSpeechDialog;
  }
}

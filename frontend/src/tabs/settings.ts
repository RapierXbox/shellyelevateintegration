import { LitElement, type PropertyValues, type TemplateResult, css, html, nothing } from "lit";
import { mdiCogs, mdiContentCopy, mdiContentSave, mdiDownload } from "@mdi/js";
import {
  type DeviceSummary,
  ElevateApi,
  type SettingDef,
  type Settings,
  type SettingsGetResult,
  type WakeWordModel,
  deviceName,
  errorMessage,
  isLoaded,
  perDeviceKeys,
} from "../api";
import {
  type HaFormSchema,
  type UnsubscribeFunc,
  type ValueChangedEvent,
  fireEvent,
  inputValue,
  isDefined,
  onDialogClosed,
} from "../ha";
import { type PageContext, type PageMenu, displayPicker, noDisplaysCard, pageStyles, renderPage } from "../page";
import { dialogStyles, sharedStyles } from "../styles";
import {
  confirmDialog,
  define,
  downloadJson,
  fileBase64,
  pickFiles,
  plural,
  selectEntry,
  slug,
  toast,
  toastError,
} from "../ui";
import {
  categoryLabel,
  categoryRank,
  parseText,
  pickUpload,
  rangeText,
  renderSettingControl,
  same,
  settingRowStyles,
} from "../setting-controls";
import type { KeyOption } from "../components/key-picker";
import "../components/key-picker";
import { type Visibility, VisibilityEvaluator, visibilityHint } from "../visibility";

/** The wake word model: a dropdown of the installed models with an upload next to it. */
const WAKE_MODEL_KEY = "voiceWakeModelName";
/** what the display takes per wake word file */
const MAX_WAKE_WORD_BYTES = 2 * 1024 * 1024;

/** Categories shown as collapsed cards after the others. */
const COLLAPSED: Record<string, { header: string; secondary: string }> = {
  deprecated: { header: "Deprecated", secondary: "Settings of features the app will remove" },
  other: { header: "Not described by the display", secondary: "Raw values the settings schema does not know" },
};
const COLLAPSED_ORDER = Object.keys(COLLAPSED);

const KEYS_MODE_OPTIONS = [
  { value: "all", label: "All portable settings" },
  { value: "selected", label: "Only selected settings" },
];

type KeysMode = "all" | "selected";
type Dialog = "" | "export" | "copy" | "profile" | "wakeword";

/** rows the download dialog renders at once; a search narrows the rest */
const WAKE_WORD_ROWS = 60;

/** filter chips of the wake word list: chips of one group widen it and the groups narrow each other */
const WAKE_CHIPS: { id: string; label: string; group: string; test: (m: WakeWordModel) => boolean }[] = [
  { id: "installed", label: "Installed", group: "state", test: (m) => m.installed },
  { id: "official", label: "ESPHome", group: "source", test: (m) => m.source === "official" },
  { id: "community", label: "Tater (community)", group: "source", test: (m) => m.source === "community" },
  { id: "hey", label: "Hey …", group: "start", test: (m) => /^hey\b/i.test(m.phrase) },
  { id: "okay", label: "Okay …", group: "start", test: (m) => /^(okay|ok)\b/i.test(m.phrase) },
  { id: "hello", label: "Hello / Hi …", group: "start", test: (m) => /^(hello|hi|hallo)\b/i.test(m.phrase) },
  { id: "one", label: "One word", group: "start", test: (m) => !m.phrase.includes(" ") },
];

interface DialogContent {
  title: string;
  body: TemplateResult;
  primary: TemplateResult;
}

/** Settings editor of one display, with export / copy to other displays / save as profile. */
export class SeSettingsTab extends LitElement {
  static properties = {
    page: { attribute: false },
    api: { attribute: false },
    devices: { attribute: false },
    entryId: {},
    narrow: { type: Boolean, reflect: true },
    _data: { state: true },
    _loading: { state: true },
    _error: { state: true },
    _edits: { state: true },
    _text: { state: true },
    _invalid: { state: true },
    _filter: { state: true },
    _saving: { state: true },
    _dialog: { state: true },
    _includeSecrets: { state: true },
    _targets: { state: true },
    _keysMode: { state: true },
    _keys: { state: true },
    _profileName: { state: true },
    _profileDefault: { state: true },
    _dialogBusy: { state: true },
    _wakeModels: { state: true },
    _wakeFilter: { state: true },
    _wakeChips: { state: true },
    _wakeError: { state: true },
  };

  declare page: PageContext;
  declare api: ElevateApi;
  declare devices: DeviceSummary[];
  declare entryId: string;
  declare narrow: boolean;
  declare _data: SettingsGetResult | null;
  declare _loading: boolean;
  declare _error: string;
  /** Changed values (key -> new value). */
  declare _edits: Settings;
  /** Raw input text of number / list fields (may be invalid). */
  declare _text: Record<string, string>;
  declare _invalid: Set<string>;
  declare _filter: string;
  declare _saving: boolean;
  declare _dialog: Dialog;
  declare _includeSecrets: boolean;
  declare _targets: string[];
  declare _keysMode: KeysMode;
  declare _keys: Set<string>;
  declare _profileName: string;
  declare _profileDefault: boolean;
  declare _dialogBusy: boolean;
  /** Downloadable wake words; null while they load. */
  declare _wakeModels: WakeWordModel[] | null;
  declare _wakeFilter: string;
  /** ids of the selected filter chips */
  declare _wakeChips: Set<string>;
  declare _wakeError: string;

  /** entry id the current data belongs to */
  private _loadedFor = "";
  /** Last state sent with `se-unsaved`. */
  private _reportedUnsaved = "";
  /** Dialog whose content stays rendered until its closing animation is done. */
  private _openDialogName: Dialog = "";
  /** Live setting changes of the display in `_subscribedFor`. */
  private _settingsSub?: Promise<UnsubscribeFunc | undefined>;
  private _subscribedFor = "";

  constructor() {
    super();
    this.devices = [];
    this.entryId = "";
    this.narrow = false;
    this._data = null;
    this._loading = false;
    this._error = "";
    this._edits = {};
    this._text = {};
    this._invalid = new Set();
    this._filter = "";
    this._saving = false;
    this._dialog = "";
    this._includeSecrets = false;
    this._targets = [];
    this._keysMode = "all";
    this._keys = new Set();
    this._profileName = "";
    this._profileDefault = false;
    this._dialogBusy = false;
    this._wakeModels = null;
    this._wakeFilter = "";
    this._wakeChips = new Set();
    this._wakeError = "";
  }

  connectedCallback(): void {
    super.connectedCallback();
    if (this._loadedFor) this._subscribe(this._loadedFor);
  }

  disconnectedCallback(): void {
    super.disconnectedCallback();
    this._unsubscribe();
  }

  protected willUpdate(changed: PropertyValues<this>): void {
    if ((changed.has("entryId") || changed.has("api")) && this.api && this.entryId && this.entryId !== this._loadedFor) {
      this._load();
    }
  }

  protected updated(): void {
    // Tell the panel about unsaved changes (it asks before they are dropped by leaving the tab).
    const count = this._dirty ? Math.max(this._editCount, 1) : 0;
    const key = count ? `${count}:${this.entryId}` : "";
    if (key !== this._reportedUnsaved) {
      this._reportedUnsaved = key;
      fireEvent(this, "se-unsaved", count ? { count, name: this._device?.name ?? "the display" } : null);
    }
  }

  private get _device(): DeviceSummary | undefined {
    return this.devices.find((d) => d.entry_id === this.entryId);
  }

  private get _editCount(): number {
    return Object.keys(this._edits).length;
  }

  private get _dirty(): boolean {
    return this._editCount > 0 || this._blockingInvalid.length > 0;
  }

  /** Visibility of the settings with the unsaved edits applied (build again after edits). */
  private _evaluator(): VisibilityEvaluator | null {
    return this._data ? new VisibilityEvaluator(this._data, (key) => this._value(key)) : null;
  }

  /** Invalid inputs of shown settings; one of a setting that is not shown cannot block saving. */
  private get _blockingInvalid(): string[] {
    const ev = this._evaluator();
    return [...this._invalid].filter((key) => !ev || ev.visible(key));
  }

  private _resetEdits(): void {
    this._edits = {};
    this._text = {};
    this._invalid = new Set();
  }

  private async _load(): Promise<void> {
    const entryId = this.entryId;
    // Another display: drop the old one's settings right away, so nothing is edited (and saved
    // to the new display) against the values of the previous one.
    if (this._data && this._loadedFor !== entryId) {
      this._data = null;
      this._resetEdits();
    }
    this._loadedFor = entryId;
    // before reading so no change between the read and the subscription is lost
    if (this._subscribedFor !== entryId) this._subscribe(entryId);
    this._loading = true;
    this._error = "";
    try {
      const data = await this.api.settingsGet(entryId);
      if (entryId !== this.entryId) return;
      this._data = data;
      this._resetEdits();
    } catch (err) {
      if (entryId !== this.entryId) return;
      this._data = null;
      this._error = errorMessage(err);
    } finally {
      if (entryId === this.entryId) this._loading = false;
    }
  }

  private _subscribe(entryId: string): void {
    this._unsubscribe();
    this._subscribedFor = entryId;
    this._settingsSub = this.api
      .subscribeSettings(entryId, (changes) => this._applyRemote(entryId, changes))
      .catch(() => undefined);
  }

  private _unsubscribe(): void {
    const sub = this._settingsSub;
    this._settingsSub = undefined;
    this._subscribedFor = "";
    sub?.then((unsub) => unsub?.()).catch(() => undefined);
  }

  /**
   * Settings changed by Home Assistant or on the display: show them (and the settings they show or
   * hide) right away. Unsaved edits stay unless they now match the display.
   */
  private _applyRemote(entryId: string, changes: Settings): void {
    if (!this._data || entryId !== this._loadedFor || entryId !== this.entryId) return;
    const edits = { ...this._edits };
    const text = { ...this._text };
    for (const [key, value] of Object.entries(changes)) {
      if (key in edits && !same(edits[key], value)) continue;
      delete edits[key];
      // input text of a field that is not being edited shows the new value
      if (!this._invalid.has(key)) delete text[key];
    }
    this._data = { ...this._data, settings: { ...this._data.settings, ...changes } };
    this._edits = edits;
    this._text = text;
  }

  /** Read the settings again (asks first when there are unsaved changes). */
  private async _reload(): Promise<boolean> {
    if (this._dirty && !(await this._confirmDiscard())) return false;
    this._load();
    return true;
  }

  private _confirmDiscard(): Promise<boolean> {
    return confirmDialog(this, {
      title: "Discard unsaved changes?",
      text: `${plural(this._editCount, "setting")} changed on ${this._device?.name ?? "this display"} will be lost.`,
      confirmText: "Discard",
      destructive: true,
    });
  }

  private async _selectDevice(entryId: string): Promise<void> {
    if (!entryId || entryId === this.entryId) return;
    if (this._dirty && !(await this._confirmDiscard())) return;
    this._resetEdits();
    selectEntry(this, entryId);
  }

  // ------------------------------------------------------------------ editing

  private _original(key: string): unknown {
    return this._data?.settings[key];
  }

  private _value(key: string): unknown {
    return key in this._edits ? this._edits[key] : this._original(key);
  }

  private _setValue(key: string, value: unknown): void {
    const edits = { ...this._edits };
    if (same(value, this._original(key))) delete edits[key];
    else edits[key] = value;
    this._edits = edits;
  }

  private _setText(def: SettingDef, text: string): void {
    this._text = { ...this._text, [def.key]: text };
    const [ok, value] = parseText(def, text);
    const invalid = new Set(this._invalid);
    if (ok) {
      invalid.delete(def.key);
      this._setValue(def.key, value);
    } else {
      invalid.add(def.key);
    }
    this._invalid = invalid;
  }

  private async _save(): Promise<void> {
    if (!this._data || this._loading || this._loadedFor !== this.entryId || this._blockingInvalid.length) return;
    const changes = { ...this._edits };
    // the last valid value of an input that is invalid now and no longer shown is not what the user typed
    for (const key of this._invalid) delete changes[key];
    const keys = Object.keys(changes);
    if (!keys.length) return;
    this._saving = true;
    try {
      const result = await this.api.settingsSet(this.entryId, changes);
      const ignored = result.ignored ?? [];
      const saved = keys.filter((key) => !ignored.includes(key));
      const label = (key: string): string => this._data?.schema.find((d) => d.key === key)?.label || key;
      const restart = this._data.schema.filter((d) => d.requires_restart && saved.includes(d.key));
      const details = [
        ...(ignored.length ? [`Not applied (the display does not know them): ${ignored.map(label).join(", ")}`] : []),
        ...(restart.length ? [`Takes effect after an app restart: ${restart.map((d) => d.label || d.key).join(", ")}`] : []),
      ];
      const name = this._device?.name ?? "the display";
      toast(
        this,
        ignored.length
          ? `Saved ${plural(saved.length, "setting")} on ${name}, not applied: ${ignored.map(label).join(", ")}`
          : `Saved ${plural(saved.length, "setting")} on ${name}`,
        ignored.length ? "warning" : "success",
        details.length ? details : undefined,
      );
      await this._load();
    } catch (err) {
      toastError(this, "Saving failed", err);
    } finally {
      this._saving = false;
    }
  }

  // ------------------------------------------------------------------ dialogs

  private _portableKeyOptions(): KeyOption[] {
    if (!this._data) return [];
    const perDevice = perDeviceKeys(this._data);
    // not gated on visibility: a profile may carry settings for features that are off here
    return this._data.schema
      .filter((d) => !perDevice.has(d.key) && !d.hidden && !d.read_only)
      .map((d) => ({ key: d.key, label: d.label ?? d.key }));
  }

  private _openDialog(dialog: Exclude<Dialog, "">): void {
    this._dialogBusy = false;
    this._keysMode = "all";
    this._keys = new Set();
    if (dialog === "copy") this._targets = [];
    if (dialog === "profile") {
      this._profileName = this._device?.name ? `${this._device.name} profile` : "";
      this._profileDefault = false;
    }
    this._dialog = dialog;
    this._openDialogName = dialog;
  }

  private _closeDialog(): void {
    if (this._dialogBusy) return;
    this._dialog = "";
  }

  private _dialogClosed = onDialogClosed(() => {
    this._dialog = "";
    this._openDialogName = "";
    this.requestUpdate();
  });

  /** Run a dialog action; the dialog closes when it succeeds. */
  private async _runDialogAction(failure: string, action: () => Promise<void>): Promise<void> {
    this._dialogBusy = true;
    try {
      await action();
      this._dialog = "";
    } catch (err) {
      toastError(this, failure, err);
    } finally {
      this._dialogBusy = false;
    }
  }

  private _export(): Promise<void> {
    return this._runDialogAction("Export failed", async () => {
      const data = await this.api.settingsExport(this.entryId, this._includeSecrets);
      const date = new Date().toISOString().slice(0, 10);
      downloadJson(`${slug(this._device?.name ?? "display")}-settings-${date}.json`, data);
    });
  }

  private async _copy(): Promise<void> {
    const targets = [...this._targets];
    const keys = this._keysMode === "selected" ? [...this._keys] : undefined;
    const ok = await confirmDialog(this, {
      title: `Copy settings to ${plural(targets.length, "display")}?`,
      text: `${keys ? plural(keys.length, "setting") : "All portable settings"} of ${this._device?.name} are written to the displays below. Per-display settings are never copied. A backup of each target is taken first.`,
      items: targets.map((id) => deviceName(this.devices, id)),
      confirmText: "Copy",
    });
    if (!ok) return;
    await this._runDialogAction("Copy failed", async () => {
      const { results, errors } = await this.api.settingsCopy(this.entryId, targets, keys);
      const nameOf = (deviceId: string) =>
        this.devices.find((d) => d.device_id === deviceId || d.entry_id === deviceId)?.name ?? deviceId;
      const failed = Object.entries(errors).map(([deviceId, error]) => `${nameOf(deviceId)}: ${error}`);
      const copied = Object.entries(results);
      if (!copied.length && failed.length) throw new Error(failed.join("; "));
      const details = copied.map(
        ([deviceId, changes]) =>
          `${nameOf(deviceId)}: ${changes.length ? plural(changes.length, "setting") + " changed" : "already up to date"}`,
      );
      if (failed.length) {
        toast(this, `Settings copied to ${copied.length} of ${plural(targets.length, "display")}`, "warning", [
          ...failed,
          ...details,
        ]);
      } else {
        toast(this, `Settings copied to ${plural(targets.length, "display")}`, "success", details);
      }
    });
  }

  private async _saveProfile(): Promise<void> {
    const name = this._profileName.trim();
    if (!name) return;
    await this._runDialogAction("Saving the profile failed", async () => {
      await this.api.profilesSave({
        name,
        from_entry_id: this.entryId,
        // Unsaved edits are overlaid on the display's current settings by the backend.
        settings: this._editCount ? { ...this._edits } : undefined,
        keys: this._keysMode === "selected" ? [...this._keys] : undefined,
        make_default: this._profileDefault || undefined,
      });
      toast(this, `Profile “${name}” saved`, "success");
    });
  }

  // ------------------------------------------------------------------ rendering: editor

  private _renderControl(def: SettingDef, locked: boolean) {
    const value = this._value(def.key);
    // read-only while the settings are (re)loaded: edits would be dropped by the load
    const disabled = this._loading || locked;
    if (def.accept) return this._renderFile(def, String(value ?? ""), disabled);
    const control = renderSettingControl(def, {
      value,
      text: this._text[def.key],
      invalid: this._invalid.has(def.key),
      disabled,
      secret: def.secret || this._data?.secret.includes(def.key),
      onValue: (v) => this._setValue(def.key, v),
      onText: (t) => this._setText(def, t),
    });
    if (def.key !== WAKE_MODEL_KEY) return control;
    return html`${control}
      <ha-button appearance="plain" size="s" .disabled=${disabled} @click=${this._openWakeWords}>Download…</ha-button>
      <ha-button appearance="plain" size="s" .disabled=${disabled} @click=${this._uploadWakeWord}>Upload…</ha-button>`;
  }

  /** The download dialog; the list comes from Home Assistant, which fetches it from GitHub (cached for an hour). */
  private _openWakeWords = async (): Promise<void> => {
    this._wakeModels = null;
    this._wakeFilter = "";
    this._wakeChips = new Set();
    this._wakeError = "";
    this._openDialog("wakeword");
    try {
      this._wakeModels = await this.api.wakeWordCatalog(this.entryId);
    } catch (err) {
      this._wakeError = errorMessage(err);
      this._wakeModels = [];
    }
  };

  private _toggleWakeChip(id: string): void {
    const chips = new Set(this._wakeChips);
    if (!chips.delete(id)) chips.add(id);
    this._wakeChips = chips;
  }

  private async _downloadWakeWord(model: WakeWordModel): Promise<void> {
    await this._runDialogAction(`Downloading ${model.phrase} failed`, async () => {
      await this.api.wakeWordInstall(this.entryId, model);
      toast(this, `${model.phrase} downloaded to the display and selected`, "success");
    });
    await this._load();
  }

  private _wakeWordDialog(busy: boolean): DialogContent {
    const f = this._wakeFilter.trim().toLowerCase();
    const all = this._wakeModels ?? [];
    const versionChips = [...new Set(all.map((m) => m.version))]
      .sort((a, b) => a - b)
      .map((v) => ({ id: `v${v}`, label: `V${v}`, group: "version", test: (m: WakeWordModel) => m.version === v }));
    const groups = new Map<string, ((m: WakeWordModel) => boolean)[]>();
    for (const c of [...WAKE_CHIPS, ...versionChips]) {
      if (this._wakeChips.has(c.id)) groups.set(c.group, [...(groups.get(c.group) ?? []), c.test]);
    }
    // without a version chip only the newest version of each word is listed
    if (!groups.has("version")) groups.set("version", [(m) => m.latest]);
    const matches = all
      .filter((m) => !f || m.phrase.toLowerCase().includes(f) || m.stem.includes(f))
      .filter((m) => [...groups.values()].every((tests) => tests.some((t) => t(m))))
      // installed first, then the rest by name
      .sort((a, b) => Number(b.installed) - Number(a.installed) || a.phrase.localeCompare(b.phrase));
    const shown = matches.slice(0, WAKE_WORD_ROWS);
    const rows = shown.map(
      (m) => html`<ha-list-item-base>
        <span slot="headline">${m.phrase}</span>
        <span slot="supporting-text">${m.repo} · V${m.version}${m.latest ? "" : " (older)"}</span>
        <div slot="end" class="end">
          ${m.installed
            ? html`<span class="file-name">Installed</span>`
            : html`<ha-button appearance="plain" size="s" ?disabled=${busy} @click=${() => this._downloadWakeWord(m)}
                >Download</ha-button
              >`}
        </div>
      </ha-list-item-base>`,
    );
    const chip = (c: { id: string; label: string }) =>
      html`<button
        type="button"
        class="chip"
        aria-pressed=${this._wakeChips.has(c.id) ? "true" : "false"}
        @click=${() => this._toggleWakeChip(c.id)}
      >
        ${c.label}
      </button>`;
    return {
      title: "Download a wake word",
      body: html`<div class="stack">
        <ha-input
          .placeholder=${`Search ${plural(all.filter((m) => m.latest).length, "wake word")}`}
          .value=${this._wakeFilter}
          @input=${(e: Event) => (this._wakeFilter = inputValue(e))}
        ></ha-input>
        <div class="chips" role="group" aria-label="Filters">${WAKE_CHIPS.map(chip)}</div>
        ${versionChips.length > 1
          ? html`<div class="chips" role="group" aria-label="Version">
              <span class="chips-label">Version</span>${versionChips.map(chip)}
            </div>`
          : nothing}
        ${this._wakeError ? html`<ha-alert alert-type="error">${this._wakeError}</ha-alert>` : nothing}
        ${this._wakeModels === null
          ? html`<div class="loading"><ha-spinner></ha-spinner></div>`
          : html`<ha-list-base class="rows">${rows}</ha-list-base>
              ${matches.length > shown.length
                ? html`<div class="secondary">${plural(matches.length - shown.length, "more wake word")}: search to narrow the list.</div>`
                : nothing}`}
      </div>`,
      // closing is the dialog's Cancel button; each row downloads on its own
      primary: html``,
    };
  }

  /** A microWakeWord model (.tflite, optionally with its .json) installed on this display and used right away. */
  private _uploadWakeWord = async (): Promise<void> => {
    const files = await pickFiles(".tflite,.json");
    const tflite = files.find((f) => f.name.toLowerCase().endsWith(".tflite"));
    const json = files.find((f) => f.name.toLowerCase().endsWith(".json"));
    if (!tflite) {
      if (files.length) toast(this, "Pick the .tflite file of the wake word (and its .json)", "error");
      return;
    }
    if (files.some((f) => f.size > MAX_WAKE_WORD_BYTES)) {
      toast(this, "A wake word file is larger than 2 MB", "error");
      return;
    }
    try {
      const result = (
        await this.api.command([this.entryId], "voice.wake_word_upload", {
          name: tflite.name,
          tflite_b64: await fileBase64(tflite),
          json_b64: json ? await fileBase64(json) : null,
          activate: true,
        })
      )[this.entryId];
      if (result?.ok) toast(this, `Wake word ${tflite.name} installed and selected`, "success");
      else toast(this, "Wake word upload failed", "error", [result?.error ?? "no answer from the display"]);
    } catch (err) {
      toastError(this, "Wake word upload failed", err);
    }
    await this._load();
  };

  /** One setting as a list row (headline, supporting text, control at the end) like Backup → Settings. */
  private _renderField(def: SettingDef, vis: Visibility, ev: VisibilityEvaluator) {
    const invalid = this._invalid.has(def.key);
    const perDevice = def.per_device || this._data?.per_device.includes(def.key);
    const managed = this._data?.managed?.[def.key];
    const range = rangeText(def);
    const replacement = def.replaced_by ? (ev.def(def.replaced_by)?.label ?? def.replaced_by) : "";
    const notes = [
      def.key,
      range,
      perDevice ? "Per display" : "",
      def.requires_restart ? "Requires an app restart" : "",
      replacement ? `Replaced by ${replacement}` : "",
    ].filter(Boolean);
    // only search results are rendered while not visible: they show why instead of a usable control
    const lockReason = !vis.visible
      ? visibilityHint(vis)
      : (managed ?? (def.read_only && !def.accept ? "Read-only" : ""));
    return html`
      <ha-list-item-base class=${vis.visible ? "" : "unavailable"}>
        <span slot="headline">${def.label || def.key}</span>
        <span slot="supporting-text"
          >${def.description ? html`${def.description}<br />` : nothing}${notes.join(" · ")}${lockReason
            ? html`<br /><span class="lock">${lockReason}</span>`
            : nothing}${invalid
            ? html`<br /><span class="error">Invalid value${range ? ` (${range})` : ""}</span>`
            : nothing}</span
        >
        <div slot="end" class="end">${this._renderControl(def, !!lockReason)}</div>
      </ha-list-item-base>
    `;
  }

  /** A file setting: its name plus upload (to this or every display) and remove. */
  private _renderFile(def: SettingDef, name: string, disabled: boolean) {
    return html`<span class="file-name">${name || "None"}</span>
      <ha-button appearance="plain" size="s" .disabled=${disabled} @click=${() => this._upload(def)}>Upload…</ha-button>
      ${name
        ? html`<ha-button appearance="plain" size="s" variant="danger" .disabled=${disabled} @click=${() => this._sendFile(def.key, [this.entryId], null)}
            >Remove</ha-button
          >`
        : nothing}`;
  }

  private async _upload(def: SettingDef): Promise<void> {
    const file = await pickUpload(this, def);
    if (!file) return;
    const others = this.devices.filter((d) => isLoaded(d) && d.available && d.entry_id !== this.entryId);
    const everywhere =
      others.length > 0 &&
      (await confirmDialog(this, {
        title: `Use ${file.name} on all displays?`,
        text: `Also upload it to ${plural(others.length, "other display")}.`,
        confirmText: "All displays",
        dismissText: "Only this one",
      }));
    const targets = [this.entryId, ...(everywhere ? others.map((d) => d.entry_id) : [])];
    await this._sendFile(def.key, targets, { name: file.name, data: file.data_b64 });
  }

  private async _sendFile(key: string, targets: string[], file: { name: string; data: string } | null): Promise<void> {
    try {
      const results = await this.api.command(targets, "settings.file", {
        key,
        name: file?.name ?? "",
        data_b64: file?.data ?? null,
      });
      const failed = Object.entries(results).filter(([, r]) => !r.ok);
      if (failed.length) {
        toast(this, `Failed on ${plural(failed.length, "display")}`, "error", failed.map(([id, r]) => `${deviceName(this.devices, id)}: ${r.error}`));
      } else {
        toast(this, file ? `Uploaded to ${plural(targets.length, "display")}` : "Removed", "success");
      }
    } catch (err) {
      toastError(this, "Upload failed", err);
    }
    await this._load();
  }

  private _renderRows(defs: SettingDef[], ev: VisibilityEvaluator) {
    return html`<ha-list-base class="rows">${defs.map((d) => this._renderField(d, ev.get(d.key), ev))}</ha-list-base>`;
  }

  /**
   * One card per category, like the cards of Settings → System → Backups → Settings. Settings that
   * cannot be configured right now are left out; a search also finds them, shown disabled with why.
   */
  private _renderCategories(data: SettingsGetResult) {
    const ev = this._evaluator();
    if (!ev) return nothing;
    const f = this._filter.trim().toLowerCase();
    const groups = new Map<string, SettingDef[]>();
    for (const def of data.schema) {
      if (def.hidden) continue;
      if (f && !def.key.toLowerCase().includes(f) && !(def.label ?? "").toLowerCase().includes(f)) continue;
      if (!f && !ev.visible(def.key)) continue;
      const cat = def.deprecated ? "deprecated" : def.category || "general";
      groups.set(cat, [...(groups.get(cat) ?? []), def]);
    }
    const cats = [...groups.keys()]
      .filter((c) => !(c in COLLAPSED))
      .sort((a, b) => categoryRank(a) - categoryRank(b) || a.localeCompare(b));
    const collapsed = COLLAPSED_ORDER.filter((c) => groups.has(c));
    if (!cats.length && !collapsed.length) {
      return f
        ? html`<ha-card><div class="card-content">No settings match “${this._filter}”.</div></ha-card>`
        : nothing;
    }
    return html`
      ${cats.map(
        (cat) => html`
          <ha-card>
            <h1 class="card-header">${categoryLabel(cat)}</h1>
            <div class="card-content list">${this._renderRows(groups.get(cat) ?? [], ev)}</div>
          </ha-card>
        `,
      )}
      ${collapsed.map(
        (cat) => html`
          <ha-card>
            <ha-expansion-panel
              class="collapsed"
              .header=${COLLAPSED[cat].header}
              .secondary=${COLLAPSED[cat].secondary}
              .expanded=${!!f}
            >
              ${this._renderRows(groups.get(cat) ?? [], ev)}
            </ha-expansion-panel>
          </ha-card>
        `,
      )}
    `;
  }

  /** Reload / export / copy / save as profile in the toolbar menu (like "Upload backup" on Backups). */
  private _menu(): PageMenu {
    const loadedCount = this.devices.filter(isLoaded).length;
    const off = !this._data;
    if (!loadedCount) return {};
    return {
      items: html`
        <ha-dropdown-item value="export" .disabled=${off}>
          <ha-svg-icon slot="icon" .path=${mdiDownload}></ha-svg-icon>Export settings
        </ha-dropdown-item>
        <ha-dropdown-item value="copy" .disabled=${off || loadedCount < 2}>
          <ha-svg-icon slot="icon" .path=${mdiContentCopy}></ha-svg-icon>Copy to other displays
        </ha-dropdown-item>
        <ha-dropdown-item value="profile" .disabled=${off}>
          <ha-svg-icon slot="icon" .path=${mdiCogs}></ha-svg-icon>Save as profile
        </ha-dropdown-item>
      `,
      onSelect: (value) => {
        if (value === "export" || value === "copy" || value === "profile") this._openDialog(value);
      },
      onReload: () => this._reload(),
    };
  }

  private _renderEditor() {
    if (!this._data) {
      return this._loading ? html`<div class="loading"><ha-spinner></ha-spinner></div>` : nothing;
    }
    const device = this._device;
    return html`
      ${device && !device.available
        ? html`<ha-alert alert-type="warning" title="${device.name} is offline">
            Changes can only be saved while it is online.
          </ha-alert>`
        : nothing}
      ${this._device?.legacy
        ? html`<ha-alert alert-type="info">
            This display runs the legacy app – settings use a built-in description and some may not apply.
          </ha-alert>`
        : nothing}
      ${this._renderCategories(this._data)}
    `;
  }

  /** Search bar below the app bar, as on Settings → System → Logs, with the display picker at its end. */
  private _renderSearch() {
    const onFilter = (e: Event) => (this._filter = inputValue(e));
    const count = this._data?.schema.filter((d) => !d.hidden).length ?? 0;
    const placeholder = this._data ? `Search ${plural(count, "setting")}` : "Search settings";
    return html`<div class="search">
      ${isDefined("ha-input-search")
        ? html`<ha-input-search
            appearance="outlined"
            .placeholder=${placeholder}
            .value=${this._filter}
            .disabled=${!this._data}
            @input=${onFilter}
          ></ha-input-search>`
        : html`<ha-input .placeholder=${placeholder} .value=${this._filter} .disabled=${!this._data} @input=${onFilter}></ha-input>`}
      ${displayPicker(this.page.hass, this.devices, this.entryId, (entryId) => this._selectDevice(entryId))}
    </div>`;
  }

  // ------------------------------------------------------------------ rendering: dialogs

  private _renderKeysChoice() {
    const schema: HaFormSchema[] = [
      { name: "keys_mode", required: true, selector: { select: { mode: "list", options: KEYS_MODE_OPTIONS } } },
    ];
    return html`
      <ha-form
        .hass=${this.page.hass}
        .data=${{ keys_mode: this._keysMode }}
        .schema=${schema}
        .computeLabel=${() => "Settings to include"}
        @value-changed=${(e: ValueChangedEvent<{ keys_mode?: KeysMode }>) => {
          e.stopPropagation();
          this._keysMode = e.detail.value.keys_mode === "selected" ? "selected" : "all";
        }}
      ></ha-form>
      ${this._keysMode === "selected"
        ? html`<sep-key-picker
            .options=${this._portableKeyOptions()}
            .selected=${this._keys}
            @selection-changed=${(e: CustomEvent<{ selected: Set<string> }>) => (this._keys = e.detail.selected)}
          ></sep-key-picker>`
        : nothing}
    `;
  }

  private _exportDialog(busy: boolean): DialogContent {
    const schema: HaFormSchema[] = [{ name: "include_secrets", selector: { boolean: {} } }];
    return {
      title: "Export settings",
      body: html`
        <p class="dialog-text">
          Downloads the settings of <b>${this._device?.name}</b> as a JSON file. It can be imported as a profile.
        </p>
        <ha-form
          .hass=${this.page.hass}
          .data=${{ include_secrets: this._includeSecrets }}
          .schema=${schema}
          .computeLabel=${() => "Include secrets"}
          .computeHelper=${() => "Passwords and tokens"}
          @value-changed=${(e: ValueChangedEvent<{ include_secrets?: boolean }>) => {
            e.stopPropagation();
            this._includeSecrets = !!e.detail.value.include_secrets;
          }}
        ></ha-form>
        ${this._includeSecrets
          ? html`<ha-alert alert-type="warning">Keep the file private – it contains credentials in plain text.</ha-alert>`
          : nothing}
      `,
      primary: html`<ha-button slot="primaryAction" .loading=${busy} ?disabled=${busy} @click=${this._export}>
        Download
      </ha-button>`,
    };
  }

  private _copyDialog(busy: boolean, keysOk: boolean): DialogContent {
    const others = this.devices.filter((d) => isLoaded(d) && d.entry_id !== this.entryId);
    const schema: HaFormSchema[] = [
      {
        name: "targets",
        selector: {
          select: {
            multiple: true,
            mode: "list",
            options: others.map((d) => ({ value: d.entry_id, label: `${d.name}${d.available ? "" : " (offline)"}` })),
          },
        },
      },
    ];
    return {
      title: "Copy settings to other displays",
      body: html`
        <div class="stack">
          ${this._editCount
            ? html`<ha-alert alert-type="warning">Unsaved changes are not copied – save them first.</ha-alert>`
            : nothing}
          ${others.length
            ? html`<ha-form
                .hass=${this.page.hass}
                .data=${{ targets: this._targets }}
                .schema=${schema}
                .computeLabel=${() => "Target displays"}
                @value-changed=${(e: ValueChangedEvent<{ targets?: string[] }>) => {
                  e.stopPropagation();
                  this._targets = e.detail.value.targets ?? [];
                }}
              ></ha-form>`
            : html`<ha-alert alert-type="info">There are no other displays.</ha-alert>`}
          ${this._renderKeysChoice()}
        </div>
      `,
      primary: html`<ha-button
        slot="primaryAction"
        .loading=${busy}
        ?disabled=${busy || !this._targets.length || !keysOk}
        @click=${this._copy}
      >
        Copy
      </ha-button>`,
    };
  }

  private _profileDialog(busy: boolean, keysOk: boolean): DialogContent {
    const schema: HaFormSchema[] = [
      { name: "name", required: true, selector: { text: {} } },
      { name: "make_default", selector: { boolean: {} } },
    ];
    return {
      title: "Save as profile",
      body: html`
        <div class="stack">
          <ha-form
            .hass=${this.page.hass}
            .data=${{ name: this._profileName, make_default: this._profileDefault }}
            .schema=${schema}
            .computeLabel=${(s: HaFormSchema) => (s.name === "name" ? "Profile name" : "Default profile for new displays")}
            @value-changed=${(e: ValueChangedEvent<{ name?: string; make_default?: boolean }>) => {
              e.stopPropagation();
              this._profileName = e.detail.value.name ?? "";
              this._profileDefault = !!e.detail.value.make_default;
            }}
          ></ha-form>
          ${this._editCount
            ? html`<ha-alert alert-type="info">
                Your ${plural(this._editCount, "unsaved change")} are included in the profile.
              </ha-alert>`
            : nothing}
          ${this._renderKeysChoice()}
        </div>
      `,
      primary: html`<ha-button
        slot="primaryAction"
        .loading=${busy}
        ?disabled=${busy || !this._profileName.trim() || !keysOk}
        @click=${this._saveProfile}
      >
        Save profile
      </ha-button>`,
    };
  }

  private _dialogContent(which: Dialog): DialogContent | null {
    const busy = this._dialogBusy;
    const keysOk = this._keysMode === "all" || this._keys.size > 0;
    switch (which) {
      case "export":
        return this._exportDialog(busy);
      case "copy":
        return this._copyDialog(busy, keysOk);
      case "profile":
        return this._profileDialog(busy, keysOk);
      case "wakeword":
        return this._wakeWordDialog(busy);
      default:
        return null;
    }
  }

  private _renderDialog() {
    const content = this._dialogContent(this._dialog || this._openDialogName);
    const busy = this._dialogBusy;
    return html`
      <ha-dialog
        .open=${this._dialog !== ""}
        width="medium"
        .headerTitle=${content?.title ?? ""}
        .preventScrimClose=${busy}
        @closed=${this._dialogClosed}
      >
        ${content?.body ?? nothing}
        <ha-dialog-footer slot="footer">
          <ha-button slot="secondaryAction" appearance="plain" ?disabled=${busy} @click=${this._closeDialog}>Cancel</ha-button>
          ${content?.primary ?? nothing}
        </ha-dialog-footer>
      </ha-dialog>
    `;
  }

  // ------------------------------------------------------------------ rendering: page

  private _renderContent() {
    return html`
      ${this._error
        ? html`<ha-alert alert-type="error" title="Could not load the settings">
            ${this._error}
            <ha-button slot="action" appearance="plain" @click=${this._load}>Retry</ha-button>
          </ha-alert>`
        : nothing}
      ${this._renderEditor()}
    `;
  }

  /** Save FAB that appears with unsaved changes (as in HA's editors). */
  private _fab() {
    if (!this._dirty) return nothing;
    return html`<ha-button
      slot="fab"
      size="l"
      .loading=${this._saving}
      ?disabled=${this._saving || this._loading || !this._editCount || this._blockingInvalid.length > 0}
      @click=${this._save}
    >
      <ha-svg-icon slot="start" .path=${mdiContentSave}></ha-svg-icon>Save
    </ha-button>`;
  }

  render() {
    if (!this.page) return nothing;
    const content = this.devices.some(isLoaded)
      ? html`${this._renderSearch()}<div class="content">${this._renderContent()}</div>`
      : html`<div class="content">${noDisplaysCard(this, this.devices)}</div>`;
    return html`
      ${renderPage(this, this.page, content, this._fab(), this._menu())}
      ${this._renderDialog()}
    `;
  }

  static styles = [
    sharedStyles,
    pageStyles,
    dialogStyles,
    settingRowStyles,
    css`
      /* below the sticky search bar the cards start 16px down, as on Settings → System → Logs */
      .search + .content {
        padding-top: var(--ha-space-4);
      }
      .lock {
        font-style: italic;
      }
      .unavailable [slot="headline"] {
        color: var(--disabled-text-color);
      }
      /* collapsed cards: the panel header takes the place of the card header */
      ha-expansion-panel.collapsed {
        --expansion-panel-summary-padding: var(--ha-space-2) var(--ha-space-4);
        --expansion-panel-content-padding: 0;
      }
      .chips {
        display: flex;
        flex-wrap: wrap;
        gap: var(--ha-space-2);
      }
      .chips-label {
        align-self: center;
        color: var(--secondary-text-color);
        margin-inline-end: var(--ha-space-1);
      }
      .chip {
        font: inherit;
        font-size: var(--ha-font-size-s, 14px);
        line-height: 20px;
        padding: 5px 12px;
        border-radius: var(--ha-border-radius-md, 8px);
        border: 1px solid var(--outline-color, var(--divider-color));
        background: none;
        color: var(--primary-text-color);
        cursor: pointer;
      }
      .chip:hover {
        background: var(--secondary-background-color);
      }
      .chip:focus-visible {
        outline: 2px solid var(--primary-color);
        outline-offset: 1px;
      }
      .chip[aria-pressed="true"] {
        border-color: transparent;
        background: rgba(var(--rgb-primary-color), 0.2);
        color: var(--primary-color);
      }
      ha-form + ha-alert,
      ha-form + sep-key-picker {
        margin-top: var(--ha-space-2);
      }
    `,
  ];
}

define("sep-settings-tab", SeSettingsTab);

declare global {
  interface HTMLElementTagNameMap {
    "sep-settings-tab": SeSettingsTab;
  }
}

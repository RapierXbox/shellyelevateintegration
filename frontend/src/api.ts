/** Typed wrappers around the `shellyelevateintegration/...` websocket commands (see websocket.py). */
import type { HomeAssistant, UnsubscribeFunc } from "./ha";

// --------------------------------------------------------------------------- models

export interface DeviceSummary {
  entry_id: string;
  /** Home Assistant device registry id (not the display's own id). */
  device_id?: string | null;
  /** The display's own id; backups are stored under it. */
  display_id?: string;
  name: string;
  model?: string;
  sku?: string | null;
  fw_version?: string | null;
  api_version?: string | null;
  host?: string;
  legacy?: boolean;
  available: boolean;
  adb?: boolean;
  /** Only present when the entry is loaded. */
  capabilities?: Capabilities;
  /** Config entry state, only present when the entry is not loaded. */
  state?: string;
  /** Dashboard login (see ha_login.py); null on the legacy app. */
  ha_login?: HaLoginStatus | null;
}

export type HaLoginStatus = "ok" | "pending" | "invalid" | "off" | "unsupported" | "no_dashboard" | "error";

export interface HaLoginUser {
  id: string;
  name: string;
  admin: boolean;
  local_only: boolean;
  /** The user the integration created for the displays. */
  dedicated: boolean;
}

export interface HaLoginConfig {
  /** User all displays without their own pick log in as; null = the dedicated user. */
  default_user_id: string | null;
  dedicated_user_id: string | null;
  users: HaLoginUser[];
}

export interface HaLoginResult {
  ok: boolean;
  status?: HaLoginStatus;
  error?: string;
}

export const isLoaded = (device: DeviceSummary): boolean => device.state === undefined;

/** Name of a display, falling back to the entry id. */
export const deviceName = (devices: DeviceSummary[], entryId: string): string =>
  devices.find((d) => d.entry_id === entryId)?.name ?? entryId;

export type SettingType = "bool" | "int" | "float" | "string" | "enum" | "string_list";

export interface SettingOption {
  value: unknown;
  label: string;
}

/** Counts (relays, inputs, buttons) and flags (proximity, speaker, ...) of a display. */
export type Capabilities = Record<string, number | boolean | null>;

/** `visible_if` condition: the value of another setting equals / differs from / is one of. */
export interface VisibleIf {
  key: string;
  eq?: unknown;
  ne?: unknown;
  in?: unknown[];
}

/** `requires` entry: a capability that is truthy, or at least `min`. */
export interface Requirement {
  cap: string;
  min?: number;
}

export interface SettingDef {
  key: string;
  type: SettingType | string;
  default?: unknown;
  label?: string | null;
  description?: string | null;
  category?: string | null;
  min?: number | null;
  max?: number | null;
  step?: number | null;
  unit?: string | null;
  options?: SettingOption[] | null;
  secret?: boolean;
  per_device?: boolean;
  requires_restart?: boolean;
  /** Belongs to a feature the app will remove. */
  deprecated?: boolean;
  /** Key of the setting that replaces it. */
  replaced_by?: string | null;
  /** Shown only while all conditions hold. */
  visible_if?: VisibleIf[] | null;
  /** Shown only on displays with these capabilities. */
  requires?: Requirement[] | null;
  /** Never shown. */
  hidden?: boolean;
  /** Mime filter of a setting that holds an uploaded file; its value is the file name. */
  accept?: string | null;
  /** Shown but not editable. */
  read_only?: boolean;
}

export type Settings = Record<string, unknown>;

/** A wake word Home Assistant can download to a display. */
export interface WakeWordModel {
  /** "official" (ESPHome) or "community" */
  source: string;
  path: string;
  stem: string;
  phrase: string;
  has_json: boolean;
  /** folder version in its repo */
  version: number;
  /** the newest version of this word in its repo */
  latest: boolean;
  /** GitHub repo the model comes from */
  repo: string;
  /** The display already has a wake word with this phrase. */
  installed: boolean;
}

export interface SettingsGetResult {
  settings: Settings;
  schema: SettingDef[];
  per_device: string[];
  secret: string[];
  capabilities?: Capabilities;
  /** Capabilities the display reports; `requires` on any other one counts as met. */
  known_caps?: string[];
  /** Settings the integration controls itself (key -> reason), shown read-only. */
  managed?: Record<string, string>;
  /** Legacy app: values may be strings so conditions compare them loosely. */
  legacy?: boolean;
}

/** What the dialog for generated sounds starts with: the voice of the display and phrases per language. */
export interface SpeechDefaults {
  engine_id: string | null;
  language: string;
  voice: string | null;
  phrases: Record<string, string[]>;
  wake_phrases: Record<string, string[]>;
  max_phrases: number;
}

/** Spoken phrases Home Assistant keeps until some of them are saved. */
export interface SpeechSet {
  set_id: string;
  clips: { name: string; data_b64: string }[];
  /** phrases the voice could not say */
  failed: string[];
}

/** What generated clips are used for. */
export type SpeechKind = "thinking" | "wake";

export interface SpeechSaveResult {
  results: Record<string, CommandResult>;
  /** clips on the displays */
  count: number;
  /** clips left out because the file would be too large */
  skipped: number;
}

export interface SettingsSetResult {
  settings: Settings;
  /** Keys the display does not know: nothing was written for them. */
  ignored?: string[];
}

/** Keys that are never copied between displays (IDs, names, ...). */
export const perDeviceKeys = (data: SettingsGetResult): Set<string> =>
  new Set([...data.per_device, ...data.schema.filter((d) => d.per_device).map((d) => d.key)]);

export interface DiffItem {
  key: string;
  current: unknown;
  new: unknown;
}

export interface SettingsExport {
  format: string;
  exported: string;
  device: { id: string; name: string; model?: string | null; fw?: string | null };
  settings: Settings;
}

export interface Profile {
  id: string;
  name: string;
  settings: Settings;
  created?: string;
  updated?: string;
  default: boolean;
  /** Files of file settings the profile uploads when it is applied (key -> file). */
  files?: Record<string, { name: string; size: number }>;
}

/** A file picked in the panel, sent base64 encoded. */
export interface FileUpload {
  name: string;
  data_b64: string;
}

/** Every setting a profile can hold (the schemas of the displays, or the rules of the current app). */
export interface ProfileSchema {
  schema: SettingDef[];
  per_device: string[];
  secret: string[];
}

export interface Backup {
  id: string;
  created: string;
  reason: string;
  name?: string | null;
  fw_version?: string | null;
  model?: string | null;
  settings: Settings;
}

export interface Speaker {
  id: string;
  name: string;
  person: string | null;
  samples: { id: string; kind: "wake" | "free"; source: "enrolled" | "claimed" | "learned"; audio: boolean }[];
}

/** What Home Assistant knows about a speaker, shared by all displays (all fields optional). */
export interface SpeakerProfile {
  calendar?: string;
  media_player?: string;
  language?: string;
  /** read to the voice assistant when this person speaks, at most 200 characters */
  notes?: string;
}

export interface SpeakerList {
  enabled: boolean;
  enrolling: boolean;
  model: string;
  speakers: Speaker[];
}

export interface RecentVoice {
  session: number;
  status: "identified" | "unknown";
  best_guess: string | null;
  score: number;
  at: number;
  text?: string;
}

/** Enrollment progress (`speaker.enroll`) or a recognised speaker (`event` "speaker"). */
export interface SpeakerMessage {
  type: string;
  speaker_id?: string;
  step?: number;
  total?: number;
  status?: string;
  prompt?: string;
  reason?: string;
}

export interface CommandResult {
  ok: boolean;
  data?: unknown;
  error?: string;
}

export interface ApplyResult {
  results: Record<string, DiffItem[]>;
  errors: Record<string, string>;
}

export interface Release {
  version: string;
  prerelease: boolean;
  published?: string | null;
}

export interface InstallerInfo {
  releases: Release[];
  profiles: Profile[];
  default_profile: string | null;
  dashboard_url: string | null;
}

export type StepStatus = "pending" | "running" | "done" | "failed";

/** Progress of one installer step; the extra fields depend on the step. */
export interface StepEvent {
  type: "step";
  step: string;
  status: StepStatus;
  error?: string;
  root?: boolean;
  /** root_check / check: Android API level of the display (null when unknown). */
  sdk?: number | null;
  version?: string | null;
  bytes?: number;
  legacy?: boolean;
  /** config_entry: the display was already configured and its entry was updated. */
  updated?: boolean;
  /** route_check: the system install the display takes (see SystemRoute). */
  method?: "gen1" | "gen2" | null;
  /** firmware: the shelly firmware of the display (version is the one this run uses) */
  installed?: string | null;
  /** ADB steps: the shell command (`running`) and the end of its output (`done`). */
  command?: string;
  output?: string;
  /** system_install failed: the error key that made the provisioning fall back to the plain install */
  reason?: string;
  /** system_install failed: the stock update check still waits so the next system install needs a restart first */
  reboot_needed?: boolean;
}

export interface InstallerDoneEvent {
  type: "done";
  entry_id?: string | null;
  /** Home Assistant device registry id (null until the entry has been set up). */
  device_id?: string | null;
  /** The display's own id. */
  display_id?: string;
  legacy?: boolean;
  name?: string;
}

export type InstallerEvent = StepEvent | InstallerDoneEvent | { type: "error"; error: string };

export interface ProvisionOptions {
  install_app: boolean;
  channel: "stable" | "beta";
  /** A specific release to install; null = the latest of `channel`. */
  version: string | null;
  /** Keep the stock Shelly app from covering Shelly Elevate (see post_install_commands). */
  disable_stock: boolean;
  profile_id: string | null;
  dashboard_url: string | null;
  /** System app (older models) or root install via the firmware update route (newer models); see adb/system.py. */
  system_install: boolean;
  /** Newer models: make Shelly Elevate the device owner instead of the stock app. */
  device_owner: boolean;
  /** Newer models: a pinned archive firmware version for the root route; null = Shelly's current firmware. */
  firmware_version: string | null;
  /** Newer models: the run may update the Shelly firmware when the display is behind Shelly's current one. */
  allow_firmware_update: boolean;
}

/** What `installer/upgrade_check` found (adb/system.py Route). */
export interface SystemRoute {
  sdk: number | null;
  /** gen1: adb root and /system/priv-app; gen2: the firmware update route; null: neither works. */
  method: "gen1" | "gen2" | null;
  gen2_script: boolean;
  stock_version: string | null;
  stock_installed: boolean;
  stock_enabled: boolean;
  app_installed: boolean;
  priv_app: boolean;
  device_owner: boolean;
}

export interface UpgradeCheckResult {
  host: string;
  route: SystemRoute;
}

export interface UpgradeOptions {
  device_owner: boolean;
  allow_firmware_update: boolean;
  firmware_version: string | null;
}

/** Firmware the newer-model install can use (installer/firmware_options). */
export interface FirmwareOptions {
  /** Shelly's current version, null when the update server could not be reached. */
  latest: string | null;
  /** The value that means "use the latest from Shelly". */
  default: string;
  /** Archived versions that can be pinned. */
  versions: string[];
}

export interface UpgradeDoneEvent {
  type: "done";
  entry_id: string;
  name?: string;
  version?: string;
}

export type UpgradeEvent = StepEvent | UpgradeDoneEvent | { type: "error"; error: string };

// revert to stock

/** What `revert/check` found on the display (see adb/steps.py RevertCheck). */
export interface RevertFindings {
  app_installed: boolean;
  /** A copy of the app in /system/priv-app. */
  priv_app: boolean;
  /** A startup script in /system (old root installs). */
  init_rc: boolean;
  stock_installed: boolean;
  stock_disabled: boolean;
  /** Disabled as root (`pm disable`); enabling it again needs root. */
  stock_disabled_by_root: boolean;
  /** Home activity of the stock app, e.g. "cloud.shelly.stargate/.MainActivity". */
  stock_home: string | null;
  /** The old ShellyElevate V1 app. */
  legacy_v1: boolean;
  /** Ultra Small Launcher (from the community wiki guide). */
  wiki_launcher: boolean;
  /** The display's Wi-Fi network was created by the app (uninstalling removes it). */
  wifi_by_app: boolean;
  /** The installer's APK is still in /data/local/tmp. */
  leftover_apk: boolean;
  /** adb root works (older models): a /system copy can be removed without su. */
  debuggable?: boolean;
  /** Shelly Elevate is the device owner: the role goes back to the stock app before the uninstall. */
  device_owner?: boolean;
  /** Shelly Elevate is still an active device admin, which also blocks the uninstall. */
  active_admin?: boolean;
  /** the shelly firmware of the display which the owner restore defaults to when archived */
  stock_version?: string | null;
}

export type RevertWarning =
  | "wifi_by_app"
  | "stock_needs_root"
  | "system_copy_needs_root"
  | "stock_missing"
  | "no_baseline"
  | "device_owner";

/** What is still there after the revert: the app, its /system copy, a disabled stock app. */
export type RevertRemaining = "app" | "system_copy" | "stock_disabled";

export interface RevertCheckResult {
  platform: { sdk: number | null; model: string | null; root: boolean };
  check: RevertFindings;
  warnings: (RevertWarning | string)[];
  /** The display's config entry, when it is set up in Home Assistant. */
  entry_id: string | null;
  name: string | null;
}

export interface RevertOptions {
  remove_entry: boolean;
  reboot: boolean;
  disable_adb: boolean;
  remove_wiki_launcher: boolean;
  accept_wifi_loss: boolean;
  allow_firmware_update: boolean;
  /** device owner restore: an archived version or latest and null keeps the version of the display when archived */
  firmware_version: string | null;
}

export interface RevertStepEvent extends StepEvent {
  /** verify: what could not be removed. */
  remaining?: RevertRemaining[];
}

export interface RevertDoneEvent {
  type: "done";
  remaining: (RevertRemaining | string)[];
  entry_removed: boolean;
  adb_disabled: boolean;
  warnings: (RevertWarning | string)[];
}

export type RevertEvent = RevertStepEvent | RevertDoneEvent | { type: "error"; error: string };

// --------------------------------------------------------------------------- api

const PREFIX = "shellyelevateintegration";

export class ElevateApi {
  /** Takes a getter because Home Assistant replaces the `hass` object on every state change. */
  constructor(private readonly getHass: () => HomeAssistant) {}

  get hass(): HomeAssistant {
    return this.getHass();
  }

  private ws<T>(type: string, params: Record<string, unknown> = {}): Promise<T> {
    return this.hass.callWS<T>({ type: `${PREFIX}/${type}`, ...params });
  }

  // devices / settings
  async devices(): Promise<DeviceSummary[]> {
    return (await this.ws<{ devices: DeviceSummary[] }>("devices")).devices;
  }

  settingsGet(entryId: string): Promise<SettingsGetResult> {
    return this.ws("settings/get", { entry_id: entryId });
  }

  settingsSet(entryId: string, changes: Settings): Promise<SettingsSetResult> {
    return this.ws("settings/set", { entry_id: entryId, changes });
  }

  /** Setting changes of one display as they happen (from Home Assistant or on the display). */
  subscribeSettings(entryId: string, callback: (changes: Settings) => void): Promise<UnsubscribeFunc> {
    return this.hass.connection.subscribeMessage<{ changes: Settings }>(
      (event) => callback(event.changes),
      { type: `${PREFIX}/settings/subscribe`, entry_id: entryId },
      { resubscribe: true },
    );
  }

  settingsExport(entryId: string, includeSecrets: boolean): Promise<SettingsExport> {
    return this.ws("settings/export", { entry_id: entryId, include_secrets: includeSecrets });
  }

  /** Results are keyed by the target's HA device id. */
  /**
   * `results` and `errors` are keyed by the target's HA device id. A target that failed (offline,
   * rejected) is in `errors` only; the others were still copied.
   */
  async settingsCopy(
    source: string,
    targets: string[],
    keys?: string[],
  ): Promise<{ results: Record<string, DiffItem[]>; errors: Record<string, string> }> {
    const params: Record<string, unknown> = { source, targets };
    if (keys?.length) params.keys = keys;
    const response = await this.ws<{ results: Record<string, DiffItem[]>; errors?: Record<string, string> }>(
      "settings/copy",
      params,
    );
    return { results: response.results, errors: response.errors ?? {} };
  }

  async command(
    entryIds: string[],
    action: string,
    params: Record<string, unknown> = {},
  ): Promise<Record<string, CommandResult>> {
    return (
      await this.ws<{ results: Record<string, CommandResult> }>("command", { entry_ids: entryIds, action, params })
    ).results;
  }

  // wake words: Home Assistant downloads them from GitHub and sends them to the display
  async wakeWordCatalog(entryId: string): Promise<WakeWordModel[]> {
    return (await this.ws<{ models: WakeWordModel[] }>("wake_words/catalog", { entry_id: entryId })).models;
  }

  async wakeWordInstall(entryId: string, model: WakeWordModel): Promise<string> {
    return (
      await this.ws<{ id: string }>("wake_words/install", { entry_id: entryId, source: model.source, path: model.path })
    ).id;
  }

  // sounds of the voice assistant
  speechDefaults(entryId: string): Promise<SpeechDefaults> {
    return this.ws("thinking/defaults", { entry_id: entryId });
  }

  speechGenerate(params: {
    engine_id: string;
    language: string | null;
    voice: string | null;
    phrases: string[];
  }): Promise<SpeechSet> {
    return this.ws("thinking/generate", params);
  }

  /** Use clips of a generated set (their positions in it) on displays. */
  speechSave(params: { entry_ids: string[]; kind: SpeechKind; set_id: string; clips: number[] }): Promise<SpeechSaveResult> {
    return this.ws("thinking/save", params);
  }

  /** One sound of a display as base64: a built-in one by id or the file of a setting (a random clip of a set). */
  async soundPreview(entryId: string, source: { sound: string } | { key: string }): Promise<string> {
    const { clips } = await this.ws<{ clips: string[] }>("thinking/preview", { entry_id: entryId, ...source });
    return clips[Math.floor(Math.random() * clips.length)];
  }

  /** Languages of a text-to-speech engine. */
  async ttsLanguages(engineId: string): Promise<string[]> {
    const { provider } = await this.hass.callWS<{ provider: { supported_languages?: string[] } }>({
      type: "tts/engine/get",
      engine_id: engineId,
    });
    return provider.supported_languages ?? [];
  }

  // speakers (the speaker.* commands of a display run through `command`)
  async speakerCommand<T>(entryId: string, action: string, params: Record<string, unknown> = {}): Promise<T> {
    const result = (await this.command([entryId], action, params))[entryId];
    if (!result?.ok) throw new Error(result?.error ?? "The display did not answer");
    return result.data as T;
  }

  subscribeSpeakers(entryId: string, callback: (message: SpeakerMessage) => void): Promise<UnsubscribeFunc> {
    return this.hass.connection.subscribeMessage<SpeakerMessage>(callback, {
      type: `${PREFIX}/speakers/subscribe`,
      entry_id: entryId,
    });
  }

  async speakersCopy(source: string, speakerId: string, targets: string[]): Promise<Record<string, CommandResult>> {
    return (
      await this.ws<{ results: Record<string, CommandResult> }>("speakers/copy", {
        source,
        speaker_id: speakerId,
        targets,
      })
    ).results;
  }

  /** Profiles by speaker id; profiles of speakers no display has any more are dropped. */
  async speakerProfiles(): Promise<Record<string, SpeakerProfile>> {
    return (await this.ws<{ profiles: Record<string, SpeakerProfile> }>("speakers/profiles")).profiles;
  }

  async speakerProfileSet(speakerId: string, profile: SpeakerProfile): Promise<SpeakerProfile> {
    return (await this.ws<{ profile: SpeakerProfile }>("speakers/profile_set", { speaker_id: speakerId, ...profile })).profile;
  }

  // dashboard login
  haLoginConfig(): Promise<HaLoginConfig> {
    return this.ws("ha_login/config");
  }

  haLoginSetDefault(userId: string | null): Promise<{ default_user_id: string | null }> {
    return this.ws("ha_login/set_default", { user_id: userId });
  }

  /** Log the dashboards in (`login`) or out; keyed by entry id. */
  async haLogin(entryIds: string[], login: boolean): Promise<Record<string, HaLoginResult>> {
    return (await this.ws<{ results: Record<string, HaLoginResult> }>(login ? "ha_login/login" : "ha_login/logout", {
      entry_ids: entryIds,
    })).results;
  }

  // backups
  /** Keyed by the display's own id (store key), not the HA device id. */
  async backupsList(entryId?: string): Promise<Record<string, Backup[]>> {
    return (await this.ws<{ backups: Record<string, Backup[]> }>("backups/list", entryId ? { entry_id: entryId } : {}))
      .backups;
  }

  async backupsCreate(entryId: string, name?: string): Promise<Backup> {
    return (await this.ws<{ backup: Backup }>("backups/create", name ? { entry_id: entryId, name } : { entry_id: entryId }))
      .backup;
  }

  async backupsDiff(entryId: string, backupId: string, sourceDisplayId?: string): Promise<DiffItem[]> {
    const params: Record<string, unknown> = { entry_id: entryId, backup_id: backupId };
    if (sourceDisplayId) params.source_device_id = sourceDisplayId;
    return (await this.ws<{ diff: DiffItem[] }>("backups/diff", params)).diff;
  }

  async backupsRestore(entryId: string, backupId: string, keys?: string[], sourceDisplayId?: string): Promise<DiffItem[]> {
    const params: Record<string, unknown> = { entry_id: entryId, backup_id: backupId };
    if (keys) params.keys = keys;
    if (sourceDisplayId) params.source_device_id = sourceDisplayId;
    return (await this.ws<{ changes: DiffItem[] }>("backups/restore", params)).changes;
  }

  async backupsDelete(displayId: string, backupId: string): Promise<void> {
    await this.ws("backups/delete", { device_id: displayId, backup_id: backupId });
  }

  // profiles
  profilesList(): Promise<{ profiles: Profile[]; default: string | null }> {
    return this.ws("profiles/list");
  }

  profilesSchema(): Promise<ProfileSchema> {
    return this.ws("profiles/schema");
  }

  async profilesSave(params: {
    name: string;
    profile_id?: string;
    settings?: Settings;
    from_entry_id?: string;
    keys?: string[];
    make_default?: boolean;
    /** New content of file settings. */
    files?: Record<string, FileUpload>;
  }): Promise<string> {
    const clean = Object.fromEntries(Object.entries(params).filter(([, v]) => v !== undefined));
    return (await this.ws<{ profile_id: string }>("profiles/save", clean)).profile_id;
  }

  async profilesDelete(profileId: string): Promise<void> {
    await this.ws("profiles/delete", { profile_id: profileId });
  }

  async profilesSetDefault(profileId: string | null): Promise<void> {
    await this.ws("profiles/set_default", { profile_id: profileId });
  }

  /**
   * dry_run: `results` maps entry_id -> diff; otherwise entry_id -> applied changes. Displays
   * that failed are in `errors` (entry_id -> message) and not in `results`.
   */
  async profilesApply(profileId: string, entryIds: string[], dryRun: boolean): Promise<ApplyResult> {
    const res = await this.ws<{ results?: Record<string, DiffItem[]>; errors?: Record<string, string> }>(
      "profiles/apply",
      { profile_id: profileId, entry_ids: entryIds, dry_run: dryRun },
    );
    return { results: res.results ?? {}, errors: res.errors ?? {} };
  }

  // installer
  installerInfo(): Promise<InstallerInfo> {
    return this.ws("installer/info");
  }

  subscribeProvision(
    host: string,
    options: ProvisionOptions,
    callback: (event: InstallerEvent) => void,
  ): Promise<UnsubscribeFunc> {
    return this.hass.connection.subscribeMessage<InstallerEvent>(
      callback,
      {
        type: `${PREFIX}/installer/provision`,
        host,
        ...options,
        profile_id: options.profile_id || null,
        dashboard_url: options.dashboard_url?.trim() || null,
      },
      { resubscribe: false },
    );
  }

  // system install of an installed display
  upgradeCheck(entryId: string): Promise<UpgradeCheckResult> {
    return this.ws("installer/upgrade_check", { entry_id: entryId });
  }

  firmwareOptions(): Promise<FirmwareOptions> {
    return this.ws("installer/firmware_options", {});
  }

  /** Runs the upgrade; unsubscribing cancels it (the backend still cleans up the display). */
  subscribeUpgrade(
    entryId: string,
    options: UpgradeOptions,
    callback: (event: UpgradeEvent) => void,
  ): Promise<UnsubscribeFunc> {
    return this.hass.connection.subscribeMessage<UpgradeEvent>(
      callback,
      { type: `${PREFIX}/installer/upgrade`, entry_id: entryId, ...options },
      { resubscribe: false },
    );
  }

  // revert
  revertCheck(host: string): Promise<RevertCheckResult> {
    return this.ws("revert/check", { host });
  }

  /** Runs the revert; unsubscribing cancels it. */
  subscribeRevert(host: string, options: RevertOptions, callback: (event: RevertEvent) => void): Promise<UnsubscribeFunc> {
    return this.hass.connection.subscribeMessage<RevertEvent>(
      callback,
      { type: `${PREFIX}/revert/run`, host, ...options },
      { resubscribe: false },
    );
  }
}

/** Human readable message of a websocket error / exception. */
export const errorMessage = (err: unknown): string => {
  if (!err) return "Unknown error";
  if (typeof err === "string") return err;
  if (typeof err === "object") {
    const e = err as { message?: unknown; error?: unknown; code?: unknown };
    if (typeof e.message === "string" && e.message) return e.message;
    if (typeof e.error === "string" && e.error) return e.error;
    if (typeof e.code === "string") return e.code;
  }
  return String(err);
};

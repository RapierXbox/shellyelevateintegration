/** Changing the settings of several displays at once: comparing them and finding what cannot be shared. */
import { type DeviceSummary, type SettingDef, type Settings, type SettingsGetResult, deviceName, perDeviceKeys } from "./api";
import { formatValue } from "./ui";

/** Settings of the further displays, or why they could not be read. */
export type GroupData = Record<string, SettingsGetResult | { error: string }>;

const isRead = (data: GroupData[string] | undefined): data is SettingsGetResult => !!data && "schema" in data;

const defOf = (data: SettingsGetResult, key: string): SettingDef | undefined => data.schema.find((d) => d.key === key);

/** An unset setting has its default; legacy displays may report values as strings. */
const equal = (data: SettingsGetResult, key: string, value: unknown): boolean => {
  const own = data.settings[key] ?? defOf(data, key)?.default;
  if (JSON.stringify(own) === JSON.stringify(value)) return true;
  return !!data.legacy && own != null && value != null && String(own) === String(value);
};

/** Whether a display takes this value: it knows the setting and, for an enum, the option. */
const accepts = (data: SettingsGetResult, key: string, value: unknown): boolean => {
  const def = defOf(data, key);
  if (!def) return false;
  return def.type !== "enum" || !def.options?.length || def.options.some((o) => String(o.value) === String(value));
};

export interface GroupNote {
  /** some display has another value */
  differs: boolean;
  text: string[];
}

/** How a setting of the further displays compares with `value` on the selected one. */
export const groupNote = (
  group: GroupData,
  devices: DeviceSummary[],
  def: SettingDef,
  value: unknown,
  secret: boolean,
): GroupNote => {
  const other: string[] = [];
  const lacking: string[] = [];
  for (const [id, data] of Object.entries(group)) {
    if (!isRead(data)) continue;
    const name = deviceName(devices, id);
    if (!defOf(data, def.key)) lacking.push(name);
    else if (!equal(data, def.key, value)) {
      const own = data.settings[def.key] ?? defOf(data, def.key)?.default;
      const label = def.options?.find((o) => String(o.value) === String(own))?.label;
      other.push(secret ? name : `${name}: ${label ?? formatValue(own)}`);
    }
  }
  return {
    differs: other.length > 0,
    text: [
      ...(other.length ? [`Different on ${other.join(", ")}`] : []),
      ...(lacking.length ? [`Not available on ${lacking.join(", ")}`] : []),
    ],
  };
};

/** Why a setting cannot be changed for the whole group, or "". */
export const groupLock = (group: GroupData, devices: DeviceSummary[], own: SettingsGetResult, key: string): string => {
  if (perDeviceKeys(own).has(key)) return "Differs per display, change it on one display at a time";
  for (const [id, data] of Object.entries(group)) {
    if (!isRead(data)) continue;
    if (perDeviceKeys(data).has(key)) return "Differs per display, change it on one display at a time";
    if (data.managed?.[key]) return `${deviceName(devices, id)}: ${data.managed[key]}`;
  }
  return "";
};

/** Split changes into what a further display takes and the keys it does not. */
export const changesFor = (data: GroupData[string] | undefined, changes: Settings): { send: Settings; skipped: string[] } => {
  if (!isRead(data)) return { send: changes, skipped: [] };
  const own = perDeviceKeys(data);
  const send: Settings = {};
  const skipped: string[] = [];
  for (const [key, value] of Object.entries(changes)) {
    if (accepts(data, key, value) && !own.has(key) && !data.managed?.[key]) send[key] = value;
    else skipped.push(key);
  }
  return { send, skipped };
};

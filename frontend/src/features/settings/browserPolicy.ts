/** The browser extension's managed settings (extension/schema.json) as text to copy for
 * one device: JSON, Group Policy registry values, and an Intune platform script. */

export interface ManagedSettings {
  server_url: string;
  token: string;
  /** Left out when empty. */
  user: string;
  /** Left out when empty. */
  device: string;
}

/** Placeholders shown until a token is made; the real token is shown once, then never. */
export const TOKEN_PLACEHOLDER = "<this device's token>";
export const DEVICE_PLACEHOLDER = "<device name>";
export const USER_PLACEHOLDER = "<the person's work account>";

function entries(v: ManagedSettings): [string, string][] {
  const out: [string, string][] = [
    ["server_url", v.server_url],
    ["token", v.token],
  ];
  if (v.user) out.push(["user", v.user]);
  if (v.device) out.push(["device", v.device]);
  return out;
}

export function managedJson(v: ManagedSettings): string {
  return JSON.stringify(Object.fromEntries(entries(v)), null, 2);
}

/** REG_SZ values under each browser's managed settings key (Group Policy Preferences). */
export function registryText(v: ManagedSettings, keys: string[]): string {
  const values = entries(v).map(([k, val]) => `    ${k.padEnd(11)} REG_SZ  ${val}`);
  return keys.map((key) => [key, ...values].join("\n")).join("\n");
}

/** A PowerShell platform script (run as system) writing the same values. Values are
 * single-quoted with every quote PowerShell accepts there doubled (the plain quote and the
 * curly ones, U+2018 to U+201B), so a device name is never run as code. */
export function intuneScript(v: ManagedSettings, keys: string[]): string {
  const q = (s: string) => `'${s.replace(/['\u2018-\u201B]/g, (c) => c + c)}'`;
  const values = entries(v)
    .map(([k, val]) => `  ${k} = ${q(val)}`)
    .join("\n");
  const paths = keys.map((k) => `  ${q(k.replace(/^HKLM\\/, "HKLM:\\"))}`).join(",\n");
  return [
    `$values = [ordered]@{\n${values}\n}`,
    `foreach ($key in @(\n${paths}\n)) {`,
    "  if (-not (Test-Path $key)) { New-Item -Path $key -Force | Out-Null }",
    "  foreach ($name in $values.Keys) {",
    "    New-ItemProperty -Path $key -Name $name -Value $values[$name] -PropertyType String -Force | Out-Null",
    "  }",
    "}",
  ].join("\n");
}

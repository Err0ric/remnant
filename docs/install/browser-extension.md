# Browser extension: force-install with Group Policy or Intune

The browser extension records how people use AI websites in Chrome and Edge, as metadata only: which catalog AI site, for how long, how many prompts and how long they were, the names, types, and sizes of uploaded files, and paste sizes. It never records prompt or pasted text, file contents, page titles, or addresses beyond the site's host (ADR-0056; what it records and why is in `extension/README.md`). Its rows show the browser's own report and never replace DNS, proxy, or firewall rows.

This server builds and signs the extension for this install: its manifest names this server and the AI website hosts of the current AI service catalog, so it runs on those sites and no others. Managed browsers install it and fetch updates from this server by policy; there is no web store listing. A change to the catalog gives a new version on the next update check.

**Status:** the policy steps below follow Chrome's and Edge's published enterprise policies. They are not yet tested on a managed client; run the checks in step 6 on one machine before a fleet.

## Before you start

- **The server's address.** Browsers fetch the extension from `server.public_url` (for example `https://siem.example.com:8443`); set it in `config/app.yaml` if people reach the server by a name other than its first public name. The update URL is that address plus `/browser/extension/update.xml`.
- **A trusted certificate.** Chrome and Edge fetch the update URL with the machine's own certificate store and never ask. With the server's generated self-signed certificate, deploy that certificate to the machines' Trusted Root store first (Group Policy: Computer Configuration > Windows Settings > Security Settings > Public Key Policies; Intune: a Trusted certificate profile), or use a certificate from your own CA (`docs/install/tls.md`).
- **Managed machines.** On Windows, Chrome and Edge install an extension from outside their stores only on machines joined to a domain or enrolled in device management. Unmanaged machines ignore the policy.
- **An administrator account.** The steps below use **Settings > Browser extension**, which only administrators see. Examples use `https://siem.example.com:8443` for the server.

**Without the page:** the same values come from the API with an administrator's API token (your account page, **CLI and API tokens**): `GET /api/browser-extension` for the id and policy values, and `GET`, `POST {"name": "<device>"}`, and `DELETE .../<token_id>` on `/api/sources/<source>/otlp-tokens` to list, create, and revoke device tokens.

## 1. The source and one token per device

Add a source: **Sources > Add source**, **Reads from: Browser extension**, Source ID for example `browser`. It is parsed by the `browser_ai` template.

Then make one token per device, named after the device: **Settings > Browser extension**, **Device name** (for example `ws-0042`), **Person** (the work account of the person who uses the device, for example `judy@example.com`; leave it empty on a shared device), **Create device token**. The token is shown once, with that device's managed settings filled in to copy (step 3 or 4); after **Done** it is never shown again. Each create and revoke is audited (`source.otlp_token`, with the administrator's id, never the token).

**Why one per device (ADR-0056 row 5, T97).** Anyone who can sign in to a device can read its token in `chrome://policy`, and with it post a record naming anyone. With a token per device, a leaked token speaks for one machine only, every record carries the token it came with, and revoking it stops that one device while the rest keep sending. A token per device group works (the receiver takes any enabled token of the source), but one leak then speaks for the whole group and revoking it stops the whole group. Use per-group tokens only where your tool cannot set a value per device, and keep the groups small.

## 2. The extension id and policy values

**Settings > Browser extension**, **Policy values**, each with a Copy link. The first time the page opens it generates the signing key (audited `browser_extension.key_create`); later visits show the same id. The values (the API answer's field names):

| Field | Example | Use |
|---|---|---|
| `extension_id` | `abcdefghijklmnopabcdefghijklmnop` | Fixed for this install: it comes from the signing key |
| `update_url` | `https://siem.example.com:8443/browser/extension/update.xml` | The forcelist entry's second half |
| `version` | `1.0.326.30600` | The current build: the extension's major and minor version, then the build's UTC day since 2026-01-01 and its 2-second slot of that day, so a later build always has a higher version, also after a restore |
| `policies` | per browser: `forcelist_key`, `forcelist_value` (`<id>;<update URL>`), `settings_key`, `private_mode_value` | What steps 3 and 4 set; the page shows the force-install and private window values, and puts `settings_key` into the managed settings |

The key is kept in the server's database, encrypted with the install key `data/.key`, and is never shown or logged. Keep backups with the key (the default): after a restore without it, the stored signing key cannot be opened. Nothing is served until an administrator opens the page again, which makes a new key (audited `browser_extension.key_replace`) and so a new id: every forcelist and managed settings path must then change. Ids listed in `browser.extension_ids` keep sending meanwhile; the old id's devices are refused until they get the new build. A new data folder also gives a new key.

## 3. Group Policy

Load the Chrome and Edge ADMX templates (from Google's Chrome Enterprise bundle and Microsoft's Edge policy files) into the Central Store, then in a GPO linked to the computers:

| Setting | Chrome | Edge |
|---|---|---|
| Force-install | **Google Chrome > Extensions > Configure the list of force-installed apps and extensions** (`ExtensionInstallForcelist`): add `<id>;<update URL>` | **Microsoft Edge > Extensions > Control which extensions are installed silently** (`ExtensionInstallForcelist`): the same value |
| Private windows off | **Google Chrome > Incognito mode availability** (`IncognitoModeAvailability`): **Incognito mode disabled** (1) | **Microsoft Edge > Configure InPrivate mode availability** (`InPrivateModeAvailability`): **InPrivate mode disabled** (1) |

Optional, after a catalog change you want everywhere: **Extension management settings** (`ExtensionSettings`, both browsers) with `{"<id>": {"minimum_version_required": "<version>"}}` turns off an older copy until it updates (T98). Policy can set a minimum version, never pin one: the update URL decides the version.

A force-installed extension does not run in private windows, so turning them off is what keeps that use visible (T99); DNS, proxy, and firewall rows still count either way.

**Managed settings** (`server_url`, `token`, and optionally `user` and `device`) are registry values the extension reads as policy; the page's **Group Policy (registry values)** block lists them for the device just created. Set them with **Computer Configuration > Preferences > Windows Settings > Registry**, one item per value, type `REG_SZ`, under the `settings_key` from step 2:

```
HKLM\SOFTWARE\Policies\Google\Chrome\3rdparty\extensions\<id>\policy
    server_url  = https://siem.example.com:8443
    token       = <this device's token>
    device      = ws-0042
HKLM\SOFTWARE\Policies\Microsoft\Edge\3rdparty\extensions\<id>\policy
    (the same values)
```

For a token per device, give the `token` item **Item-level targeting > Computer Name** = that device; `server_url` can apply to all. Set `user` to the person who uses the device: it wins over the browser profile's own signed-in account (D289), so a personal account in the profile never names a person. Leave it out on a shared device, where the profile's account is used. Until `server_url` and `token` are both set, the extension records and sends nothing.

## 4. Intune

- **Force-install and private windows:** a **Settings catalog** profile for Windows: Google Chrome > Extensions > *Configure the list of force-installed apps and extensions*, Google Chrome > *Incognito mode availability*; Microsoft Edge > Extensions > *Control which extensions are installed silently*, Microsoft Edge > *Configure InPrivate mode availability*. Values as in step 3. If your tenant's catalog lacks the Chrome settings, ingest Chrome's ADMX with a custom OMA-URI profile (`./Device/Vendor/MSFT/Policy/ConfigOperations/ADMXInstall/Chrome/Policy/ChromeAdmx`) and set the policies through their OMA-URIs.
- **Managed settings:** the `3rdparty` registry values of step 3. The simplest way is a **Platform script** (PowerShell, run as system) assigned to the device's group, writing the values with `New-ItemProperty`: the page's **Intune (platform script, run as system)** block is that script for the device just created. For a token per device, use one script per device (or a group per device during a pilot); per device group tokens need only one script per group (see step 1 for the trade-off).

## 5. Revoke a device

**Settings > Browser extension**, **Device tokens**: **Revoke** on the device's row, then **Revoke** again to confirm. That device's extension is refused from its next send; it keeps its records and tries again once an hour, or at once when its managed settings change, and is refused each time until it has a valid token. Other devices keep sending. Remove the device's `token` value from policy as well.

## 6. Check it

On one machine, after a policy refresh (`gpupdate /force`, or an Intune sync), then a browser restart:

1. `chrome://policy` (or `edge://policy`): `ExtensionInstallForcelist` and `IncognitoModeAvailability` (`InPrivateModeAvailability`) show **OK**, and under the extension's id, `server_url` and `token` are listed.
2. `chrome://extensions` (or `edge://extensions`): the extension is there, **Installed by your administrator**, with the version from step 2. No install after a few minutes: open the update URL in that browser; a certificate warning means the certificate is not yet trusted (Before you start).
3. Open a catalog AI site for a minute and send a prompt. Within about 5 minutes the device's row under **Device tokens** shows a last seen time and the device name, and a search of the source shows the prompt (count and length only).

## Rolling back

- **Stop the extension:** remove its forcelist entry (Group Policy or Intune). Browsers uninstall a force-installed extension at their next policy refresh. Then revoke the source's tokens (step 5) and remove the `3rdparty\extensions\<id>` registry keys. Records already received stay, as the browser's report.
- **Turn private windows back on:** set `IncognitoModeAvailability` and `InPrivateModeAvailability` back to **Not configured**.
- **Go back to an earlier server version:** `docs/install/` (`update-systemd.sh --rollback`, or the previous image). A version without the extension build no longer serves the update URL, so installed extensions keep the version they have; a version without the browser receiver as well refuses their records, which they then drop. The signing key stays in the database, so the same id comes back when you update again.

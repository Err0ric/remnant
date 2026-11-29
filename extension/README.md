# Browser extension (ADR-0056)

A Manifest V3 extension for Chrome and Edge that records how AI websites are used, as metadata only. Plain files, loadable as they are: no build step and no dependencies.

## What it records

On the AI websites in the AI service catalog only (the hosts in `manifest.json`):

- **Visit**: the site's host, start, end, and the seconds the tab was visible and focused. A tab left open is reported each hour it was used.
- **Prompt**: one per send (Enter without Shift in the composer, or a send button outside a dialog), with the composer's length in characters, read at that moment. The composer is the visible text box the person last focused or typed in. It counts only when the composer then empties (or is removed) within 1.5 seconds, so Enter in a box that keeps its text, or while sending is blocked, is not a prompt.
- **Upload**: a file chosen, dropped, or pasted: each file's name, type by extension, and size.
- **Paste**: the pasted text's length in characters.

Each record also carries the person: the managed `user` (the work account) when set, else the account the browser profile is signed in with; the managed `device` name, and the extension's version.

## What it never records

Prompt or pasted text, file contents, keystrokes (only Enter is looked at, to see a send), page content or titles, the address beyond its host (no path or query), cookies, and anything on other websites. The service worker builds each record from named fields only, so nothing else can reach the server. The tests in `tests/` check each of these with fakes of `chrome.*` and the page; run them with `node --test "extension/tests/*.test.mjs"`.

## Permissions

| Permission | Why |
|---|---|
| `storage` | The managed settings (`schema.json`) and the offline queue (at most 5,000 records, oldest dropped) |
| `alarms` | Sending every 5 minutes, at a random offset per browser |
| `identity`, `identity.email` | The profile's signed-in account when no managed `user` is set, through `chrome.identity.getProfileUserInfo` only. That call needs both: `identity` makes `chrome.identity` available and `identity.email` lets it return the email. No other `chrome.identity` call is made |
| Host permissions and the content script | The catalog's AI website hosts and their subdomains, over HTTPS, and nothing else |

No `tabs`, `webRequest`, `cookies`, `scripting`, `history`, or `<all_urls>`.

## Settings and sending

Administrators deploy it by policy (force-installed, with managed storage: `server_url`, `token`, and optionally `user` and `device`), as `docs/install/browser-extension.md` shows. The server builds and signs it per install (`app/ai/browser_extension.py`): the built manifest adds the server's own origin to `host_permissions` (not to the content script), the update URL, and a version per build; the hosts here are the shipped catalog's. Without `server_url` and `token` it records nothing. Records go to `<server_url>/browser/v1/events` with the device's token as a bearer token and no cookies, at most 500 and 60 KB per request, retried with backoff while offline. If the receiver refuses a request as invalid (400 or 413), it is split in halves down to the one record refused, which alone is dropped. After a 401 or 403 (a revoked token, or the source turned off) it keeps the queue and tries again once an hour, or at once when the managed settings change.

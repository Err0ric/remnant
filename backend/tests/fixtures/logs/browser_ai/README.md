# browser_ai fixtures

| | |
|---|---|
| Source product | The browser extension for Chrome and Edge, 1.0.0 (ADR-0056), not built yet: records in the shape its receiver accepts |
| Collector shape | JSON lines as `POST /browser/v1/events` stores them (`app/ingest/browser.py`), one record per line, unknown fields dropped |
| Generator | `scripts/fixtures/browser_ai.py` (seed 56), through the receiver's own models |
| Values | Synthetic `example.com` people (some reports name no one), invented device names and token ids, RFC 5737 addresses, AI hosts from the catalog |

Sixty records in turn: visits (start, end, active seconds), prompts (count and total characters), uploads (count, total bytes, file names, types, sizes), and pastes (count and total characters). Some inputs carried a page title, text, or file content and a full address; the models dropped the first three and cut the address to its host. Pathological lines cover a very long host and account, a bad time with a wrong type, a list and an object where text belongs, a null file name, nulls, binary garbage of more than 10 KB, and broken JSON.

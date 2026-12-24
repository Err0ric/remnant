# AI usage Activity's answer before its hour-row queries read the kept observations once

| | |
|---|---|
| Source product | None: the answer of `GET /api/ai/activity` on the test lab of `tests/integration/test_activity_answer.py` (its fixture logs plus generated DNS, User-ID, VPN, logon, DHCP, sign-in, firewall, CEF, and hook lines) |
| Values | Synthetic. The lab's clock is pinned to 2026-10-10 12:00 UTC |
| Made with | `activity_answer()` of that test module, run on `origin/main` at `e9a014c0`, before the AI rollup's kept address observations were read once per query; `total_rows` added when the answer gained it (ADR-0058 numbers row 10), and `judged_from` removed when Volume outlier came to be judged per row (owner, 2026-12-06), every other field checked unchanged |
| Used by | `tests/integration/test_activity_answer.py` |

`activity_answer.json`: per viewer (`admin`, the analyst `ana`) and window (1, 7, and 30
days), the whole answer: panels, services, approval, rows with their match fields and
flags, and the counts. A change meant to alter Activity's numbers makes it again the same
way and says why in its PR.

# Health's answer before its hourly read moved

| | |
|---|---|
| Source product | None: the answer of `GET /api/overview` on the test lab of `tests/integration/test_health_answer.py` (its fixture logs plus four generated sources) |
| Values | Synthetic. The lab's clock is pinned to 2026-10-10 12:00 UTC |
| Made with | `health_answer()` of that test module, run on `origin/main` at `c05a8627`, before ADR-0058 PR 3 moved the read into `app.search.volume` |
| Used by | `tests/integration/test_health_answer.py` |

`overview_answer.json`: per viewer (`admin`, the analyst `ana`), the Overview fields its
hourly volume feeds (hours, volume with gaps, totals, the baseline comparison, the source
summary) and each source's condition. A change meant to alter Health's numbers makes it
again the same way and says why in its PR.

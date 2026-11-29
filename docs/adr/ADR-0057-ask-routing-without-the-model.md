# ADR-0057: Ask routing without the model when code read everything

Status: **Accepted** 2026-11-21 by the owner (answers of 2026-11-21 (2), item 3): "code picks the query only when exactly one clearly matches and every value is read by code; otherwise the model". Item 5 of the batch order of 2026-11-19. Amends ADR-0042 slice 1b (SPEC 7.3, Ask routing).

## Context

Ask routes a data question to a library query (ADR-0042 slice 1b). Since 2026-11-08 code picks the query with no model call when one query's reviewed example question has exactly the question's words, but only for queries without parameters: any query with a parameter (an address, a person) went to the routing model, which on the owner's CPU-only local model takes about 35 s, even when the question names the one address the query needs. Code already reads addresses, emails, machine names, and known people from the question (`find_entities`).

## Decision

| # | Topic | Decision | Why |
|---|---|---|---|
| 1 | When code routes | Exactly one candidate has a reviewed `ask` example whose words equal the question's (synonyms, stop words, time words, and named entities set aside; the rule of 2026-11-08), the question is not shaped like general guidance, and code read every parameter that query needs (row 2). Anything else goes to the routing model as before | "Clearly matches" is the rule that has never picked a wrong query on the eval suites; "every value read by code" leaves nothing for a model to guess |
| 2 | Every value read by code | A parameter named `ip` or `person` takes the one address or person the question names (`FILLS` in `search/ask_route.py`); none, or two or more, and the model decides. Any other parameter must be optional (empty by default, so it narrows nothing); a parameter with a sample default (such as `company_domain`) goes to the model | A missing name must never run a query for everyone ("Which tools does alice use?" when alice is not a known person) or for a sample value |
| 3 | Filters | Every named entity stays an exact filter (bound by code) wherever the output has a column of its kind. One the output cannot filter on is accepted only when a parameter of its own kind holds exactly its value (`taken`), in the code and the model paths alike; a value in another parameter never stands in for it. Where the output has the entity's column and the parameter holds exactly a value the question named as that kind, a parameter of its kind with an empty default is left empty (a value code did not read keeps narrowing), so the library's own looser match (a substring for a person) never drops a linked account before the exact filter | `who_had_ip` has no address column: before, naming the address stopped it from running |
| 4 | The label | The answer's routing line reads "From the query library: <name>, matched without the model"; How I got this keeps "A data question, matched to the library without the model". `RouteOut.by` stays `library`, `call_ids` empty, audited as an Ask with no model call | The owner's wording; people see when no model chose the query |
| 5 | Tests | Every reviewed example of every library query either routes to that query or goes to the model, never to another query (`test_ask_code_routing.py`) | One test guards the whole library as it grows |

## Consequences

- Questions such as "Who had this IP address 10.20.1.7?" or "What tools did the agent use for dana@example.com?" answer in about a second with no model call.
- No new tool, no new data sent anywhere: this removes a model call (ATLAS: fewer AML.T0051.001 and AML.T0057 exposures for these questions; no new threat row).
- A question code cannot settle behaves exactly as before.

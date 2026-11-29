# paloalto_threat fixtures

| | |
|---|---|
| Source product | Palo Alto Networks PAN-OS 10.2 and 11.x, THREAT log |
| Collector shape | Syslog server profile, BSD and IETF formats |
| Generator | `scripts/fixtures/starter_pack.py paloalto_threat` (seed per template) |
| Field order | PAN-OS syslog field descriptions (docs.paloaltonetworks.com, PAN-OS 11.0, and 10.2 for traffic) |
| Values | Serial 012345678901, device pa-fw01, RFC 1918 and RFC 5737 addresses, invented users |

Lines carry 0, 20, or 40 extra trailing columns, as newer releases add them. The template keeps those in `_extra` without marking the line partial. Quoted cells with embedded commas are included. URL Filtering rows (subtype `url`, 25 of the 60 lines) carry the URL as the firewall writes it, host and path with no scheme: a bare host and path, a query with a comma, `host:port`, and a host with a trailing dot. The template gives the host as `dst_endpoint_hostname` for those rows only; the other subtypes keep a value in the same field that names no host for the template. Pathological lines: 9,000 commas, an unterminated quote, impossible dates and ports, and a truncated line.

Firewalls in three zones: every third line is from a UTC firewall with no high-resolution timestamp, the others from Pacific (America/Los_Angeles) and India (Asia/Kolkata, +05:30) firewalls whose Generated Time is local and whose high-resolution timestamp carries the offset. expected.jsonl holds the true UTC time for each (D85).

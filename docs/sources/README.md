# Getting more data in

For an install that already runs and reads one source, and now wants the rest: the firewall's other log types, Windows sign-ins, DNS, and Linux sign-ins. Each section gives the setting on the sending device, what the collector needs, the source to add in Remnant, the pages the data shows up on, and how to check that it is arriving.

Every example value is made up: `192.0.2.10` is the collector, `198.51.100.0/24` is your network, names end in `example.com`.

## How logs reach Remnant

```
device  ->  collector (rsyslog, syslog-ng, or Vector)  ->  files in a folder  ->  Remnant reads the folder
```

Remnant reads files. A collector receives syslog and writes one folder per sender under `/var/log/remote`. Set one up once from [the collector guides](../ingest/README.md); the sections below only say what differs per source. With no collector, a **Syslog listener** source receives the same lines directly ([syslog-listener.md](../install/syslog-listener.md)).

| Collector | Files it writes | Notes for this guide |
|---|---|---|
| rsyslog | `/var/log/remote/<sender address>/<program>.log` | Rewrites each line as RFC 5424. Palo Alto firewalls must send the **IETF** format (see the firewall section) |
| syslog-ng | `/var/log/remote/<sender address>/<program>.log` | Rewrites each line as RFC 5424. Knows the Palo Alto format in both forms |
| Vector | `/var/log/remote/<sender address>/syslog.log` | Writes each line exactly as received |
| Syslog listener | none, Remnant receives the line | Stores each line exactly as received |

Then, once, in Remnant:

1. Make the folder readable by the server and allowed: Docker, `LOGS_DIR=/var/log/remote` in `.env` (mounted read-only at `/logs`); without Docker, `APP__PATHS__ALLOWED_ROOTS=/var/log/remote`. The collector guides cover the file group.
2. **Settings > Sources and connectors > Discover**, enter the folder, **Scan folder**. Discover groups the files by sender and file name and suggests a parser for each group. Accept the groups you want.
3. Or add one source by hand: **Add source**, **A file or folder on this server**, the folder, **File pattern** `**/*.log`, parser **Automatic: pick a template per line**. Automatic sends each line to the template that recognizes it, so one source can cover a whole sender.

A source's folder and pattern cannot be edited later, and a source that is deleted and added again reads its files from the start. Choose them once ([Rotating log files](../ingest/README.md#rotating-log-files)).

## Check that it is arriving

The same three checks work for every source below.

1. **Health > Sources**. One row per source: its status, a line of events per hour over 24 hours, **Peak**, **24 hours**, **Per minute**, and **Last received**. A working source says **Flowing**, **Per minute** is above zero while the device is busy, and **Last received** is within the last minute or two. **Never sent** means no line has arrived: check the device's setting, the network path to port 514, and the collector's folder. **Needs attention** says why under the status (not read yet, a file still being written, reading behind).
2. **Settings > Sources and connectors**. Under an Automatic source's name, **Parsed by** lists the templates its lines went to, with counts. The template named in the section below should lead. A large `generic_syslog` share means lines arrive but no template recognizes them: see [When lines are parsed as generic](#when-lines-are-parsed-as-generic).
3. **Logs**, SQL mode, read-only. What arrived in the last hour, by template:

```sql
SELECT source_id, template_id, parse_status, count(*) AS lines, max(time) AS newest
FROM events
WHERE time_observed >= now() - INTERVAL 1 HOUR
GROUP BY ALL
ORDER BY lines DESC
```

`parse_status` should be `ok` for nearly all lines of a template. `newest` should be close to now; a `newest` that is hours off means the device's clock or the source's **Time zone** is wrong.

To be told when a source stops, set **Alert if quiet** on its row ([quiet-sources.md](../install/quiet-sources.md)).

## Palo Alto firewall

Five templates read PAN-OS syslog in the firewall's default field order (PAN-OS 10.2 and 11.x; later columns are kept, so newer releases still parse): `paloalto_traffic`, `paloalto_threat` (which includes URL Filtering), `paloalto_globalprotect`, `paloalto_userid`, and `paloalto_system`.

### On the firewall

1. **Device > Server Profiles > Syslog**, add a profile: the collector's address (`192.0.2.10`), **Transport** TCP, **Port** 514, and the **Format** your collector needs: **IETF** for rsyslog, **BSD** for syslog-ng, either for Vector or a Syslog listener (the table below says why). Leave every **Custom Log Format** empty: the templates read the default order, and a custom format arrives as lines no template recognizes.
2. **Objects > Log Forwarding**, add a profile with one entry per log type, each sending to the syslog profile: **traffic**, **threat**, **url**. Add **wildfire** and **data** if you use them; they arrive as threat lines.
3. On each security rule you want logged: **Actions > Log Forwarding**, pick the profile, and keep **Log at Session End** ticked.
4. **Device > Log Settings**: add the syslog profile under **System**, **User-ID**, and **GlobalProtect**.
5. Commit.

Two firewall settings decide what the AI pages can show:

- **URL Filtering.** A traffic line has no host name, only addresses and the application. The AI pages match AI services by destination host name, and on a firewall that comes from the URL Filtering log. A category whose action is **allow** writes no URL log; set the categories you want to see (for AI, the artificial intelligence category) to **alert** in the URL Filtering profile attached to your outbound rules.
- **User-ID.** With User-ID on, traffic, threat, and URL lines carry the user's name. Without it they carry only the address, and Remnant names the person from the User-ID, GlobalProtect, and Windows sign-in logs when it has them.

### On the collector

| Collector | Firewall format | Files |
|---|---|---|
| rsyslog | **IETF only** | `<firewall address>/-.log` (the firewall sends no program name) |
| syslog-ng | **BSD** | `<firewall address>/paloalto_panos.log`. IETF lines parse too, but land in a file named `.log`; Discover does not list files whose name starts with a dot, so such a source has to be added by hand |
| Vector, Syslog listener | IETF or BSD | as in the table at the top |

With rsyslog and the **BSD** format, rsyslog takes the start of the firewall's line (`1,2026/10/09`) for a program name and cuts it at the slash. The date is lost from the written line, the file is named `1,2026.log`, and no template recognizes the line. Switch the syslog profile to IETF; lines written before the switch stay as they are.

No collector change is needed beyond the collector guide's configuration.

### In Remnant

One source for the firewall's folder, pattern `**/*.log`, parser **Automatic**. Set the source's **Time zone** to the firewall's zone: a firewall older than PAN-OS 10 writes its times without a zone, and they are read in the source's zone. From PAN-OS 10 each line also carries a time with its offset, and that one is used.

### What it lights up

| Log type | Template | Pages |
|---|---|---|
| Traffic | `paloalto_traffic` | **Logs**; the address page's **Sign-ins and access**; **People & devices** and the person page when User-ID fills the user |
| Threat and URL Filtering | `paloalto_threat` | **AI usage** (Inventory and Activity, shown as kind Proxy) and **AI watch** alerts, from URL lines; threat severity in **Logs** and detection rules |
| GlobalProtect | `paloalto_globalprotect` | VPN logins under the Dashboard's **Attacks and access**; the person behind a VPN address for 24 hours, on address pages and wherever an address is given a name |
| User-ID | `paloalto_userid` | The person behind an internal address for 12 hours, on address pages, **People & devices**, and the AI pages |
| System | `paloalto_system` | Firewall sign-ins, and DHCP leases, which give an address its machine name under the address page's **DHCP and VPN history** |

### Check

**Parsed by** on the source should name `paloalto_traffic` first, then `paloalto_threat`. For AI use, run this in Logs, SQL mode: it lists the host names the firewall logged in the last day.

```sql
SELECT json_extract_string(unmapped, '$.url_filename') AS url, count(*) AS lines
FROM events
WHERE template_id = 'paloalto_threat' AND time >= now() - INTERVAL 1 DAY
  AND json_extract_string(unmapped, '$.subtype') = 'url'
GROUP BY ALL ORDER BY lines DESC LIMIT 20
```

No rows means no URL log is arriving: check step 2 (the **url** entry) and the category actions.

## Windows events

Sign-ins, account and group changes, and process starts from the Security and System logs. Three collectors are covered by templates: NXLog (`windows_nxlog_json`), Winlogbeat (`windows_winlogbeat`), and Snare (`windows_snare`). Collect from the domain controllers first: they see every domain sign-in.

### NXLog

NXLog reads the event log, turns each event into JSON, and sends it to the collector over TCP with a syslog header. In `nxlog.conf` (NXLog Community Edition 3.x):

```
<Extension json>
    Module  xm_json
</Extension>

<Extension syslog>
    Module  xm_syslog
</Extension>

<Input eventlog>
    Module  im_msvistalog
    <QueryXML>
        <QueryList>
            <Query Id="0">
                <Select Path="Security">*</Select>
                <Select Path="System">*</Select>
            </Query>
        </QueryList>
    </QueryXML>
</Input>

<Output collector>
    Module  om_tcp
    Host    192.0.2.10
    Port    514
    Exec    $Message = to_json(); to_syslog_bsd();
</Output>

<Route to_collector>
    Path    eventlog => collector
</Route>
```

Restart the `nxlog` service. On the collector the lines land in `<server address>/Microsoft-Windows-Security-Auditing.log` (rsyslog and syslog-ng name the file after the event provider).

Send over TCP, not UDP: a Windows event as JSON is often 2 to 4 KB and does not fit a UDP packet. rsyslog cuts lines longer than 8 KB by default; if you see events cut short, put `global(maxMessageSize="64k")` at the top of `/etc/rsyslog.conf` and restart rsyslog.

NXLog can also write the JSON lines to a file (`om_file`, with `Exec to_json();`) on a share the Remnant server can read. Add a source for the file with parser **Automatic**: the same template reads those lines, with or without a syslog header.

### Winlogbeat

Winlogbeat writes JSON lines to a file. In `winlogbeat.yml`:

```yaml
winlogbeat.event_logs:
  - name: Security
  - name: System

output.file:
  path: "D:/remnant-logs"
  filename: winlogbeat
  rotate_every_kb: 102400
  number_of_files: 7
```

Only one `output` may be enabled. Share the folder read-only with the Remnant server and mount it under an allowed folder (for example `/logs/windows/dc01`). Add a source for it with **File pattern** `winlogbeat*` and parser **Automatic**. Winlogbeat 8 names its files `winlogbeat-<date>.ndjson`; Winlogbeat 7 names them `winlogbeat`, `winlogbeat.1`, and so on. The pattern covers both.

### What it lights up

| Events | Pages |
|---|---|
| Sign-ins and failures (4624, 4625, 4634, 4647, 4648, Kerberos 4768 to 4771, NTLM 4776) | The Dashboard's **Failed sign-ins** and **Attacks and access**; **People & devices**; the person page; the address page's **Sign-ins and access** |
| A successful sign-in from an address | The person behind that address for 12 hours, which puts names on firewall, DNS, and AI rows that carry only an address |
| Account and group changes (4720, 4732, 4740 and the like), process starts (4688) | **Logs** and detection rules (**Alerts > Rules**, the Windows rules) |

### Check

**Parsed by** names `windows_nxlog_json` or `windows_winlogbeat`. In Logs, SQL mode:

```sql
SELECT device_hostname, status_id, count(*) AS sign_ins
FROM events
WHERE class_uid = 3002 AND template_id LIKE 'windows_%' AND time >= now() - INTERVAL 1 HOUR
GROUP BY ALL ORDER BY sign_ins DESC
```

`status_id` 1 is a success, 2 a failure. A domain controller with no rows is not sending its Security log: the NXLog or Winlogbeat service account needs the right to read it (LocalSystem has it).

## DNS

DNS queries show which names each machine looked up. They are the cheapest way to see AI services in use, and they fill **Names looked up** on address pages. Each lookup counts once there and on AI usage: one per client, name, and second, from the queries the server logs, or from its answers when it logs only answers. A forwarding server's own questions to its forwarder stay in **Logs** but are never counted. A template of your own for a DNS log should store who asked in `src_endpoint_ip` or `src_endpoint_hostname`: a query record that names only where it was sent (`dst_endpoint_ip`) reads as a server's own question and is not counted.

### BIND

In `named.conf`, send the query log to syslog:

```
logging {
    channel remnant_queries {
        syslog daemon;
        severity info;
    };
    category queries { remnant_queries; };
};
```

Then `sudo rndc reconfig` and `sudo rndc querylog on` (or `querylog yes;` in `options`). The lines go to the machine's own syslog as program `named`.

### Unbound

In `unbound.conf`, under `server:`:

```
use-syslog: yes
log-queries: yes
log-replies: yes
```

Then `sudo unbound-control reload`. The lines go to syslog as program `unbound`.

### Forwarding from the DNS server

On the DNS server, forward those lines to the collector with rsyslog, in `/etc/rsyslog.d/90-forward.conf`:

```
if $programname == 'named' or $programname == 'unbound' then {
    action(type="omfwd" target="192.0.2.10" port="514" protocol="tcp"
           action.resumeRetryCount="-1" queue.type="LinkedList" queue.size="10000")
}
```

Restart rsyslog. On the collector they land in `<dns server address>/named.log` or `unbound.log`. A busy resolver writes a line or two per query: plan disk for it, and keep the query log out of the DNS server's own `/var/log/syslog` if that disk is small.

### Windows DNS Server

Windows DNS writes a debug log file, not syslog. In **DNS Manager**, the server's **Properties > Debug Logging**: tick **Log packets for debugging**, **Incoming** and **Outgoing**, **UDP** and **TCP**, **Queries/Transfers**, **Request** and **Response**; leave **Details** unticked (it writes each packet over many lines); set a file path and a maximum size. Share the file's folder read-only with the Remnant server and add a source for the file with parser **Automatic** (template `dns_windows`). The template reads the server's dates month first, as a server with US regional settings writes them. When the file reaches its maximum size Windows starts it again from empty; Remnant notices, reads it from the start, and shows a warning on the source for a day. Lines Windows wrote between Remnant's last read and the restart are lost, so set the maximum size large enough that this is rare.

### What it lights up

| Pages | What appears |
|---|---|
| **AI usage** (Inventory, Activity, kind DNS) and **AI watch** | AI services by the names machines look up, with first and last seen |
| The address page's **Names looked up** | Every name an address asked for |
| **Logs** and detection rules | Query names in `message` |

A DNS line carries the asking machine's address, not a person. Names of people come from Windows sign-ins, User-ID, or GlobalProtect for the same address.

### Check

**Parsed by** names `dns_bind`, `dns_unbound`, `dns_powerdns`, or `dns_windows`. In Logs, SQL mode:

```sql
SELECT message AS name, count(*) AS records
FROM events
WHERE class_uid = 4003 AND time >= now() - INTERVAL 1 HOUR
GROUP BY ALL ORDER BY records DESC LIMIT 20
```

This counts DNS records, which can be two or four for one lookup (a query and its answer, or a forwarder's part too). AI usage and **Names looked up** count each lookup once.

## Linux sign-ins

`sshd`, `sudo`, and PAM lines (`su`, `login`, `cron`, the desktop sign-in) from every server, read by `linux_sshd`, `linux_sudo`, and `linux_pam`. `linux_systemd` reads unit starts and stops if you forward those too.

### On each server

`/etc/rsyslog.d/90-forward.conf`:

```
auth,authpriv.* action(type="omfwd" target="192.0.2.10" port="514" protocol="tcp"
                       action.resumeRetryCount="-1" queue.type="LinkedList" queue.size="10000")
```

Then `sudo systemctl restart rsyslog`. Use `*.*` in place of `auth,authpriv.*` to send everything. A server with syslog-ng forwards the same way with the block in [syslog-ng.md](../ingest/syslog-ng.md) step 3.

Test from the server:

```bash
logger -p authpriv.notice -t sshd "Failed password for invalid user test from 198.51.100.7 port 50000 ssh2"
```

On the collector the line appears in `<server address>/sshd.log` within a second or two.

### What it lights up

| Lines | Pages |
|---|---|
| sshd accepted and failed sign-ins | The Dashboard's **Failed sign-ins** and **Attacks and access** (by source address); the person page; **People & devices**; the address page's **Sign-ins and access** |
| A successful sshd sign-in from an address | The person behind that address for 12 hours |
| sudo commands, PAM sessions | The person page's timeline; **Logs**; detection rules (the Linux rules) |

### Check

**Parsed by** names `linux_sshd`, `linux_sudo`, `linux_pam`. The test line above shows in **Logs** as a failed sign-in by `test` from `198.51.100.7`.

## When lines are parsed as generic

**Parsed by** shows `generic_syslog` when lines arrive but no template recognizes them. The lines are still stored whole and searchable; they only lack their own fields. The causes found while testing this guide:

| What you see | Cause | Fix |
|---|---|---|
| Palo Alto lines in a file named `1,2026.log` | rsyslog with the firewall's BSD format | Set the syslog profile's format to IETF |
| Palo Alto lines that start with other fields | A custom log format on the firewall | Clear the custom format |
| One file per event with long names containing `MSWinEventLog` | Snare through a collector that names files by program | Have Snare write to a file on a share and add a source for it with parser **Automatic**, or use NXLog |
| NXLog JSON, Snare, or Vault audit lines from a file stored as `generic_json` or `generic_syslog`, on an install that does not have the fix yet (its release note is titled "Automatic reads NXLog, Snare, and Vault files without a syslog header") | Automatic did not send lines without a syslog header to these templates | Update Remnant, or choose the source's parser by hand; lines stored before stay generic |
| Lines from `named`, `unbound`, PowerDNS, `sshd`, `sudo`, PAM programs, or `systemd`, collected by rsyslog, on an install that does not have the fix yet (its release note is titled "Lines collected by rsyslog parse with their template") | rsyslog writes one space too many before the message of a line from an older-format sender, and Remnant did not allow for it | Update Remnant; lines stored before the update stay generic |
| Nothing new after a log rotation | The rotated files are compressed (`.gz`) or the pattern does not match the new name | Keep `delaycompress`, and see [Rotating log files](../ingest/README.md#rotating-log-files) |
| A format no template covers | | **Settings > Templates > New draft** from a sample of the lines |

## How this guide was tested

2026-11-26, in containers, with synthetic lines only:

- The rsyslog 8.2312.0 and syslog-ng 4.3.1 configurations from the collector guides, on Ubuntu 24.04, each receiving every template's sample lines over TCP. The files they wrote were read by the Automatic parser and compared with the same lines sent directly: the same lines parse in all three, except Palo Alto in BSD format through rsyslog and Snare through either collector, as the table above says. The rsyslog result needs the fix whose release note is titled "Lines collected by rsyslog parse with their template"; without it, lines from older-format senders are stored by the generic parser.
- Vector's configuration is run by the project's release checks: it writes each line unchanged.
- **Not run for this guide:** a real firewall, NXLog, Winlogbeat, BIND, Unbound, or Windows DNS server. Their steps follow each product's documented settings, and the templates are tested against lines in each product's documented format. If a step does not match your version, the checks above tell you whether lines arrive and parse; report what differs with counts and the product version, never with log lines.

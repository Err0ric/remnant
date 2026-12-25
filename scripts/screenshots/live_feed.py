#!/usr/bin/env python3
"""Keeps made-up logs coming in to a running demo, for the README's Live screenshot.

    python3 scripts/screenshots/live_feed.py --minutes 32      # in one terminal
    python3 scripts/screenshots/capture.py --only live         # when it says "ready"

`make demo` loads two weeks at once, which Live rightly shows as one burst. This appends
new lines, timed now, to the demo's own DNS, firewall, and SSH files at an office's pace,
with failed SSH passwords from one outside network all along and a High threat in the last
minutes, so Live has 30 even minutes, a steady attacker, and High events to show.
Same people, hosts, and documentation addresses as `scripts/demo/generate.py`. Stdlib only.
"""

from __future__ import annotations

import argparse
import random
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "demo"))
import generate as demo  # noqa: E402  # sibling script, standard library only

READY_MIN = 31  # Live's strip is 30 minutes, and it plays 75 seconds behind
SPRAY_S = (20, 6)  # a failed password every 20 s for most of a run, every 6 s near its end
MONITOR = "10.20.9.7"  # asks for the same names all day: routine lines, which Live folds


def dns(rng: random.Random, t: datetime) -> str:
    who = rng.choice(demo.PEOPLE)
    name = rng.choices([d for d, _ in demo.AI_DOMAINS[:5]], [w for _, w in demo.AI_DOMAINS[:5]])[0]
    if rng.random() > 0.25:
        name = rng.choice(demo.WORK_DOMAINS)
    port = rng.randint(1024, 65000)
    return demo.rfc5424(t, 30, "ns1", "named", 800, f"client @0x7f2a1c0a0042 {demo.LAN[who]}#{port} ({name}): query: {name} IN A +E(0)K (10.20.0.53)")  # fmt: skip


def firewall(rng: random.Random, t: datetime) -> str:
    who = rng.choice(demo.PEOPLE)
    denied = rng.random() < 0.08
    app, port = ("incomplete", 3389) if denied else rng.choice([("ssl", 443), ("ms-office365", 443), ("web-browsing", 80)])  # fmt: skip
    action, rule, kind = ("deny", "block-outbound", "deny") if denied else ("allow", "allow-web", "end")  # fmt: skip
    stamp = t.strftime("%Y/%m/%d %H:%M:%S")
    return (
        f"<14>1 {t.strftime('%Y-%m-%dT%H:%M:%SZ')} pa-fw01 - - - - 1,{stamp},012345678901,TRAFFIC,{kind},,{stamp},"
        f"{demo.LAN[who]},{rng.choice(demo.SITES)},,,{rule},corp\\{who},,{app},vsys1,trust,untrust,,,,,{rng.randint(1000, 99999)},1,"
        f"{rng.randint(40000, 65000)},{port},,,,tcp,{action},{rng.randint(400, 90000)},,,,,,,,,,,"
        '"United States, US",,,,n/a,,,,,,pa-fw01'
    )


def ssh(rng: random.Random, t: datetime, failed: bool) -> str:
    port, pid = rng.randint(20000, 65000), rng.randint(2000, 60000)
    if failed:
        msg = f"Failed password for {demo.VICTIM} from {rng.choice(demo.ATTACK)} port {port} ssh2"
        return demo.rfc5424(t, 38, "bastion", "sshd", pid, msg)
    who = rng.choice(["alice", "bob", "dave"])
    msg = f"Accepted publickey for {who} from {demo.LAN[who]} port {port} ssh2: ED25519 SHA256:Zm9vYmFyZXhhbXBsZQ"  # fmt: skip
    return demo.rfc5424(t, 38, rng.choice(demo.SERVERS), "sshd", pid, msg)


def routine(t: datetime, port: int) -> str:
    name = "wiki.corp.internal"
    return demo.rfc5424(t, 30, "ns1", "named", 800, f"client @0x7f2a1c0a0043 {MONITOR}#{port} ({name}): query: {name} IN A +E(0)K (10.20.0.53)")  # fmt: skip


def beacon(rng: random.Random, t: datetime) -> str:
    """A High threat log: one workstation calling out to a made-up bad site."""
    at = t.strftime("%Y/%m/%d %H:%M:%S")
    return (
        f"<14>1 {t.strftime('%Y-%m-%dT%H:%M:%SZ')} pa-fw01 - - - - 1,{at},012345678901,THREAT,spyware,2561,{at},"
        f"{demo.LAN['erin']},203.0.113.77,203.0.113.2,203.0.113.77,allow-web,corp\\erin,,web-browsing,vsys1,trust,untrust,"
        f"ethernet1/2,ethernet1/1,default,,5010,1,{rng.randint(40000, 65000)},80,40130,80,0x2000,tcp,alert,"
        '"bad.example.org/beacon",Suspicious Beacon Traffic(13040),command-and-control,high,client-to-server,'
        "7290000101,0x0,10.0.0.0-10.255.255.255,United States,,text/html,0,,,1,,,,,,,,0,0,0,0,0,,pa-fw01"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--logs", type=Path, default=ROOT / "data" / "demo" / "logs")
    ap.add_argument("--minutes", type=float, default=READY_MIN + 9)
    args = ap.parse_args()
    kinds = ("dns_bind", "paloalto_traffic", "linux_sshd", "paloalto_threat")
    files = {k: args.logs / k / "demo.log" for k in kinds}
    for path in files.values():
        if not path.is_file():
            sys.exit(f"{path} is missing: start the demo first (make demo)")
    rng = random.Random(demo.SEED)
    began = time.monotonic()
    said = False
    second = 0
    while (gone := time.monotonic() - began) < args.minutes * 60:
        now = datetime.now(UTC).replace(microsecond=0)
        lines: dict[str, list[str]] = {
            "dns_bind": [dns(rng, now) for _ in range(rng.randint(1, 5))],
            "paloalto_traffic": [firewall(rng, now) for _ in range(rng.randint(0, 4))],
            "linux_sshd": [ssh(rng, now, False)] if rng.random() < 0.2 else [],
            "paloalto_threat": [],
        }
        late = gone > (READY_MIN - 2) * 60
        if second % SPRAY_S[late] == 0:
            lines["linux_sshd"].append(ssh(rng, now, True))
        if second % 5 == 0:
            lines["dns_bind"].append(routine(now, 40000 + second % 20000))
        if late and second % 17 == 0:
            lines["paloalto_threat"].append(beacon(rng, now))
        for kind, new in lines.items():
            if new:
                with files[kind].open("a", encoding="utf-8") as f:
                    f.write("\n".join(new) + "\n")
        if not said and gone > READY_MIN * 60:
            print("ready: python3 scripts/screenshots/capture.py --only live", flush=True)
            said = True
        second += 1
        time.sleep(max(0.0, began + second - time.monotonic()))


if __name__ == "__main__":
    main()

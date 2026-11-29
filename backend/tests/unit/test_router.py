"""Automatic parser (ADR-0012): each line of a mixed stream goes to one template, or generic."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.ingest.normalizer import SourceSpec
from app.ingest.records import DecodedLine
from app.ingest.sources import SourceConfig
from app.templates.registry import STARTER_DIR, TemplateRegistry
from app.templates.router import AutoNormalizer
from app.templates.validator import Template

MIXED = Path(__file__).parents[1] / "fixtures" / "mixed"
REGISTRY = TemplateRegistry(STARTER_DIR, Path("/nonexistent"))
NOW = datetime(2026, 10, 10, tzinfo=UTC)


def _auto(templates: list[Template] | None = None, starter: frozenset[str] | None = None):
    return AutoNormalizer(
        SourceSpec(source_id="mixed", format="syslog"),
        REGISTRY.all() if templates is None else templates,
        REGISTRY.starter_ids if starter is None else starter,
        clock=lambda: NOW,
        tables=REGISTRY.tables,
    )


def _line(text: str) -> DecodedLine:
    return DecodedLine(text=text, bytes_invalid=False, truncated=False)


def test_mixed_stream_routes_every_line_to_the_expected_parser() -> None:
    lines = (MIXED / "sample.log").read_text(encoding="utf-8").splitlines()
    expected = (MIXED / "expected_templates.txt").read_text(encoding="utf-8").splitlines()
    auto = _auto()
    rows = [auto.normalize(_line(text)) for text in lines]
    assert [r["template_id"] for r in rows if r] == expected
    for text, row in zip(lines, rows, strict=True):
        assert row is not None
        assert row["raw"] == text  # rule 5
    routed = [r for r in rows if r and not r["template_id"].startswith("generic_")]
    assert all(r["parse_status"] in ("ok", "partial") for r in routed)


def test_routed_lines_fill_the_columns_the_generic_parser_leaves_empty() -> None:
    sshd = "<38>Oct  9 20:02:25 db-01 sshd[13445]: Accepted publickey for deploy from 10.20.2.14 port 53708 ssh2"
    row = _auto().normalize(_line(sshd))
    assert row is not None
    assert (row["template_id"], row["actor_user_name"], row["src_endpoint_ip"]) == (
        "linux_sshd",
        "deploy",
        "10.20.2.14",
    )


def test_a_template_that_fails_on_its_line_falls_back_to_generic() -> None:
    cron = "<78>Oct  9 20:03:01 web-01 CRON[4411]: (root) CMD (/usr/local/bin/backup.sh)"
    auto = _auto()
    assert auto.route(cron) is not None and auto.route(cron).id == "linux_pam"  # type: ignore[union-attr]  # checked in the same expression
    row = auto.normalize(_line(cron))
    assert row is not None
    assert row["template_id"] == "generic_syslog"
    assert row["parse_errors"].startswith("auto_fallback:linux_pam")
    assert row["device_hostname"] == "web-01" and row["time"] is not None


def test_user_templates_are_tried_before_starter_ones_and_catch_alls_last() -> None:
    cef = REGISTRY.get("cef_generic")
    assert cef is not None
    mine = cef.model_copy(update={"id": "acme_cef", "vendor": ""})
    auto = _auto([*REGISTRY.all(), mine])
    line = "<132>Oct  9 20:00:31 fw01 CEF:0|Acme|Proxy|7.1|sig-1|Policy allowed|3|src=198.51.100.4"
    picked = auto.route(line)
    assert picked is not None and picked.id == "acme_cef"
    # Without the user copy, the starter catch-all still takes it after vendor templates.
    picked = _auto().route(line)
    assert picked is not None and picked.id == "cef_generic"


def test_multiline_templates_are_never_routed_to() -> None:
    sshd = REGISTRY.get("linux_sshd")
    assert sshd is not None
    multi = sshd.model_copy(
        update={
            "id": "aaa_multi",
            "framing": sshd.framing.model_copy(
                update={"multiline": sshd.framing.multiline.model_copy(update={"start": "^<"})}
            ),
        }
    )
    picked = _auto([multi, sshd]).route("<38>Oct  9 20:02:25 db-01 sshd[1]: Accepted x")
    assert picked is not None and picked.id == "linux_sshd"


def test_a_hostile_line_is_bounded_and_still_stored() -> None:
    garbage = "<13>Oct  9 20:03:05 h app: " + ("a" * 10_000) + "!"
    row = _auto().normalize(_line(garbage))
    assert row is not None and row["raw"] == garbage


def test_auto_is_a_reserved_id_and_not_for_csv() -> None:
    with pytest.raises(ValidationError, match="reserved"):
        Template.model_validate(
            {**REGISTRY.get("linux_sshd").model_dump(by_alias=True), "id": "auto"}  # type: ignore[union-attr]  # starter template exists
        )
    with pytest.raises(ValidationError, match="not CSV"):
        SourceConfig(source_id="x", format="csv", path="/x", template_id="auto")
    assert SourceConfig(source_id="x", format="syslog", path="/x", template_id="auto")


def test_match_block_takes_a_dominant_tag_only() -> None:
    from app.templates.matcher import match_block

    sshd = ["<38>Oct  9 20:02:25 h sshd[1]: Accepted x"] * 9 + ["<38>Oct  9 20:02:25 h cron[1]: y"]
    assert match_block(sshd) == {"app_name": ["sshd"], "min_confidence": 0.8}
    mixed = sshd[:5] + ["<38>Oct  9 20:02:25 h sudo[1]: z"] * 5
    assert match_block(mixed) == {"min_confidence": 0.8}
    assert match_block(["no header here"] * 3) == {"min_confidence": 0.8}
    assert match_block([]) == {"min_confidence": 0.8}


def test_json_lines_without_a_syslog_header_use_the_generic_json_parser() -> None:
    """A JSON-lines file under Automatic was routed to json_over_syslog, which needs a
    syslog header, and kept nothing but raw (found taking README screenshots)."""
    auto = AutoNormalizer(
        SourceSpec(source_id="web_app", format="json"),
        REGISTRY.all(),
        REGISTRY.starter_ids,
        clock=lambda: NOW,
        tables=REGISTRY.tables,
    )
    text = (
        '{"timestamp": "2026-10-11T15:56:03Z", "level": "info", "client_ip": "198.51.100.11",'
        ' "status": 301, "message": "HTTP 301"}'
    )
    row = auto.normalize(_line(text))
    assert row is not None
    assert row["template_id"].startswith("generic_")
    assert row["message"] == "HTTP 301"
    assert row["time"] is not None
    # Over syslog, the same JSON still goes to the JSON template.
    routed = _auto().normalize(_line(f"<14>1 2026-10-11T15:56:03Z web01 app 1 - - {text}"))
    assert routed is not None and routed["template_id"] == "json_over_syslog"


FIXTURE_LOGS = Path(__file__).parents[1] / "fixtures" / "logs"


def _auto_for(source_format: str) -> AutoNormalizer:
    return AutoNormalizer(
        SourceSpec(source_id="files", format=source_format),  # type: ignore[arg-type]  # parametrized literal
        REGISTRY.all(),
        REGISTRY.starter_ids,
        clock=lambda: NOW,
        tables=REGISTRY.tables,
    )


def _headerless(template_id: str) -> list[str]:
    """The fixture's lines as a file holds them: those written without a syslog header, and
    for Vault (whose fixture is all syslog) each entry as its file audit device writes it."""
    sample = (FIXTURE_LOGS / template_id / "sample.log").read_text("utf-8").splitlines()
    if template_id == "vault_audit":
        return [x[x.index("{") :] for x in sample if "{" in x]
    return [x for x in sample if not x.startswith("<")]


@pytest.mark.parametrize(
    ("template_id", "source_format"),
    [
        ("windows_nxlog_json", "json"),
        ("windows_nxlog_json", "syslog"),
        ("windows_snare", "syslog"),
        ("vault_audit", "json"),
        ("vault_audit", "syslog"),
    ],
)
def test_headerless_lines_reach_a_template_whose_syslog_header_is_optional(
    template_id: str, source_format: str
) -> None:
    """NXLog writing JSON lines to a file, Snare's file output, and Vault's file audit device
    have no syslog header. Their templates say so (`envelope.optional`), but Automatic
    skipped every template with a syslog envelope for such lines and stored them with the
    generic parser."""
    auto = _auto_for(source_format)
    headerless = _headerless(template_id)
    assert len(headerless) >= 20
    rows = [auto.normalize(_line(x)) for x in headerless]
    routed = [r for r in rows if r is not None and r["template_id"] == template_id]
    assert len(routed) == len(headerless)
    assert all(r["parse_status"] == "ok" for r in routed)


def _evtx_records_with_spaces() -> list[str]:
    """EVTX records as another tool would print them: EventID and Channel nested under
    Event.System, not NXLog's flat record."""
    sample = (FIXTURE_LOGS / "windows_evtx" / "sample.log").read_text("utf-8").splitlines()
    return [json.dumps(json.loads(x)) for x in sample[:3]]


NEAR_MISSES = [
    # Another application's request log: a time and a type, but no Vault request object.
    '{"time":"2026-10-09T20:41:12Z","type":"request","message":"GET /health","status":200}',
    # The same with a request object of its own: a method and a path, not Vault's operation.
    '{"time":"2026-10-09T20:41:12Z","type":"request","request":{"method":"GET","path":"/health"},"status":200}',
    # A forwarder's own record that carries an event id and a channel, but not NXLog's EventTime.
    '{"timestamp": "2026-10-09T20:41:12Z", "level": "info", "message": "forwarded event",'
    ' "EventID": 4624, "Channel": "Security", "host": "ws-01.corp.example"}',
    # NXLog's keys with a channel that is not a name.
    '{"EventTime": "2026-10-09 20:41:12", "EventID": 4624, "Channel": {"name": "Security"}}',
    # Prose that names Snare's marker without its tab-separated record.
    "2026-10-09 20:41:12 collector: forwarding MSWinEventLog records from DC01",
    *_evtx_records_with_spaces(),
]


@pytest.mark.parametrize("source_format", ["json", "syslog"])
@pytest.mark.parametrize("text", NEAR_MISSES, ids=lambda x: x[:40])
def test_a_headerless_near_miss_stays_with_the_generic_parser(
    text: str, source_format: str
) -> None:
    """The other side of the test above (review of #749): a line that only resembles a
    Vault, NXLog, or Snare record keeps the generic parser's time and message, as the #145
    test holds for `json_over_syslog`."""
    row = _auto_for(source_format).normalize(_line(text))
    assert row is not None
    assert row["template_id"].startswith("generic_"), row["template_id"]


def test_a_near_miss_over_syslog_goes_to_the_json_template() -> None:
    row = _auto().normalize(_line(f"<14>1 2026-10-11T15:56:03Z web01 app 1 - - {NEAR_MISSES[0]}"))
    assert row is not None and row["template_id"] == "json_over_syslog"


@pytest.mark.parametrize("program", ["sshd", "sshd-session", "sshd-auth"])
def test_openssh_programs_route_to_the_sshd_template(program: str) -> None:
    """OpenSSH 9.8 and later log per-session work as sshd-session (install finding 11)."""
    text = f"<38>Oct  9 21:07:00 bastion {program}[3100]: Failed password for root from 203.0.113.9 port 40100 ssh2"
    row = _auto().normalize(_line(text))
    assert row is not None
    assert row["template_id"] == "linux_sshd"
    assert row["parse_status"] == "ok"

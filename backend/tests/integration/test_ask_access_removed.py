"""An Ask AI answer is given only while the asker may still read what it was made from
(owner, 2026-12-23). The lab is test_ask's; ana reads hr_payroll through the group Network,
or as an administrator, and keeps fw_edge."""

import asyncio
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from starlette.requests import Request

from app.api import access, ask
from app.llm.provider import ProviderResponse
from app.main import create_app
from tests.integration.test_ai_draft import LINES, REPLY
from tests.integration.test_ask import answer, audit, lab, login
from tests.integration.test_ask_jobs import SQL, _said, _submit, _until

__all__ = ["lab"]  # the fixture

LOST = "hr_payroll"


def _group(lab: dict[str, Any], sources: list[str]) -> None:
    (gid,) = [g["group_id"] for g in lab["admin"].get("/api/groups").json()]
    res = lab["admin"].put(
        f"/api/groups/{gid}/sources", json={"source_ids": sources}, headers=lab["h"]
    )
    assert res.status_code == 200, res.text


def _ana(lab: dict[str, Any]) -> str:
    users = lab["admin"].get("/api/users").json()
    return str(next(u["user_id"] for u in users if u["username"] == "ana"))


def _patch(lab: dict[str, Any], **body: Any) -> None:
    res = lab["admin"].patch(f"/api/users/{_ana(lab)}", json=body, headers=lab["h"])
    assert res.status_code == 200, res.text


def _sign_out(lab: dict[str, Any]) -> None:
    assert lab["admin"].post(f"/api/users/{_ana(lab)}/signout", headers=lab["h"]).status_code < 300


@dataclass(frozen=True)
class Way:
    may: Callable[[dict[str, Any]], None]
    lose: Callable[[dict[str, Any]], None]


BOTH = lambda lab: _group(lab, ["fw_edge", LOST])  # noqa: E731
WAYS = {
    "source removed": Way(BOTH, lambda lab: _group(lab, ["fw_edge"])),
    "admin to analyst": Way(
        lambda lab: _patch(lab, role="admin"), lambda lab: _patch(lab, role="analyst")
    ),
    "analyst to auditor": Way(BOTH, lambda lab: _patch(lab, role="auditor")),
    "disabled": Way(BOTH, lambda lab: _patch(lab, disabled=True)),
    # Only the check of the account itself stands between: the role still reads every source.
    "admin disabled": Way(
        lambda lab: _patch(lab, role="admin"), lambda lab: _patch(lab, disabled=True)
    ),
    "signed out": Way(BOTH, _sign_out),
}
STILL_ASKS = ("source removed", "admin to analyst")  # the others may not use Ask at all
every_way = pytest.mark.parametrize("way", WAYS)


def _finished(lab: dict[str, Any], ana: Any) -> dict[str, Any]:
    lab["script"].replies = [answer(SQL), _said("0190a1b2-0000-7000-8000-00000000ffff")]
    job = _submit(ana, timed=False)
    end = _until(ana, job["job_id"], lambda b: b["state"] != "running", timed=False)
    assert LOST in str(end["result"]["rows"]), end
    return end


@every_way
def test_a_finished_answer_is_checked_when_it_is_opened(lab: dict[str, Any], way: str) -> None:
    WAYS[way].may(lab)
    ana = login(lab, "ana")
    job = _finished(lab, ana)
    WAYS[way].lose(lab)
    res = ana.get(f"/api/ask/jobs/{job['job_id']}")
    assert res.status_code in (401, 403, 404) and LOST not in res.text


@every_way
def test_the_kept_rows_are_not_summarized(lab: dict[str, Any], way: str) -> None:
    WAYS[way].may(lab)
    ana = login(lab, "ana")
    ask_id = _finished(lab, ana)["ask"]["ask_id"]
    sent = len(lab["script"].seen)
    lab["script"].replies = [_said("0190a1b2-0000-7000-8000-00000000ffff")]
    WAYS[way].lose(lab)
    res = ana.post(f"/api/ask/{ask_id}/answer")
    assert res.status_code in (401, 403, 404)
    assert len(lab["script"].seen) == sent, "the rows went to the model"


@pytest.mark.parametrize("way", [w for w in WAYS if w != "signed out"])
@pytest.mark.parametrize("step", ["sql", "run"])
def test_a_job_stops_when_access_is_lost_while_it_works(
    lab: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    way: str,
    step: str,
) -> None:
    """The change comes as the step ends: after `sql` the query must not run on the old
    access; after `run` the rows must not go to the model for the summary."""
    WAYS[way].may(lab)
    ana, app = login(lab, "ana"), lab["app"]
    lab["script"].replies = [answer(SQL), _said("0190a1b2-0000-7000-8000-00000000ffff")]
    jobs, end_step = app.state.ask_jobs, app.state.ask_jobs.end
    over, finish = threading.Event(), jobs.finish

    def then_lose(job: Any, s: Any, *args: Any) -> None:
        end_step(job, s, *args)
        if s.name == step:
            WAYS[way].lose(lab)

    def finished(*args: Any) -> None:
        finish(*args)
        over.set()

    monkeypatch.setattr(jobs, "end", then_lose)
    monkeypatch.setattr(jobs, "finish", finished)
    job_id = _submit(ana, timed=False)["job_id"]
    assert over.wait(10)
    assert ("query.run" in audit(lab)) == (step == "run"), "the query ran on the old access"
    assert len(lab["script"].seen) == 1, "the rows went to the model"
    assert LOST not in ana.get(f"/api/ask/jobs/{job_id}").text


@pytest.mark.parametrize("way", [w for w in WAYS if w != "signed out"])
def test_a_job_that_lost_access_before_it_began_asks_no_model(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    WAYS[way].may(lab)
    ana, jobs = login(lab, "ana"), lab["app"].state.ask_jobs
    begin, finish, over = jobs.begin, jobs.finish, threading.Event()

    def lose_first(job: Any, name: Any) -> Any:
        WAYS[way].lose(lab)
        return begin(job, name)

    def finished(*args: Any) -> None:
        finish(*args)
        over.set()

    monkeypatch.setattr(jobs, "begin", lose_first)
    monkeypatch.setattr(jobs, "finish", finished)
    lab["script"].replies = [answer(SQL)]
    _submit(ana, timed=False)
    assert over.wait(10) and not lab["script"].seen


def test_a_job_finishes_after_a_sign_out_and_waits_for_its_asker(lab: dict[str, Any]) -> None:
    """Signing out takes no right away (D269): nobody opens the answer until they sign in."""
    BOTH(lab)
    ana = login(lab, "ana")
    lab["script"].replies = [answer(SQL), _said("0190a1b2-0000-7000-8000-00000000ffff")]
    job_id = _submit(ana, timed=False)["job_id"]
    _sign_out(lab)
    res = ana.get(f"/api/ask/jobs/{job_id}")
    assert res.status_code == 401 and LOST not in res.text
    end = _until(login(lab, "ana"), job_id, lambda b: b["state"] != "running", timed=False)
    assert end["state"] == "done" and LOST in str(end["result"]["rows"])


@pytest.mark.parametrize("path", ["run", "drill", "jobs", "history"])
@every_way
def test_an_answer_is_not_used_in_any_other_way(lab: dict[str, Any], way: str, path: str) -> None:
    """Run again, Show events, the Run click, and a follow-up that would tell a model its SQL."""
    WAYS[way].may(lab)
    ana = login(lab, "ana")
    ask_id = _finished(lab, ana)["ask"]["ask_id"]
    sent = len(lab["script"].seen)
    WAYS[way].lose(lab)
    if path == "history":
        lab["script"].replies = [answer("SELECT 1 AS n")]
        turn = {"question": "events by host", "ask_id": ask_id}
        ana.post("/api/ask", json={"question": "and by user?", "history": [turn]})
        told = str(lab["script"].seen[sent:])
        assert SQL not in told and ("it has expired" in told) == (way in STILL_ASKS)
        return
    res = ana.post(f"/api/ask/{ask_id}/{path}", json={"values": {}} if path == "drill" else None)
    assert res.status_code in (401, 403, 404) and LOST not in res.text
    # Refused for the access, not because this answer has no events to show.
    assert way not in STILL_ASKS or "your access changed" in res.text
    assert len(lab["script"].seen) == sent


def test_a_source_gained_since_the_question_is_not_in_its_answer(lab: dict[str, Any]) -> None:
    """Else it could be opened after that source is taken away again (review of 935)."""
    _group(lab, ["fw_edge"])
    ana = login(lab, "ana")
    lab["script"].replies = [answer(SQL)]
    ask_id = ana.post("/api/ask", json={"question": "events by host"}).json()["ask_id"]
    _group(lab, ["fw_edge", LOST])
    res = ana.post(f"/api/ask/{ask_id}/run")
    assert res.status_code == 200 and res.json()["sources"] == ["fw_edge"]
    assert LOST not in res.text


def test_a_source_gained_while_a_job_works_is_not_in_its_answer(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _group(lab, ["fw_edge"])
    ana, jobs = login(lab, "ana"), lab["app"].state.ask_jobs
    end_step = jobs.end

    def then_gain(job: Any, s: Any, *args: Any) -> None:
        end_step(job, s, *args)
        if s.name == "sql":
            _group(lab, ["fw_edge", LOST])

    monkeypatch.setattr(jobs, "end", then_gain)
    lab["script"].replies = [answer(SQL), _said("0190a1b2-0000-7000-8000-00000000ffff")]
    job = _submit(ana, timed=False)
    end = _until(ana, job["job_id"], lambda b: b["state"] != "running", timed=False)
    assert end["result"]["sources"] == ["fw_edge"] and LOST not in str(end["result"])
    assert LOST not in str(lab["script"].seen)


def test_a_job_does_not_wait_for_the_sign_in_threads(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """They belong to the server's event loop; a job in its own would never be woken, and its
    asker could not ask again until a restart (review of 935)."""
    _group(lab, ["fw_edge"])
    app = lab["app"]
    user = app.state.auth.users.get(_ana(lab))

    class Busy:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError("a job used the sign-in threads")

    monkeypatch.setattr(access, "_auth_limiter", Busy())
    request = ask._detached(Request({"type": "http", "app": app, "path": "/", "headers": []}))
    now = asyncio.run(access.still_may(request, ["fw_edge"], job_of=user.user_id))
    assert now.user_id == user.user_id


@every_way
@pytest.mark.parametrize("call", ["ask", "answer", "explain"])
def test_a_call_that_waited_on_a_model_gives_nothing_after(
    lab: dict[str, Any],
    way: str,
    call: str,
) -> None:
    """A model may take minutes: what it said goes out only to who may still read it."""
    WAYS[way].may(lab)
    ana = login(lab, "ana")
    end = _finished(lab, ana)
    (first,) = [r[0] for r in end["result"]["rows"] if f"{LOST} event 1" in str(r)]
    said = _said(first)
    path, body, reply = {
        "ask": ("/api/ask", {"question": "events by host"}, answer(SQL, explanation=LOST)),
        "answer": (f"/api/ask/{end['ask']['ask_id']}/answer", None, said),
        "explain": ("/api/explain", {"event_ids": [first]}, said),
    }[call]
    lab["script"].replies = [reply]
    inner = lab["app"].state.gate._factory

    def factory(*args: Any) -> Any:
        fake = inner(*args)
        chat = fake.chat

        def then_lose(messages: Any, **kw: Any) -> Any:
            got = chat(messages, **kw)
            if not lab["script"].replies:
                WAYS[way].lose(lab)
            return got

        fake.chat = then_lose
        return fake

    lab["app"].state.gate._factory = factory
    res = ana.post(path, json=body)
    assert res.status_code in (401, 403, 404), res.text
    assert LOST not in res.text and first not in res.text


@pytest.mark.parametrize("way", ["admin to analyst", "admin disabled", "signed out"])
def test_a_parser_draft_is_not_given_to_someone_no_longer_an_admin(
    lab: dict[str, Any], way: str
) -> None:
    """It quotes the sample's lines, and a model may have worked on it for minutes."""
    _patch(lab, role="admin")
    ana = login(lab, "ana")

    class Meanwhile(list[Any]):
        def pop(self, *_: Any) -> Any:
            WAYS[way].lose(lab)
            return ProviderResponse(text=json.dumps(REPLY), model="m")

    sample = {"kind": "pasted", "text": LINES}
    url = "/api/templates/drafts"
    res = ana.post(url, json={"template_id": "widget_app", "sample": sample})
    assert res.status_code == 201, res.text
    (local,) = [p for p in ana.get("/api/ask/providers").json() if p["locality"] == "local"][:1]
    lab["script"].replies = Meanwhile()
    body = {"provider_id": local["provider_id"]}
    res = ana.post(f"{url}/widget_app/ai-draft", json=body)
    assert lab["script"].seen, res.text
    assert res.status_code in (401, 403) and "crashed" not in res.text


def test_a_restart_clears_every_answer(lab: dict[str, Any]) -> None:
    BOTH(lab)
    ana = login(lab, "ana")
    job = _finished(lab, ana)
    lab["app"] = create_app(lab["app"].state.config)  # the same data folder, a new process
    ana = login(lab, "ana")
    assert ana.get(f"/api/ask/jobs/{job['job_id']}").status_code == 404
    ask_id = job["ask"]["ask_id"]
    for step in ("run", "answer", "jobs"):
        assert ana.post(f"/api/ask/{ask_id}/{step}").status_code == 404

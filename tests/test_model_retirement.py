"""
The model was retired and nothing noticed for two weeks.

Anthropic retired claude-sonnet-4-5 on 30 Nov 2026. It was hardcoded in two
places in config.py, every API call from then on returned

    404 not_found_error: model: claude-sonnet-4-5 was not found.
    It was retired on 2026-11-30.

and every candidate failed at drafting. The loop caught each failure, printed
it, and moved on to the next paper - sixteen papers a run, each failing the
same way - and the job went green every day. No post was drafted in any niche
until 15 Dec.

So: the model is one constant with a repository-variable override, and an
error that is about the ACCOUNT rather than the paper stops the run and turns
it red.

    python -m pytest tests/test_model_retirement.py -q
"""

import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import pipeline  # noqa: E402

RETIRED = {"claude-sonnet-4-5", "claude-sonnet-4-5-20250929",
           "claude-opus-4-5", "claude-opus-4-5-20251101"}

# The exact line from the 15 Dec run log.
LIVE_404 = ("404 model: claude-sonnet-4-5 was not found. It was retired on "
            "2026-11-30. See https://platform.claude.com/docs/en/about-claude/"
            "model-deprecations (request_id: req_011Ci3h6WS9ViAbeevjFqpxZ, "
            "path: /v1/messages, type: not_found_error)")


# ---------------------------------------------------------------------------
# One model id, defined once, not retired
# ---------------------------------------------------------------------------
def test_the_default_model_is_not_a_retired_one():
    assert config.DEFAULT_DRAFT_MODEL not in RETIRED


def test_the_model_id_is_written_down_exactly_once():
    """Two copies of the id is how a retirement has to be fixed twice, and
    how one copy gets missed."""
    ids = []
    for f in (ROOT / "src").glob("*.py"):
        for line in f.read_text().splitlines():
            if line.lstrip().startswith("#"):
                continue
            ids += re.findall(r'"(claude-(?:sonnet|opus|haiku)-[0-9][\w.-]*)"',
                              line)
    assert ids == [config.DEFAULT_DRAFT_MODEL], ids


def test_a_repository_variable_overrides_it(monkeypatch):
    monkeypatch.setenv("DRAFT_MODEL", "claude-test-override")
    assert config.draft_model() == "claude-test-override"


def test_an_empty_variable_means_the_default(monkeypatch):
    """GitHub defines an undefined `${{ vars.X }}` as an EMPTY string, so an
    empty value has to fall back rather than become the model id."""
    monkeypatch.setenv("DRAFT_MODEL", "")
    assert config.draft_model() == config.DEFAULT_DRAFT_MODEL


@pytest.mark.parametrize("wf", ["daily-draft.yml", "publish-on-approve.yml"])
def test_every_step_that_calls_the_model_can_receive_the_override(wf):
    """The override is useless if the variable never reaches the step."""
    src = (ROOT / ".github" / "workflows" / wf).read_text()
    assert "ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}" in src
    assert "DRAFT_MODEL: ${{ vars.DRAFT_MODEL }}" in src


# ---------------------------------------------------------------------------
# Account errors vs paper errors
# ---------------------------------------------------------------------------
class _NotFound(Exception):
    status_code = 404


class _Auth(Exception):
    status_code = 401


@pytest.mark.parametrize("exc", [
    _NotFound(LIVE_404),
    _Auth("invalid x-api-key"),
    Exception("Your credit balance is too low to access the Anthropic API."),
])
def test_errors_that_would_fail_every_candidate_are_recognised(exc):
    assert pipeline._is_account_error(exc)


@pytest.mark.parametrize("exc", [
    Exception("lint failed: slide 2 body is 44 words"),
    Exception("Model did not return the tool call."),
    TimeoutError("read timed out"),
    _NotFound("404 tool_result block not found"),   # a 404 not about the model
])
def test_errors_about_one_paper_are_not(exc):
    assert not pipeline._is_account_error(exc)


# ---------------------------------------------------------------------------
# The wiring: the run actually stops, and stops red
# ---------------------------------------------------------------------------
def _study(i):
    from sources import Study
    return Study(source="europepmc", ext_id=f"MED:{i}", title=f"Paper {i}",
                 abstract="x" * 900, journal="Nature", doi=f"10.1/{i}",
                 pub_date="2026-12-01")


@pytest.fixture
def ci_env(monkeypatch):
    """The four dummy Meta values ci.yml supplies. run() builds a Settings
    object, and settings() raises SystemExit without them - which would make
    the first test below pass for the wrong reason, since it expects one."""
    for k in ("META_APP_ID", "META_APP_SECRET", "IG_ACCESS_TOKEN",
              "IG_BUSINESS_ACCOUNT_ID"):
        monkeypatch.setenv(k, "ci-placeholder")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")


def _passing_report():
    from vet import VetReport
    r = VetReport(key="k")
    r.verdict, r.score = "PASS", 60
    return r


def test_a_retired_model_stops_the_run_after_one_candidate(monkeypatch, ci_env):
    """THE REGRESSION. Sixteen candidates a day each tried and each failed
    identically, and the job reported success."""
    calls = []

    def draft(st, rep):
        calls.append(st.title)
        raise _NotFound(LIVE_404)

    monkeypatch.setattr(pipeline, "fetch_candidates",
                        lambda *a, **k: [_study(i) for i in range(16)])
    monkeypatch.setattr(pipeline, "vet", lambda *a, **k: _passing_report())
    monkeypatch.setattr(pipeline, "draft_post", draft)
    monkeypatch.setattr(pipeline, "save_ledger", lambda *a, **k: None)

    with pytest.raises(SystemExit) as e:
        pipeline.run(niche="nature", days=75)
    assert len(calls) == 1, f"kept trying after a retired model: {calls}"
    assert "STOPPED" in str(e.value)
    assert "DRAFT_MODEL" in str(e.value), "the message must name the fix"


def test_a_failure_about_one_paper_still_moves_on_to_the_next(monkeypatch, ci_env):
    """The fail-fast must not swallow the per-candidate behaviour that is
    correct: one bad paper is not a reason to stop."""
    calls = []

    def draft(st, rep):
        calls.append(st.title)
        raise Exception("lint failed: slide 2 body is 44 words")

    monkeypatch.setattr(pipeline, "fetch_candidates",
                        lambda *a, **k: [_study(i) for i in range(3)])
    monkeypatch.setattr(pipeline, "vet", lambda *a, **k: _passing_report())
    monkeypatch.setattr(pipeline, "draft_post", draft)
    monkeypatch.setattr(pipeline, "save_ledger", lambda *a, **k: None)

    assert pipeline.run(niche="nature", days=75) == []
    assert len(calls) == 3


# ---------------------------------------------------------------------------
# And the red run still opens the issue that says why
# ---------------------------------------------------------------------------
def test_the_report_step_runs_even_when_the_draft_step_fails():
    wf = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "daily-draft.yml").read_text())
    step = [s for s in wf["jobs"]["draft"]["steps"]
            if s.get("name", "").startswith("Report when nothing")][0]
    assert step["if"].startswith("always()"), step["if"]


def test_the_issue_names_the_api_as_the_cause():
    src = (ROOT / ".github" / "workflows" / "daily-draft.yml").read_text()
    assert "STOPPED: the model API refused" in src
    assert "The model API refused every request" in src


# ---------------------------------------------------------------------------
# THE SECOND FAILURE, 15 DEC: the replacement refused the request shape
#
# claude-sonnet-5-5 was the documented replacement for the retired model, and
# every draft then failed with
#
#     400 tool_choice: type "tool" and "any" are not supported for this model.
#
# Forcing the tool call is how every model call here gets JSON back. Newer
# models accept only `auto`/`none`. So: a default that accepts the forced
# call, and llm.call_tool() falling back to `auto` for one that does not.
# ---------------------------------------------------------------------------
import llm  # noqa: E402

LIVE_400 = ('400 tool_choice: type "tool" and "any" are not supported for '
            'this model. (request_id: req_011Ci3jFgoiYfgDYryBwyXEp, path: '
            '/v1/messages, type: invalid_request_error)')

# From platform.claude.com/docs/en/api/errors, 15 Dec 2026.
REJECTS_FORCED_TOOL = {"claude-sonnet-5-5", "claude-opus-5-5"}


def test_the_default_model_accepts_a_forced_tool_call():
    assert config.DEFAULT_DRAFT_MODEL not in REJECTS_FORCED_TOOL


class _BadRequest(Exception):
    status_code = 400


class _Block:
    def __init__(self, type, name=None, input=None):
        self.type, self.name, self.input = type, name, input


class _Resp:
    def __init__(self, *blocks):
        self.content = list(blocks)


class _Client:
    """Stands in for anthropic.Anthropic: records each request, replays a
    scripted list of responses or exceptions."""
    def __init__(self, *script):
        self.script, self.calls = list(script), []
        self.messages = self

    def create(self, **kw):
        self.calls.append(kw)
        nxt = self.script.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


SCHEMA = {"name": "answer", "description": "d",
          "input_schema": {"type": "object", "properties": {}}}


def test_a_model_that_refuses_forced_choice_is_retried_with_auto():
    """THE REGRESSION, at the call itself."""
    c = _Client(_BadRequest(LIVE_400),
                _Resp(_Block("tool_use", "answer", {"ok": 1})))
    assert llm.call_tool(c, "claude-sonnet-5-5", "sys", "hi", SCHEMA) == {"ok": 1}
    assert c.calls[0]["tool_choice"] == {"type": "tool", "name": "answer"}
    assert c.calls[1]["tool_choice"] == {"type": "auto"}
    assert "`answer` tool" in c.calls[1]["messages"][0]["content"]
    assert c.calls[1]["max_tokens"] >= llm.AUTO_MIN_TOKENS


def test_a_model_that_accepts_it_is_asked_once():
    c = _Client(_Resp(_Block("tool_use", "answer", {"ok": 1})))
    llm.call_tool(c, "claude-sonnet-5", "sys", "hi", SCHEMA)
    assert len(c.calls) == 1


def test_thinking_blocks_before_the_tool_call_are_skipped():
    """Newer models open with thinking blocks; content[0] is then not the
    tool call, and reading by position returns nothing."""
    c = _Client(_Resp(_Block("thinking"), _Block("text"),
                      _Block("tool_use", "answer", {"ok": 2})))
    assert llm.call_tool(c, "m", "s", "u", SCHEMA) == {"ok": 2}


def test_any_other_api_error_is_not_retried():
    """A retired model or a bad key must reach the caller unchanged, so the
    pipeline can tell it from a per-paper failure and stop."""
    c = _Client(_NotFound(LIVE_404))
    with pytest.raises(_NotFound):
        llm.call_tool(c, "m", "s", "u", SCHEMA)
    assert len(c.calls) == 1


def test_no_tool_call_at_all_is_an_error_not_an_empty_answer():
    c = _Client(_Resp(_Block("text")))
    with pytest.raises(RuntimeError):
        llm.call_tool(c, "m", "s", "u", SCHEMA)


def test_nothing_builds_its_own_model_request_any_more():
    """Two hand-rolled copies of the request is how one of them gets fixed
    and the other does not."""
    for f in (ROOT / "src").glob("*.py"):
        if f.name == "llm.py":
            continue
        code = "\n".join(l for l in f.read_text().splitlines()
                         if not l.lstrip().startswith("#"))
        assert "messages.create(" not in code, f.name
        assert "tool_choice" not in code, f.name


def test_the_live_400_is_recognised_as_account_wide():
    assert pipeline._is_account_error(_BadRequest(LIVE_400))


def test_the_same_unknown_error_twice_stops_the_run(monkeypatch, ci_env):
    """The backstop for errors nobody has listed yet. Two papers failing
    identically is not about the papers."""
    calls = []

    def draft(st, rep):
        calls.append(st.title)
        raise Exception(f"502 upstream exploded (request_id: req_{len(calls)})")

    monkeypatch.setattr(pipeline, "fetch_candidates",
                        lambda *a, **k: [_study(i) for i in range(16)])
    monkeypatch.setattr(pipeline, "vet", lambda *a, **k: _passing_report())
    monkeypatch.setattr(pipeline, "draft_post", draft)
    monkeypatch.setattr(pipeline, "save_ledger", lambda *a, **k: None)
    with pytest.raises(SystemExit):
        pipeline.run(niche="nature", days=75)
    assert len(calls) == 2, calls

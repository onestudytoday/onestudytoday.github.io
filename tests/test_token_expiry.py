"""
The token that died with the weekly refresh job green.

WHAT HAPPENED (7 Oct 2026): publishing failed with
    OAuthException 190 / subcode 463
    "Session has expired on Wednesday, 07-Oct-26 11:09:56 PDT"

The job that exists to prevent exactly this had run every Sunday and reported
"Token healthy" each time. Instagram-Login tokens are inspected through
graph.instagram.com/me, which does not report an expiry, and the probe filled
in `expires_at = 0` - the same value Facebook uses for a Page token that
genuinely never expires. So days_left was inf, inf is never <= the 20-day
threshold, and the refresh never ran. The alert is wired to `if: failure()`
and nothing ever failed.

Three things had to be true at once, and all three are now tested:
  * "unknown" must not read as "never"
  * an unknown expiry must trigger a refresh rather than a shrug
  * a refresh that leaves the token still dying must FAIL, so the alert fires

    python -m pytest tests/test_token_expiry.py -q
"""

import math
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import auth  # noqa: E402


def _info(expires_at, valid=True, kind="IG_USER"):
    return auth.TokenInfo(valid=valid, kind=kind, app_id="", expires_at=expires_at,
                          data_access_expires_at=0, scopes=[], raw={})


def _needs_refresh(info):
    """The condition ensure() applies."""
    return (not info.expiry_known) or (info.days_left <= auth.REFRESH_THRESHOLD_DAYS)


# ---------------------------------------------------------------------------
# "We do not know" is not "it never expires"
# ---------------------------------------------------------------------------
def test_an_unreported_expiry_is_not_treated_as_immortal():
    assert _info(None).expiry_known is False
    assert _info(None).never_expires is False


def test_a_page_token_with_no_expiry_still_reads_as_never():
    """Facebook really does return 0 for a Page token. That one is genuine."""
    assert _info(0).expiry_known is True
    assert _info(0).never_expires is True
    assert _info(0).days_left == math.inf


def test_an_unknown_expiry_compares_false_in_both_directions():
    """NaN on purpose. An unknown expiry must not slip through a "plenty of
    time left" test, whichever way a future caller writes the comparison."""
    d = _info(None).days_left
    assert math.isnan(d)
    assert not (d > auth.REFRESH_THRESHOLD_DAYS)
    assert not (d < auth.REFRESH_THRESHOLD_DAYS)


def test_the_instagram_login_probe_reports_unknown_not_never(monkeypatch):
    """THE line that caused it: the probe hardcoded expires_at=0."""
    class _R:
        status_code = 200
        @staticmethod
        def json():
            return {"id": "1784...", "username": "onestudytoday"}
    monkeypatch.setattr(auth.requests, "get", lambda *a, **k: _R())
    info = auth._probe_instagram_login("tok")
    assert info is not None
    assert info.expiry_known is False, "an IG-Login token still claims immortality"


# ---------------------------------------------------------------------------
# What ensure() decides
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("expires_at,should_refresh,why", [
    (None, True, "unknown expiry - the case that broke"),
    (0, False, "a genuine never-expiring Page token"),
    (int(time.time() + 45 * 86400), False, "45 days left"),
    (int(time.time() + 19 * 86400), True, "inside the 20-day threshold"),
    (int(time.time() - 86400), True, "already expired"),
])
def test_when_a_refresh_is_attempted(expires_at, should_refresh, why):
    assert _needs_refresh(_info(expires_at)) is should_refresh, why


def test_an_unknown_expiry_refreshes_every_run(monkeypatch):
    """Refreshing is idempotent and this runs weekly, so the cost of
    refreshing a token that did not need it is one API call. The cost of not
    refreshing one that did is the account going silent."""
    calls = []
    monkeypatch.setattr(auth, "inspect",
                        lambda tok=None: _info(None if not calls else
                                               int(time.time() + 59 * 86400)))
    monkeypatch.setattr(auth, "refresh",
                        lambda: calls.append(1) or {"access_token": "new",
                                                    "expires_in": 5184000,
                                                    "path": "ig_refresh"})
    monkeypatch.setattr(auth, "verify", lambda t: {"id": "1"})
    monkeypatch.setattr(auth, "persist", lambda t: {"github_secret": True})
    monkeypatch.setattr(auth, "_opt", lambda *a, **k: "")
    out = auth.ensure()
    assert calls, "an unknown expiry did not trigger a refresh"
    assert out["refreshed"] is True


# ---------------------------------------------------------------------------
# A refresh that does not actually help must FAIL, or the alert cannot fire
# ---------------------------------------------------------------------------
def test_a_refresh_that_leaves_the_token_dying_is_an_error(monkeypatch):
    dying = int(time.time() + 3 * 86400)
    monkeypatch.setattr(auth, "inspect", lambda tok=None: _info(dying))
    monkeypatch.setattr(auth, "refresh",
                        lambda: {"access_token": "new", "expires_in": 259200,
                                 "path": "ig_refresh"})
    monkeypatch.setattr(auth, "verify", lambda t: {"id": "1"})
    monkeypatch.setattr(auth, "persist", lambda t: {"github_secret": True})
    monkeypatch.setattr(auth, "_opt", lambda *a, **k: "")
    with pytest.raises(auth.AuthError) as e:
        auth.ensure()
    assert "still expires" in str(e.value)


def test_a_good_refresh_does_not_raise(monkeypatch):
    monkeypatch.setattr(auth, "inspect",
                        lambda tok=None: _info(int(time.time() + 59 * 86400)))
    monkeypatch.setattr(auth, "refresh",
                        lambda: {"access_token": "new", "expires_in": 5184000,
                                 "path": "ig_refresh"})
    monkeypatch.setattr(auth, "verify", lambda t: {"id": "1"})
    monkeypatch.setattr(auth, "persist", lambda t: {"github_secret": True})
    monkeypatch.setattr(auth, "_opt", lambda *a, **k: "")
    auth.ensure(force=True)       # must not raise


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def test_the_status_output_never_says_never_for_an_unknown_expiry():
    text = _info(None).human()
    assert "never" not in text.lower() or "UNKNOWN" in text
    assert "UNKNOWN" in text


# ---------------------------------------------------------------------------
# THE 60-DAY SILENCE
#
# A token minted on 7 Oct expired on 6 Dec having never once rotated. Eight
# weekly runs should have touched it. From outside, those eight silent
# Sundays were indistinguishable from eight healthy ones, because:
#
#   * the ONLY thing watching the token was the weekly job itself, and its
#     alert is wired to `if: failure()` - which can report a bad refresh but
#     cannot report NOT RUNNING;
#   * the only record a refresh ever happened was data/token_history.jsonl,
#     which .gitignore excludes and which lives on a runner that is thrown
#     away at the end of the job. Nothing could answer "when did this last
#     rotate?" from anywhere.
#
# A watchdog that can fail silently is not a watchdog. These tests are about
# the rotation date being durable, and about it reaching a surface that is
# actually looked at.
# ---------------------------------------------------------------------------
import json as _json                                        # noqa: E402
from pathlib import Path as _Path                           # noqa: E402

import auth as _auth                                        # noqa: E402

_ROOT = _Path(__file__).resolve().parent.parent


def _info(expires_at=None, valid=True):
    """A TokenInfo with the shape an Instagram-Login token really has: valid,
    and reporting no expiry at all."""
    return _auth.TokenInfo(valid=valid, kind="IG_USER", app_id="1",
                           expires_at=expires_at, data_access_expires_at=None,
                           scopes=[], raw={})


# conftest redirects auth.STATE_PATH into tmp for every test, so that no run
# can leave a real-looking rotation date in data/. These two tests are about
# the REAL path, so they take it from the module source rather than from the
# patched attribute.
_REAL_STATE = _ROOT / "data" / "token_state.json"


def test_the_rotation_date_is_written_somewhere_that_survives_the_runner():
    import re
    src = (_ROOT / "src" / "auth.py").read_text()
    m = re.search(r'STATE_PATH\s*=\s*ROOT\s*/\s*"([^"]+)"\s*/\s*"([^"]+)"', src)
    assert m, "STATE_PATH is no longer a plain path under the repo"
    assert m.group(1) == "data" and m.group(2).endswith(".json")


def test_the_rotation_record_is_not_gitignored():
    """token_history.jsonl IS ignored, deliberately - it carries token tails.
    If this new file lands in the same bucket the whole mechanism is a no-op
    on CI, which is the only place it runs."""
    import subprocess
    r = subprocess.run(["git", "check-ignore", "-q",
                        str(_REAL_STATE.relative_to(_ROOT))], cwd=_ROOT)
    assert r.returncode != 0, "data/token_state.json is gitignored"


def test_refreshing_records_when_it_happened(tmp_path, monkeypatch):
    monkeypatch.setattr(_auth, "STATE_PATH", tmp_path / "token_state.json")
    _auth.record_rotation(_info(), {"github_secret": True})
    saved = _json.loads((tmp_path / "token_state.json").read_text())
    assert saved["last_rotated_at"].endswith("Z")
    assert saved["written_to_secret"] is True
    assert _auth.rotation_age_days() < 1


def test_a_stale_rotation_is_reported_as_overdue(tmp_path, monkeypatch):
    """The sentence that would have caught this in week one."""
    monkeypatch.setattr(_auth, "STATE_PATH", tmp_path / "token_state.json")
    (tmp_path / "token_state.json").write_text(_json.dumps(
        {"last_rotated_at": "2026-10-07T12:00:00Z"}))
    line = _auth.health_line()
    assert "OVERDUE" in line.upper(), line


def test_never_having_rotated_is_reported_too(tmp_path, monkeypatch):
    monkeypatch.setattr(_auth, "STATE_PATH", tmp_path / "nope.json")
    assert "no refresh has ever been recorded" in _auth.health_line()


def test_the_card_never_calls_meta_to_render_a_status_line(monkeypatch):
    """THE REGRESSION. The first version called inspect(), which makes a live
    HTTPS request to graph.instagram.com - from the daily draft, from every
    revise/reimage/reniche, and from CI, which supplies dummy Meta
    credentials and would therefore fire real requests at Meta with a junk
    token on every push. A status line is not worth a network call, least of
    all on a path whose job is to render a page."""
    def boom(*a, **k):
        raise AssertionError("health_line() made a network call")
    monkeypatch.setattr(_auth, "inspect", boom)
    monkeypatch.setattr(_auth.requests, "get", boom)
    monkeypatch.setattr(_auth.requests, "post", boom)
    _auth.health_line()                   # must not raise


def test_the_health_line_needs_no_credentials_at_all(monkeypatch):
    """settings() signals a missing credential with SystemExit, which is NOT
    caught by `except Exception` - a trap this repo has hit five times. The
    card is built by steps given dummy Meta values or none, so the line has
    to come from disk and never go near settings()."""
    import config
    def boom(*a, **k):
        raise SystemExit("Missing required setting: META_APP_ID")
    monkeypatch.setattr(config, "settings", boom)
    _auth.health_line()                   # must not raise


def test_an_expired_token_says_so_in_words(tmp_path, monkeypatch):
    import time as _t
    monkeypatch.setattr(_auth, "STATE_PATH", tmp_path / "token_state.json")
    (tmp_path / "token_state.json").write_text(_json.dumps(
        {"last_rotated_at": "2026-10-07T12:00:00Z",
         "expiry_known": True, "expires_at": _t.time() - 5 * 86400}))
    assert "EXPIRED 5 days ago" in _auth.health_line()


def test_a_refresh_that_could_not_be_saved_is_called_out(tmp_path, monkeypatch):
    """A rotation that never reached the secret is the exact failure that
    cost sixty days, and from the outside it looks like a successful one."""
    monkeypatch.setattr(_auth, "STATE_PATH", tmp_path / "token_state.json")
    (tmp_path / "token_state.json").write_text(_json.dumps(
        {"last_rotated_at": _auth.datetime.now(
            _auth.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "written_to_secret": False}))
    assert "could NOT be written back" in _auth.health_line()


def test_the_review_card_carries_the_token_line():
    """Wiring. The weekly job cannot report that it is not running; the daily
    card can, and the card is the surface that gets read."""
    import issue
    src = (_ROOT / "src" / "issue.py").read_text()
    assert "_token_line" in src
    assert "| instagram token |" in src
    assert callable(issue._token_line)


def test_the_bootstrap_token_is_never_a_workflow_input():
    """Dispatch inputs are shown on the run page and this repository is
    public. An hour is long enough for a reader to exchange a short-lived
    token for sixty days of their own, so it arrives as a SECRET."""
    import yaml
    wf = yaml.safe_load(
        (_ROOT / ".github/workflows/token-refresh.yml").read_text())
    inputs = (wf[True]["workflow_dispatch"] or {}).get("inputs") or {}
    for name, spec in inputs.items():
        assert spec.get("type") != "string", (
            f"input {name!r} takes free text - a token could be pasted there")
    src = (_ROOT / ".github/workflows/token-refresh.yml").read_text()
    assert "IG_BOOTSTRAP_TOKEN: ${{ secrets.IG_BOOTSTRAP_TOKEN }}" in src


def test_the_refresh_runs_more_than_once_a_week():
    """Weekly meant a failure had seven days to go unnoticed, and eight
    chances that all failed the same way."""
    import yaml
    wf = yaml.safe_load(
        (_ROOT / ".github/workflows/token-refresh.yml").read_text())
    assert len(wf[True]["schedule"]) >= 2


def test_the_workflow_can_commit_the_rotation_date():
    """contents: read would make the recording step fail every time - and a
    permissions block replaces the defaults outright."""
    import yaml
    wf = yaml.safe_load(
        (_ROOT / ".github/workflows/token-refresh.yml").read_text())
    assert wf["permissions"]["contents"] == "write"
    assert wf["permissions"]["issues"] == "write"

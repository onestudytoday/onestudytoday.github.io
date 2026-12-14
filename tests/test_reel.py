"""
Tests for Reel generation and Reel publishing.

Weighted toward the failure modes that are EXPENSIVE rather than the ones that
are easy to test. A Reel that is malformed does not fail loudly at build time -
it fails hours later, in a different workflow run, as a bare
`status_code: ERROR` from Meta carrying no explanation at all. So the checks
that matter are the ones that catch a bad file before it is ever named to the
API, and the cross-runner assumption about WHERE the file has to exist.

    python -m pytest tests/ -q
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pipeline                      # noqa: E402
import publish as publish_mod        # noqa: E402
import reel                          # noqa: E402

HAS_FFMPEG = reel.ffmpeg_available()
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


def _slides(n=3, size=(1080, 1350)):
    out = []
    for i in range(n):
        im = Image.new("RGB", size, (10 + i * 40, 20, 30))
        out.append(im)
    return out


def _slide_files(tmp_path, n=3, ext="jpg"):
    d = tmp_path / "slides"
    d.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, im in enumerate(_slides(n)):
        p = d / f"{i:02d}_slide.{ext}"
        im.save(p, "JPEG" if ext == "jpg" else "PNG")
        paths.append(p)
    return paths


# ---------------------------------------------------------------------------
# Frame composition — pure PIL, no ffmpeg needed
# ---------------------------------------------------------------------------
def test_frames_are_9x16_regardless_of_slide_shape():
    """Slides are 4:5. Reels are 9:16. Every frame must be the target shape."""
    frames = list(reel.compose_frames(_slides(2), slide_seconds=0.2,
                                      xfade_seconds=0.1))
    assert frames, "no frames composed"
    assert all(f.size == (reel.W, reel.H) for f in frames)
    assert (reel.W, reel.H) == (1080, 1920)


def test_frame_count_matches_requested_duration():
    fps, hold, xf = 30, 1.0, 0.2
    n = len(list(reel.compose_frames(_slides(3), fps=fps, slide_seconds=hold,
                                     xfade_seconds=xf)))
    # 2 slides shortened by the crossfade, 1 full-length final slide, plus the
    # crossfade frames themselves.
    expected = 2 * (30 - 6) + 30 + 2 * 6
    assert n == expected, f"expected {expected} frames, got {n}"


def test_video_is_long_enough_to_be_a_legal_reel():
    """Meta's floor is 3 seconds. The defaults must clear it for a short post.

    A 2-slide post is the minimum this pipeline will build, so it is the case
    that decides whether the defaults are safe.
    """
    n = len(list(reel.compose_frames(_slides(2))))
    assert n / reel.FPS >= reel.MIN_DURATION_S


def test_compose_frames_is_a_generator_not_a_list():
    """500 full-res frames in memory at once is ~3GB and kills a CI runner."""
    g = reel.compose_frames(_slides(2))
    assert hasattr(g, "__next__") and not isinstance(g, list)


def test_no_frames_for_no_slides():
    assert list(reel.compose_frames([])) == []


def test_bad_background_colour_falls_back_instead_of_crashing():
    for bad in ("", "not-a-colour", "#ZZZ", None):
        frames = list(reel.compose_frames(_slides(2), bg=bad, slide_seconds=0.1,
                                          xfade_seconds=0.0))
        assert frames and frames[0].size == (reel.W, reel.H)


# ---------------------------------------------------------------------------
# Where the slides are read from — the cross-runner seam
# ---------------------------------------------------------------------------
def test_slide_paths_reads_committed_docs_img_not_gitignored_out_posts(tmp_path,
                                                                      monkeypatch):
    """The bug that stopped this account publishing for two weeks, in a new place.

    out/posts/ is gitignored scratch that exists only on the runner that
    rendered it. docs/img/ is committed and therefore still present on the
    later publish runner. A Reel must be built from the committed copy.
    """
    docs = tmp_path / "docs"
    (docs / "img" / "POST").mkdir(parents=True)
    for name in ("01.jpg", "02.jpg"):
        Image.new("RGB", (10, 12)).save(docs / "img" / "POST" / name)
    (tmp_path / "out" / "posts" / "POST").mkdir(parents=True)

    monkeypatch.setattr(reel, "DOCS", docs)
    got = reel.slide_paths("POST")
    assert [p.name for p in got] == ["01.jpg", "02.jpg"]
    assert all("docs" in str(p) for p in got)


def test_slide_paths_empty_for_unknown_post(tmp_path, monkeypatch):
    monkeypatch.setattr(reel, "DOCS", tmp_path)
    assert reel.slide_paths("nope") == []


def test_build_reel_refuses_fewer_than_two_slides(tmp_path, monkeypatch):
    monkeypatch.setattr(reel, "DOCS", tmp_path)
    with pytest.raises(reel.ReelError) as e:
        reel.build_reel("POST", images=_slide_files(tmp_path, n=1))
    assert "at least 2" in str(e.value)


def test_reel_public_url_matches_the_slide_image_base():
    url = reel.reel_public_url("2026-08-27-wildcard-abc",
                               "https://onestudytoday.github.io/img")
    assert url == ("https://onestudytoday.github.io/img/"
                   "2026-08-27-wildcard-abc/reel.mp4")


def test_reel_public_url_requires_a_base():
    with pytest.raises(reel.ReelError):
        reel.reel_public_url("x", "")


# ---------------------------------------------------------------------------
# Real encode — the only test that proves the file Meta receives is valid
# ---------------------------------------------------------------------------
@needs_ffmpeg
def test_encoded_reel_meets_every_documented_meta_requirement(tmp_path):
    dest = tmp_path / "reel.mp4"
    info = reel.build_reel("POST", images=_slide_files(tmp_path, n=3), dest=dest)

    assert dest.exists()
    assert (info["width"], info["height"]) == (1080, 1920)
    assert info["vcodec"] == "h264"
    assert info["acodec"] == "aac", "a silent AAC track must always be muxed in"
    assert info["pix_fmt"] == "yuv420p"
    assert reel.MIN_DURATION_S <= info["duration"] <= reel.MAX_DURATION_S
    assert info["bytes"] <= reel.MAX_BYTES


@needs_ffmpeg
def test_moov_atom_is_at_the_front(tmp_path):
    """-movflags +faststart. Without it Meta's fetch can fail with a bare ERROR.

    This is the single most common self-inflicted Reels failure and it is
    invisible in every other check - the file plays perfectly locally.
    """
    dest = tmp_path / "reel.mp4"
    reel.build_reel("POST", images=_slide_files(tmp_path, n=2), dest=dest)
    head = dest.read_bytes()[:400_000]
    moov, mdat = head.find(b"moov"), head.find(b"mdat")
    assert moov >= 0, "moov atom not found near the start of the file"
    assert mdat < 0 or moov < mdat, "moov must precede mdat (faststart)"


@needs_ffmpeg
def test_reel_stays_small_enough_to_commit(tmp_path):
    """Every Reel is committed so Pages can serve it, and the publish workflow
    clones with fetch-depth: 0 every 15 minutes. Size is a repo-health issue,
    not just an API limit."""
    dest = tmp_path / "reel.mp4"
    info = reel.build_reel("POST", images=_slide_files(tmp_path, n=5), dest=dest)
    assert info["bytes"] < 8 * 1024 * 1024, (
        f"{info['bytes'] / 1e6:.1f}MB per Reel is too heavy to commit weekly")


@needs_ffmpeg
def test_verify_rejects_a_file_with_no_audio_stream(tmp_path):
    silent = tmp_path / "noaudio.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", "color=c=black:s=1080x1920:d=4", "-c:v", "libx264",
         "-pix_fmt", "yuv420p", str(silent)], check=True, timeout=180)
    with pytest.raises(reel.ReelError) as e:
        reel.verify(silent)
    assert "audio" in str(e.value).lower()


@needs_ffmpeg
def test_verify_rejects_a_video_shorter_than_the_three_second_floor(tmp_path):
    short = tmp_path / "short.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", "color=c=black:s=640x480:d=1.5",
         "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
         str(short)], check=True, timeout=180)
    with pytest.raises(reel.ReelError) as e:
        reel.verify(short)
    assert "at least" in str(e.value)


def test_missing_ffmpeg_gives_an_actionable_error(monkeypatch):
    monkeypatch.setattr(reel.shutil, "which", lambda _: None)
    with pytest.raises(reel.ReelError) as e:
        reel._require_ffmpeg()
    assert "apt-get install" in str(e.value)


# ---------------------------------------------------------------------------
# Publishing a Reel
# ---------------------------------------------------------------------------
def _approved(post_id="2026-08-28-wildcard-abc", niche="wildcard"):
    return {"id": post_id, "status": "approved", "niche": niche,
            "cover": {"headline": "A finding", "kicker": "Nature"},
            "study": {"doi": f"10.1000/{post_id}", "title": "T", "journal": "Nature"}}


def test_publish_reel_refuses_an_unapproved_post():
    post = _approved()
    post["status"] = "draft"
    with pytest.raises(publish_mod.PublishError) as e:
        publish_mod.publish_reel(post, "https://x.test/reel.mp4", live=False)
    assert "not 'approved'" in str(e.value)


def test_publish_reel_refuses_without_a_video_url():
    with pytest.raises(publish_mod.PublishError):
        publish_mod.publish_reel(_approved(), "", live=False)


def test_publish_reel_dry_run_sends_nothing(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("no network call may happen on a dry run")
    monkeypatch.setattr(publish_mod, "_post", boom)
    monkeypatch.setattr(publish_mod, "check_quota", boom)
    monkeypatch.setattr(publish_mod, "build_caption", lambda p: "caption")
    monkeypatch.setattr(publish_mod, "caption_stats", lambda c: {})
    res = publish_mod.publish_reel(_approved(), "https://x.test/reel.mp4", live=False)
    assert res["mode"].startswith("DRY RUN")
    assert res["kind"] == "REELS"


def test_wait_ready_treats_published_as_terminal_not_as_a_timeout(monkeypatch):
    """PUBLISHED means this media is ALREADY LIVE.

    The old loop polled through it to "never became ready", which reads as a
    transient failure and invites a retry - i.e. posting the same thing twice.
    That is the exact class of bug the 24 Aug audit was written about.
    """
    class FakeResp:
        @staticmethod
        def json():
            return {"status_code": "PUBLISHED"}

    monkeypatch.setattr(publish_mod.requests, "get", lambda *a, **kw: FakeResp())
    monkeypatch.setattr(publish_mod, "settings", lambda: _FakeSettings())
    with pytest.raises(publish_mod.PublishError) as e:
        publish_mod.wait_ready("123", max_polls=2, poll_seconds=0)
    assert "ALREADY LIVE" in str(e.value)


def test_wait_ready_treats_expired_as_terminal(monkeypatch):
    class FakeResp:
        @staticmethod
        def json():
            return {"status_code": "EXPIRED"}

    monkeypatch.setattr(publish_mod.requests, "get", lambda *a, **kw: FakeResp())
    monkeypatch.setattr(publish_mod, "settings", lambda: _FakeSettings())
    with pytest.raises(publish_mod.PublishError) as e:
        publish_mod.wait_ready("123", max_polls=99, poll_seconds=0)
    assert "EXPIRED" in str(e.value)


class _FakeSettings:
    graph = "https://graph.test/v23.0"
    ig_access_token = "tok"
    ig_business_account_id = "17841400000000000"
    public_image_base = "https://onestudytoday.github.io/img"


# ---------------------------------------------------------------------------
# Pipeline wiring: which format goes out
# ---------------------------------------------------------------------------
def test_reel_niches_default_to_the_friday_wildcard(monkeypatch):
    monkeypatch.delenv("REEL_NICHES", raising=False)
    assert pipeline.wants_reel("wildcard") is True
    assert pipeline.wants_reel("nature") is False


def test_reel_niches_configurable_and_disableable(monkeypatch):
    monkeypatch.setenv("REEL_NICHES", "nature,health")
    assert pipeline.wants_reel("nature") is True
    assert pipeline.wants_reel("wildcard") is False
    # "off" is the sentinel, NOT "". An empty env var means "unset" throughout
    # this codebase (config._opt), because Actions sets undefined vars to "" -
    # so "" has to keep meaning "use the default" or the ALLOW_PREPRINTS class
    # of silent-wrong-behaviour bug comes straight back.
    monkeypatch.setenv("REEL_NICHES", "off")
    assert pipeline.wants_reel("wildcard") is False
    assert pipeline.wants_reel("nature") is False


def test_empty_reel_niches_means_unset_not_off(monkeypatch):
    """Guards the _opt empty-vs-unset contract at this call site."""
    monkeypatch.setenv("REEL_NICHES", "")
    assert pipeline.wants_reel("wildcard") is True, (
        "an empty env var must fall back to the default, as _opt documents; "
        "use REEL_NICHES=off to disable")


def test_reel_niche_without_a_committed_mp4_falls_back_to_carousel(tmp_path,
                                                                   monkeypatch,
                                                                   capsys):
    """A missing Reel must not stop the post going out.

    Wrong format is a bad day. Nothing published is a broken account.
    """
    docs = tmp_path / "docs"
    post = _approved()
    img = docs / "img" / post["id"]
    img.mkdir(parents=True)
    for n in ("01.jpg", "02.jpg"):
        (img / n).write_bytes(b"x")
    # deliberately NO reel.mp4

    monkeypatch.setenv("REEL_NICHES", "wildcard")
    monkeypatch.setattr(pipeline, "DOCS", docs)
    monkeypatch.setattr(pipeline, "OUT", tmp_path / "out")
    monkeypatch.setattr(publish_mod, "public_urls",
                        lambda j, pid: [f"https://x.test/{pid}/{p.name}" for p in j])
    called = {}
    monkeypatch.setattr(publish_mod, "publish",
                        lambda p, urls, live: called.setdefault("carousel", True)
                        or {"mode": "DRY RUN"})
    monkeypatch.setattr(publish_mod, "publish_reel",
                        lambda *a, **kw: pytest.fail("must not publish a Reel"))

    f = tmp_path / "q.json"
    f.write_text(json.dumps(post))
    pipeline._publish_one(f, post, live=False)
    assert called.get("carousel")
    assert "no reel.mp4" in capsys.readouterr().out


def test_reel_niche_with_a_committed_mp4_publishes_a_reel(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    post = _approved()
    img = docs / "img" / post["id"]
    img.mkdir(parents=True)
    for n in ("01.jpg", "02.jpg"):
        (img / n).write_bytes(b"x")
    (img / "reel.mp4").write_bytes(b"fake-mp4")

    monkeypatch.setenv("REEL_NICHES", "wildcard")
    monkeypatch.setattr(pipeline, "DOCS", docs)
    monkeypatch.setattr(pipeline, "OUT", tmp_path / "out")
    monkeypatch.setattr(pipeline, "settings", lambda: _FakeSettings())
    monkeypatch.setattr(publish_mod, "public_urls",
                        lambda j, pid: [f"https://x.test/{pid}/{p.name}" for p in j])
    monkeypatch.setattr(publish_mod, "publish",
                        lambda *a, **kw: pytest.fail("must not publish a carousel"))
    seen = {}

    def fake_reel(p, url, live, **kw):
        seen["url"] = url
        return {"mode": "DRY RUN", "kind": "REELS"}

    monkeypatch.setattr(publish_mod, "publish_reel", fake_reel)

    f = tmp_path / "q.json"
    f.write_text(json.dumps(post))
    res = pipeline._publish_one(f, post, live=False)
    assert res["kind"] == "REELS"
    assert seen["url"].endswith(f"/{post['id']}/reel.mp4")
    assert seen["url"].startswith("https://")


# ---------------------------------------------------------------------------
# The Friday feature Reel: one still, held.
#
# The carousel-derived format reads as a slideshow - this module's own
# docstring said so before the first one was published, and publishing it
# confirmed it. These cover the other shape: a single image with nothing to
# swipe past, and audio that is actually allowed to be there.
# ---------------------------------------------------------------------------
def test_feature_frames_are_all_reel_sized():
    im = Image.new("RGB", (1080, 1350), (10, 20, 30))
    frames = list(reel.feature_frames(im, seconds=1.0, fps=6))
    assert len(frames) == 6
    assert all(f.size == (reel.W, reel.H) for f in frames)


def test_the_still_actually_moves():
    """A perfectly static video reads as a broken upload in some players, and
    the push is the only thing separating this from a JPEG."""
    im = Image.new("RGB", (1080, 1350))
    for x in range(0, 1080, 4):                    # vertical stripes to compare
        for y in range(1350):
            im.putpixel((x, y), (255, 255, 255))
    frames = list(reel.feature_frames(im, seconds=1.0, fps=6))
    assert frames[0].tobytes() != frames[-1].tobytes()


def test_a_feature_reel_refuses_a_missing_image(tmp_path):
    with pytest.raises(reel.ReelError) as e:
        reel.build_feature_reel("POST", tmp_path / "nope.jpg")
    assert "no such image" in str(e.value)


def test_a_feature_reel_refuses_to_be_too_short(tmp_path):
    """Meta rejects anything under 3s with an error that does not say so."""
    img = tmp_path / "a.jpg"
    Image.new("RGB", (1080, 1350)).save(img)
    with pytest.raises(reel.ReelError) as e:
        reel.build_feature_reel("POST", img, seconds=1.0)
    assert "at least" in str(e.value)


def test_a_feature_reel_validates_its_post_id(tmp_path):
    img = tmp_path / "a.jpg"
    Image.new("RGB", (1080, 1350)).save(img)
    with pytest.raises(reel.ReelError):
        reel.build_feature_reel("../../etc/passwd", img)


def test_encode_refuses_an_audio_file_that_is_not_there(tmp_path):
    with pytest.raises(reel.ReelError) as e:
        reel.encode(tmp_path, tmp_path / "out.mp4", audio=tmp_path / "ghost.mp3")
    assert "does not exist" in str(e.value)


def test_no_audio_folder_means_silence_not_a_crash(tmp_path, monkeypatch):
    """Nothing is bundled with the repo, so this is the normal case."""
    monkeypatch.setattr(reel, "AUDIO_DIR", tmp_path / "nothing-here")
    assert reel.pick_audio() is None


def test_naming_a_track_that_is_not_there_is_an_error(tmp_path, monkeypatch):
    """Silently falling back to silence would mean discovering on the grid
    that the Reel you thought had music does not."""
    monkeypatch.setattr(reel, "AUDIO_DIR", tmp_path)
    (tmp_path / "calm.mp3").write_bytes(b"not really audio")
    assert reel.pick_audio("calm") == tmp_path / "calm.mp3"
    with pytest.raises(reel.ReelError):
        reel.pick_audio("something-else")


def test_normalise_clip_refuses_a_missing_file(tmp_path):
    with pytest.raises(reel.ReelError):
        reel.normalise_clip(tmp_path / "ghost.mp4", tmp_path / "out.mp4")


@needs_ffmpeg
def test_a_feature_reel_encodes_to_spec(tmp_path):
    img = tmp_path / "cover.jpg"
    Image.new("RGB", (1080, 1350), (20, 40, 90)).save(img, "JPEG")
    info = reel.build_feature_reel("POST", img, seconds=4.0,
                                   dest=tmp_path / "reel.mp4")
    assert info["kind"] == "feature"
    assert 3.5 <= info["duration"] <= 4.5
    assert info["bytes"] < reel.MAX_BYTES


@needs_ffmpeg
def test_short_music_is_looped_to_fill_the_whole_reel(tmp_path):
    """A 2s track under a 6s still would otherwise leave 4s of silence, which
    reads as the video having broken half way through."""
    img = tmp_path / "cover.jpg"
    Image.new("RGB", (1080, 1350), (20, 40, 90)).save(img, "JPEG")
    tone = tmp_path / "tone.m4a"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", "sine=frequency=440:duration=2", "-c:a", "aac",
                    str(tone)], check=True)
    dest = tmp_path / "reel.mp4"
    reel.build_feature_reel("POST", img, audio=tone, seconds=6.0, dest=dest)
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=duration", "-of", "csv=p=0", str(dest)],
        capture_output=True, text=True).stdout.strip()
    assert float(out) > 5.0, f"audio stopped early: {out}s"


@needs_ffmpeg
def test_a_landscape_clip_is_letterboxed_not_cropped(tmp_path):
    """Cropping landscape footage to 9:16 throws away most of the frame, which
    for a labelled diagram usually removes the actual subject."""
    src = tmp_path / "wide.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc=size=1920x1080:duration=2:rate=30",
                    "-pix_fmt", "yuv420p", str(src)], check=True)
    dest = tmp_path / "out.mp4"
    info = reel.normalise_clip(src, dest, seconds=4.0)
    assert info["kind"] == "clip"
    geom = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height", "-of", "csv=p=0", str(dest)],
        capture_output=True, text=True).stdout.strip()
    assert geom == f"{reel.W},{reel.H}"


@needs_ffmpeg
def test_a_short_clip_is_looped_to_the_requested_length(tmp_path):
    src = tmp_path / "short.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc=size=640x480:duration=2:rate=30",
                    "-pix_fmt", "yuv420p", str(src)], check=True)
    info = reel.normalise_clip(src, tmp_path / "out.mp4", seconds=7.0)
    assert info["duration"] >= 6.5


# ---------------------------------------------------------------------------
# COLOUR RANGE, which is what "pix_fmt is yuvj420p" was really reporting
#
# Five reel tests went red in CI on 14 Dec with
#
#     reel.mp4 pix_fmt is yuvj420p, expected yuv420p
#
# while passing on every machine with an older ffmpeg. The slides are JPEGs
# and JPEG is FULL range; `-pix_fmt yuv420p` converts the pixel format and
# leaves the range alone, and whether ffprobe then folds full-range yuv420p
# back into the name "yuvj420p" depends on the build. So the encode asks for
# an outcome on one ffmpeg and specifies it on another - which is not a thing
# to leave to the runner image, because the failure it causes at Meta is a
# bare `status_code: ERROR` hours later in a different workflow run.
# ---------------------------------------------------------------------------
@needs_ffmpeg
def test_the_encode_forces_limited_range_not_just_a_pixel_format(tmp_path):
    dest = tmp_path / "reel.mp4"
    info = reel.build_reel("POST", images=_slide_files(tmp_path, n=2), dest=dest)
    assert info["pix_fmt"] == "yuv420p"
    assert str(info.get("color_range") or "").lower() != "pc", info


@needs_ffmpeg
def test_the_feature_reel_forces_it_too(tmp_path):
    from PIL import Image
    img = tmp_path / "cover.jpg"
    Image.new("RGB", (1080, 1350), (20, 40, 90)).save(img, "JPEG")
    info = reel.build_feature_reel("POST", img, seconds=4.0,
                                   dest=tmp_path / "f.mp4")
    assert info["pix_fmt"] == "yuv420p"
    assert str(info.get("color_range") or "").lower() != "pc", info


def _captured_encode_argv(monkeypatch, build):
    """The ffmpeg command line both builders actually hand to subprocess.

    Asserted against the COMMAND, not against the source text. Grepping the
    file for the constant's name passes just as happily when the constant is
    defined, mentioned twice in a comment, and used nowhere - which is
    exactly what the first version of this test did, and both mutations of
    the fix survived it.
    """
    seen = []
    real = reel.subprocess.run

    def spy(cmd, *a, **k):
        if isinstance(cmd, (list, tuple)):
            seen.append(list(cmd))
        return real(cmd, *a, **k)

    monkeypatch.setattr(reel.subprocess, "run", spy)
    try:
        build()
    except Exception:
        pass            # the encode may fail without ffmpeg; the argv is the point
    return [c for c in seen if "libx264" in c]


@pytest.mark.parametrize("which", ["slideshow", "feature"])
def test_both_encoders_pin_the_range_in_the_filter_graph(which, tmp_path,
                                                          monkeypatch):
    """A filter is the difference between asking the encoder for an outcome
    and specifying it. Reduced back to `-pix_fmt yuv420p` alone, the next
    ffmpeg bump in the runner image reopens the bug."""
    from PIL import Image
    if which == "slideshow":
        build = lambda: reel.build_reel(
            "POST", images=_slide_files(tmp_path, n=2),
            dest=tmp_path / "a.mp4")
    else:
        img = tmp_path / "cover.jpg"
        Image.new("RGB", (1080, 1350), (20, 40, 90)).save(img, "JPEG")
        build = lambda: reel.build_feature_reel(
            "POST", img, seconds=4.0, dest=tmp_path / "b.mp4")

    cmds = _captured_encode_argv(monkeypatch, build)
    assert cmds, f"no libx264 encode was run for {which}"
    cmd = cmds[-1]
    vf = cmd[cmd.index("-vf") + 1] if "-vf" in cmd else ""
    assert reel.PIX_FILTER in vf, (
        f"{which} does not force the range in its filter graph: -vf {vf!r}")
    assert "-color_range" in cmd and cmd[cmd.index("-color_range") + 1] == "tv"


@needs_ffmpeg
def test_a_full_range_file_is_caught_rather_than_published(tmp_path):
    """The guard itself, against a file deliberately encoded the wrong way -
    which is exactly what the old command produced on the newer ffmpeg."""
    import subprocess as _sp
    frames = _slide_files(tmp_path, n=2)
    seq = tmp_path / "seq"
    seq.mkdir()
    for i, f in enumerate(frames, start=1):
        (seq / f"{i:06d}.jpg").write_bytes(f.read_bytes())
    bad = tmp_path / "bad.mp4"
    # Looped, so the clip clears MIN_DURATION_S and the range check is what
    # the test actually reaches.
    _sp.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", "30",
             "-stream_loop", "-1", "-i", str(seq / "%06d.jpg"),
             "-f", "lavfi", "-i",
             "anullsrc=channel_layout=stereo:sample_rate=44100",
             "-c:v", "libx264", "-r", "30", "-t", "4",
             "-c:a", "aac", "-shortest", str(bad)], check=True)
    with pytest.raises(reel.ReelError) as e:
        reel.verify(bad)
    assert "yuvj420p" in str(e.value) or "full colour range" in str(e.value)
    assert "PIX_FILTER" in str(e.value)



@needs_ffmpeg
def test_a_limited_looking_file_that_is_really_full_range_is_still_caught(
        tmp_path):
    """pix_fmt and colour range can disagree: this file reports yuv420p and
    is tagged pc. The pix_fmt check waves it through, so the range check is
    the only thing standing between it and Meta's bare ERROR."""
    import subprocess as _sp
    frames = _slide_files(tmp_path, n=2)
    seq = tmp_path / "seq2"
    seq.mkdir()
    for i, f in enumerate(frames, start=1):
        (seq / f"{i:06d}.jpg").write_bytes(f.read_bytes())
    bad = tmp_path / "pc.mp4"
    _sp.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", "30",
             "-stream_loop", "-1", "-i", str(seq / "%06d.jpg"),
             "-f", "lavfi", "-i",
             "anullsrc=channel_layout=stereo:sample_rate=44100",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-color_range", "pc",
             "-r", "30", "-t", "4", "-c:a", "aac", "-shortest", str(bad)],
            check=True)
    probed = reel._probe(bad)
    v = next(s for s in probed["streams"] if s["codec_type"] == "video")
    if v["pix_fmt"] != "yuv420p":
        # On ffmpeg 6 the two are welded together: ask for yuv420p with pc
        # range and ffprobe calls the result yuvj420p, so the pix_fmt check
        # catches it and this one cannot be reached. The decoupling only
        # exists on the newer ffmpeg - which is the build this guard is for,
        # and the build CI actually runs.
        pytest.skip(f"this ffmpeg folds range into the name ({v['pix_fmt']}); "
                    f"the range check cannot be isolated here")
    assert str(v.get("color_range")).lower() == "pc"
    with pytest.raises(reel.ReelError) as e:
        reel.verify(bad)
    assert "full colour range" in str(e.value)

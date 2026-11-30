"""The speech gate (crewcut/cut/speechgate.py): no double take and no clipped word in a preview card.

The faults of 30 Nov 2026 in small synthetic form: a sentence broken off and said again (039 v013), a repeat the
script asks for, a cut edge in loud sound (041 "gratis", 042 word rest at 41.8 s), and the card refused until the
Editor fixed it. No speech model runs here: the engine and the source audio are fakes.
"""

import json
import shutil
import subprocess

import numpy as np
import pytest

from crewcut import approvals, db, paths
from crewcut.conductor import queue
from crewcut.cut import speechgate as sg

RATE = 16000
needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                  reason="ffmpeg is not installed")


def words_of(text: str, start: float = 0.0, step: float = 0.3, pause_after: dict | None = None) -> list[dict]:
    out, t = [], start
    for k, w in enumerate(text.split()):
        out.append({"w": w, "s": round(t, 2), "e": round(t + step - 0.05, 2)})
        t += step + (pause_after or {}).get(k, 0.0)
    return out


# ---- double takes ------------------------------------------------------------------------------------------------
def test_a_restarted_sentence_is_a_double_take():
    # 039 v013: "und das Ganze funktioniert mit jedem Experten von dem" broken off, then the whole sentence again
    w = words_of("Und das Ganze funktioniert mit jedem Experten von dem Und das Ganze funktioniert mit jedem "
                 "Experten, von dem du lernen willst.", start=15.14, pause_after={8: 0.3})
    rows = sg.double_takes(w, ["Und das Ganze funktioniert mit jedem Experten, von dem du lernen willst."])
    assert len(rows) == 1
    r = rows[0]
    assert r["kind"] == "restart" and r["count"] == 9 and not r.get("intended")
    assert r["words"] == "und das ganze funktioniert mit jedem experten von dem"
    assert r["first"][0] == 15.14 and r["second"][0] > r["first"][1]


def test_a_short_restart_and_a_repeat_with_words_between():
    rows = sg.double_takes(words_of("So ich habe so ich habe das gebaut"))
    assert [r["kind"] for r in rows] == ["restart"] and rows[0]["words"] == "so ich habe"
    # a run of four words twice within 20 s, other words between: a repeat (a select taken twice)
    w = words_of("Das läuft auf deinem eigenen Laptop und kostet nichts Das läuft auf deinem eigenen Laptop")
    rows = sg.double_takes(w)
    assert [(r["kind"], r["count"]) for r in rows] == [("repeat", 6)]
    # a filler between a broken start and the new one is still a restart
    rows = sg.double_takes(words_of("und das ganze äh und das ganze funktioniert"))
    assert [(r["kind"], r["between"]) for r in rows] == [("restart", "äh")]


def test_an_intended_repeat_from_the_script_passes():
    script = ["Das kostet dich keinen Cent. Wirklich, das kostet dich keinen Cent. Jeden Tag, jeden Tag."]
    w = words_of("Das kostet dich keinen Cent wirklich das kostet dich keinen Cent jeden Tag jeden Tag")
    rows = sg.double_takes(w, script)
    assert rows and all(r.get("intended") for r in rows)
    # the same words without the script are a double take
    assert not any(r.get("intended") for r in sg.double_takes(w, []))


def test_a_misheard_name_still_finds_the_repeat_in_the_script():
    # the recognizer spells the name its own way; 3 of 4 equal words still find the place in the script
    script = ["Er antwortet mit Hormozis eigenem Satz. Und er antwortet mit Hormozis eigenem Satz."]
    w = words_of("er antwortet mit homozis eigenem satz und er antwortet mit homozis eigenem satz")
    assert all(r.get("intended") for r in sg.double_takes(w, script))


def test_far_apart_little_words_and_silence_are_no_double_take():
    far = words_of("Das läuft auf deinem Laptop") + words_of("Das läuft auf deinem Laptop", start=30.0)
    assert sg.double_takes(far) == []
    little = words_of("und das ist die Lösung hier und das ist die Frage")
    assert sg.double_takes(little) == []
    w = words_of("Vielen Dank für den Besuch heute Vielen Dank für den Besuch heute")
    rows = sg.double_takes(w, heard=lambda a, b: 0.0)
    assert rows and all(r.get("unheard") for r in rows)


# ---- speech the recognizer skipped -------------------------------------------------------------------------------
def test_speech_without_words_is_read_again():
    mask = np.zeros(800, dtype=bool)
    mask[0:300] = True                       # 0-3 s speech
    mask[400:700] = True                     # 4-7 s speech
    words = [{"w": "Und", "s": 0.0, "e": 0.2}, {"w": "das", "s": 0.2, "e": 0.4}, {"w": "Ganze", "s": 0.4, "e": 0.7},
             {"w": "funktioniert", "s": 0.7, "e": 3.9}]            # stretched over the part it skipped
    spans = sg.uncovered(words, mask)
    assert spans and spans[0][0] < 2.2 and spans[-1][1] >= 6.9

    class Fake:
        def __init__(self):
            self.calls = []

        def words(self, seg):
            self.calls.append(len(seg) / RATE)
            return [{"w": "mit", "s": 0.3, "e": 0.5}, {"w": "jedem", "s": 0.5, "e": 0.8}]

    eng = Fake()
    added = sg.reread(np.zeros(8 * RATE, dtype=np.float32), spans, eng)
    assert eng.calls and added and all(w["reread"] for w in added)
    assert added[0]["s"] == round(spans[0][0] - 0.25 + 0.3, 2)


# ---- clipped words at a cut --------------------------------------------------------------------------------------
def tone(seconds: float, loud: list[tuple[float, float]], floor_db: float = -60.0, speech_db: float = -15.0,
         start: float = 0.0) -> np.ndarray:
    t = start + np.arange(int(seconds * RATE)) / RATE
    rng = np.random.default_rng(1)
    x = rng.standard_normal(len(t)) * 10 ** (floor_db / 20)
    for a, b in loud:
        on = (t >= a) & (t < b)
        x[on] += np.sin(2 * np.pi * 220 * t[on]) * 10 ** (speech_db / 20) * np.sqrt(2)
    return x.astype(np.float32)


def test_an_edge_in_loud_sound_fails_and_a_quiet_one_passes():
    cfg = sg.settings()
    x = tone(8.0, [(1.0, 4.4)])                       # speech goes on 0.4 s past a cut at 4.0 s
    v = sg.edge_verdict(x, 4 * RATE, "end", cfg)
    assert v["loud"] and v["at_cut_db"] > v["limit_db"] and v["quiet_after_s"] == 0.45
    x = tone(8.0, [(1.0, 3.8)])                       # the word ends 0.2 s before the cut
    v = sg.edge_verdict(x, 4 * RATE, "end", cfg)
    assert not v["loud"] and abs(v["floor_db"] + 60) < 3
    x = tone(8.0, [(3.0, 6.0)])                       # a start inside speech: a word rest
    assert sg.edge_verdict(x, 4 * RATE, "start", cfg)["loud"]


def edge(piece, side, **kw):
    return {"piece": piece, "clip": "s09", "side": side, "src_t": 406.6, "at": 51.52, "source": "originals/a.MP4",
            "continuous": False, **kw}


def test_a_cut_edge_marked_loud_is_a_hard_fail():
    # 041 "gratis": the Short's cut report had p18 end loud (-11.4 dB); it is a fail, not a listening hint
    mark = {("p18", "end"): {"piece": "p18", "side": "end", "at": 51.52, "level_db": -11.4, "floor_db": -38.1,
                             "loud": True}}
    loud = {"loud": True, "at_cut_db": -38.4, "floor_db": -63.4, "limit_db": -48.4, "quiet_after_s": None,
            "inside_db": [], "outside_db": []}
    fails, notes = sg.edge_findings([edge("p18", "end", level=loud)], mark)
    assert len(fails) == 1 and fails[0]["type"] == "clipped" and "406.60" in fails[0]["fix"]
    # marked loud and the source could not be measured: still a fail
    fails, _ = sg.edge_findings([edge("p18", "end", level_error="gone")], mark)
    assert len(fails) == 1 and "could not be measured" in fails[0]["text"]
    # marked loud, but the source is quiet at the cut: the word ended before it (a note)
    quiet = {**loud, "loud": False, "at_cut_db": -60.0}
    fails, notes = sg.edge_findings([edge("p18", "end", level=quiet)], mark)
    assert fails == [] and "quiet at the cut" in notes[0]
    # a join where the next piece goes on in the same clip is no cut
    fails, notes = sg.edge_findings([edge("p18", "end", continuous=True, level=loud)], mark)
    assert fails == [] and notes == []


def test_short_edges_skip_joins_inside_one_clip():
    report = {"fps": 25, "pieces": [
        {"id": "p1", "clip": "s1", "source": "o.MP4", "from": 0.0, "to": 2.0, "seconds": 2.0, "source_from": 10.0,
         "speed": 1.0, "short_from": 0.0, "short_to": 2.0},
        {"id": "p2", "clip": "s1", "source": "o.MP4", "from": 2.0, "to": 3.0, "seconds": 1.0, "source_from": 12.0,
         "speed": 1.0, "short_from": 2.0, "short_to": 3.0},
        {"id": "p3", "clip": "s2", "source": "o.MP4", "from": 3.0, "to": 5.0, "seconds": 2.0, "source_from": 40.0,
         "speed": 1.0, "short_from": 3.0, "short_to": 5.0}]}
    dec = {"fps": 25, "clips": [{"id": "s1", "source": "o.MP4", "start": 10.0, "end": 12.9},
                                {"id": "s2", "source": "o.MP4", "start": 40.0, "end": 42.0}]}
    e = {(x["piece"], x["side"]): x for x in sg.short_edges(report, paths.studio_root(), dec)}
    assert e[("p1", "end")]["continuous"] and e[("p2", "start")]["continuous"]
    assert not e[("p2", "end")]["continuous"] and e[("p2", "end")]["src_t"] == 12.9   # ends in the clip's tail
    assert e[("p2", "end")]["at"] == 2.9 and not e[("p3", "start")]["continuous"]


def test_an_error_of_the_speaker_cut_check_fails(tmp_path):
    # 042: "s08b starts inside a speech island ...: a word rest is likely" (ERROR at 41.8 s) went out anyway
    p = tmp_path / "speaker-cut-check-v006.json"
    p.write_text(json.dumps({"findings": [
        {"area": "Cut", "level": "ERROR", "id": "leftover:s08b:middle", "time": 41.8, "text": "a word rest is likely",
         "fix": "Set the edge at a measured dip"},
        {"area": "Cut", "level": "CHECK", "id": "leftover:s02:start", "time": 10.12, "text": "possible"},
        {"area": "Cut", "level": "ERROR", "id": "verify", "time": None, "text": "not ours"}]}))
    rows = sg.cut_check_findings(p, lambda t, clip: None if t is None else t - 0.2)
    assert [(r["clip"], r["at"]) for r in rows] == [("s08b", 41.6)]


# ---- the whole gate on a synthetic episode -----------------------------------------------------------------------
class FakeEngine:
    def __init__(self, words):
        self._words = words

    def words(self, samples):
        return self._words if len(samples) > 3 * RATE else []

    def describe(self):
        return {"model": "fake"}


@pytest.fixture
def ep(episode, crew):
    d = episode
    (d / "brief" / "SCRIPT-v001.md").write_text("Und das Ganze funktioniert mit jedem Experten. Mehr Text hier.\n")
    (d / "originals" / "a.MP4").write_bytes(b"stand-in; the test reads its sound through a fake loader")
    (d / "edit" / "plan-v002.json").write_text(json.dumps({"output": "export/001-test-v002-preview.mp4",
                                                           "base": "work/speaker-v002.mov"}))
    (d / "work" / "edit-decisions-v002.json").write_text(json.dumps({"version": "v002", "fps": 25, "clips": [
        {"id": "s01", "source": "originals/a.MP4", "start": 10.0, "end": 12.0, "timeline_in_frame": 0,
         "timeline_out_frame": 50},
        {"id": "s02", "source": "originals/a.MP4", "start": 20.0, "end": 22.0, "timeline_in_frame": 50,
         "timeline_out_frame": 100}]}))
    video = d / "export" / "001-test-v002-preview.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "color=s=64x36:r=25:d=4", "-f",
                    "lavfi", "-i", "sine=f=220:d=4", "-shortest", "-c:v", "libx264", "-c:a", "aac", str(video)],
                   check=True)
    return d, video


def loader(video, source_loud):
    def load(path, channel=None, start=None, end=None):
        if path.resolve() == video.resolve():
            return tone(4.0, [(0.0, 4.0)])
        a = float(start or 0.0)
        return tone(float(end) - a, source_loud, start=a)
    return load


def editor_jobs() -> list[dict]:
    with db.conn() as c:
        return db.rows(c.execute("SELECT * FROM jobs WHERE identity = 'editor' ORDER BY id"))


RESTART = words_of("und das ganze funktioniert mit und das ganze funktioniert mit jedem experten", step=0.3)


@needs_ffmpeg
def test_the_gate_refuses_the_card_and_hands_the_editor_the_fix_list(ep):
    d, video = ep
    rel = "export/001-test-v002-preview.mp4"
    with pytest.raises(sg.Blocked, match="has not checked"):
        approvals.propose("001-test", "edit", "preview", "Preview v002", file=rel, identity="editor")

    # the source speaks on 0.3 s past the end of s01 at 12.0 s: a clipped word; s02 ends in quiet
    r = sg.check(d, video, engine=FakeEngine(RESTART), load=loader(video, [(10.2, 12.3), (20.1, 21.8)]))
    assert not r["pass"]
    kinds = sorted(f["type"] for f in r["findings"])
    assert kinds == ["clipped", "double-take"]
    clipped = next(f for f in r["findings"] if f["type"] == "clipped")
    assert clipped["clip"] == "s01" and clipped["at"] == 2.0 and clipped["source_at"] == 12.0
    double = next(f for f in r["findings"] if f["type"] == "double-take")
    assert double["clip"] == "s01" and double["source_at"] == 10.0 and "und das ganze funktioniert mit" in double["text"]
    md = (d / "review" / "speech-gate-001-test-v002-preview.mp4.md").read_text()
    assert "Fix list" in md and "originals/a.MP4" in md

    with pytest.raises(sg.Blocked, match="may not go to the user"):
        approvals.propose("001-test", "edit", "preview", "Preview v002", file=rel, identity="editor")
    assert not [c for c in approvals.list_cards("001-test") if c["kind"] == "preview"]
    jobs = editor_jobs()
    assert len(jobs) == 1
    job = jobs[0]
    assert job["data"]["speech_gate_round"] == 1 and "review/speech-gate-" in job["task"]
    assert "crewcut cut speech-gate" in job["task"] and "originals/a.MP4" in job["task"]

    # the same video again: no second job, the same refusal
    with pytest.raises(sg.Blocked):
        approvals.propose("001-test", "edit", "preview", "Preview v002", file=rel, identity="editor")
    assert len(editor_jobs()) == 1

    # the Editor's run ends without a fixed video: the next round
    db.update("jobs", job["id"], status="done", ended=db.now())
    out = sg.after_job(queue.get(job["id"]), None)
    assert out["action"] == "editor" and out["round"] == 2


@needs_ffmpeg
def test_after_the_last_round_a_card_asks_and_its_yes_lets_that_file_through(ep):
    d, video = ep
    rel = "export/001-test-v002-preview.mp4"
    sg.check(d, video, engine=FakeEngine(RESTART), load=loader(video, [(10.2, 11.8), (20.1, 21.8)]))
    v = sg.verdict(approvals.sha256(video))
    assert v and not v["pass"] and v["fails"] == 1
    for n in (1, 2, 3):
        assert sg.route("001-test", v, again=True)["round"] == n
    out = sg.route("001-test", v, again=True)
    assert out["action"] == "card"
    card = approvals.get(out["card"])
    assert card["kind"] == "other" and "Speech check" in card["title"] and card["file"].endswith(".md")
    approvals.decide(card["id"], True)
    c = approvals.propose("001-test", "edit", "preview", "Preview v002", file=rel, identity="editor")
    assert c["data"]["speech_gate"]["allowed"]


@needs_ffmpeg
def test_a_clean_video_gets_its_card(ep):
    d, video = ep
    clean = words_of("und das ganze funktioniert mit jedem experten von dem du lernen willst", step=0.3)
    r = sg.check(d, video, engine=FakeEngine(clean), load=loader(video, [(10.2, 11.8), (20.1, 21.8)]))
    assert r["pass"], r["findings"]
    c = approvals.propose("001-test", "edit", "preview", "Preview v002", file="export/001-test-v002-preview.mp4",
                          identity="editor")
    assert c["data"]["speech_gate"]["pass"] is True
    # a changed file needs a new check
    video.write_bytes(video.read_bytes() + b"\0")
    with pytest.raises(sg.Blocked, match="has not checked"):
        approvals.propose("001-test", "edit", "preview", "Preview v002b", file="export/001-test-v002-preview.mp4",
                          identity="editor")


def test_non_video_preview_cards_and_the_off_switch(episode):
    (episode / "review" / "still.png").write_bytes(b"png")
    assert sg.require("001-test", episode / "review" / "still.png")["skipped"] == "not a video"
    fake = episode / "export" / "x-preview.mp4"
    fake.write_bytes(b"not really a video")
    assert sg.require("001-test", fake)["skipped"] == "not a readable video"


@needs_ffmpeg
def test_a_fixed_version_that_passes_closes_the_fix_list(ep):
    d, video = ep
    rel = "export/001-test-v002-preview.mp4"
    sg.check(d, video, engine=FakeEngine(RESTART), load=loader(video, [(10.2, 11.8), (20.1, 21.8)]))
    with pytest.raises(sg.Blocked):
        approvals.propose("001-test", "edit", "preview", "Preview v002", file=rel, identity="editor")
    job = editor_jobs()[0]
    # the Editor renders a fixed file and checks it; then its run ends: no further round
    video.write_bytes(video.read_bytes() + b"\0")
    clean = words_of("und das ganze funktioniert mit jedem experten von dem du lernen willst", step=0.3)
    assert sg.check(d, video, engine=FakeEngine(clean), load=loader(video, [(10.2, 11.8), (20.1, 21.8)]))["pass"]
    assert sg.state("001-test")["open"] is None
    db.update("jobs", job["id"], status="done", ended=db.now())
    assert sg.after_job(queue.get(job["id"]), None) is None
    assert approvals.propose("001-test", "edit", "preview", "Preview v002", file=rel, identity="editor")

"""The speech gate: no double take and no clipped word in a preview that goes to the user.

Three faults of 30 Nov 2026 reached the user although a check had seen them, or could have:
  - a Short (041 v011, v013) cut the last word "gratis" in the middle. Its cut report had the edge of piece p18 at
    -11.4 dB, "loud", but that was only a "please listen" line, and the new word times were 0.5 s early, so the check
    "the word ends before the cut" passed;
  - a long video (039 v013) had a double take at 15.14-17.80 s ("und das Ganze funktioniert mit jedem Experten von
    dem", broken off, then the whole sentence again). Speech recognition left the repeat out, on the whole voice and
    clip by clip, so no word check saw it;
  - a Short (042) went out while the speaker-cut check had an ERROR "a word rest is likely" at 41.8 s.

So a video gets a card of kind preview (`[speech_gate] kinds`) only after this gate passed on exactly that file:

  crewcut cut speech-gate <export/video.mp4> [--json]      0 pass, 2 fail (writes the review file and the verdict)

1. Words. The preview's own sound is transcribed with word times (cut/transcribe.py, faster-whisper). Speech that the
   recognizer left without words (it drops a repeated sentence start) is read again on its own, and those words are
   added (`reread` in the words file).
2. Double takes. A run of at least `run_min_words` words (lower case, no punctuation) that is said twice within
   `repeat_window_s` seconds, or a phrase that is started and started again right after it (the first time is a
   prefix of the second: at least 2 words with nothing between, or 3 with at most `restart_gap_words` filler words
   between, "äh", "also", "sorry"). A repeat
   that the approved script has in the same way (twice, or doubled for a restart) is intended and passes. A repeat
   over no speech (the recognizer's inventions in music or silence) is a note.
3. Clipped words, at every real sound cut of the cut behind the preview (the plan's base: work/edit-decisions-vNNN.json,
   or for a Short work/short-cut-vNNN.json mapped to the clips of its source cut). A join where the next piece goes
   on in the same clip without a gap is no cut.
   - The source recording: the level in 50 ms windows over the last 300 ms before each speech end (the first 300 ms
     after each speech start). Above floor + `loud_db` (15 dB) in the window at the cut fails. The floor is the 8th
     percentile of the windows within `floor_span_s` around the cut.
   - A Short's edges (`edges` in its cut report): an edge marked loud fails, unless the source measures that same cut
     as quiet (then the word ended before the cut: a note). The Short's edge window lies 0.09-0.14 s inside the
     piece, so it is loud after every tight word end; the source decides.
   - The speaker-cut check of that cut (review/speaker-cut-check-vNNN.json): an ERROR at a cut edge (word rest,
     doubled word, edge word, stutter) fails.

A failing video gets no card: `approvals.propose` refuses it (`require`). The findings are in
review/speech-gate-<video>.json and .md (time in the preview, the words, the source clip and second, the fix), and the
Editor gets them as a fix list, the way a Critic's "back" works (conductor/review.py): relayed to a running Editor,
else a new Editor job in its last session. An Editor run that ends while its video still fails gets the next round.
After `max_rounds` rounds a card asks the user; it names the findings and does not show the preview. Its yes lets
exactly that file through, its no starts the rounds again. The verdict is kept in the database by the file's sha256,
so a changed file needs a new check.

Settings: config/crewcut.toml `[speech_gate]`: mode block (default) | warn (the card goes out, the chat gets the
findings once) | off.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from pathlib import Path

from .. import config, db, paths
from . import media
from .common import CutError, inside, now_iso, read_json, rel, write_replace
from .tokens import spelling, tokens

VIDEO_EXT = (".mp4", ".mov", ".mkv", ".webm", ".m4v")
MODES = ("block", "warn", "off")
DEFAULTS = {"mode": "block", "kinds": ["preview"], "max_rounds": 3, "run_min_words": 4, "repeat_window_s": 20.0,
            "restart_gap_words": 2, "loud_db": 15.0, "window_s": 0.05, "edge_s": 0.3, "floor_span_s": 4.0,
            "reread_max": 30, "uncovered_min_s": 0.5}
RECORD = 1                  # version of a verdict; a verdict of another version does not count
RATE = 16000
HEARD_MIN = 0.4             # a repeat is heard when at least this share of both places is speech
QUIET_SEARCH_S = 0.6        # how far past a loud cut the fix looks for a pause
CUT_IDS = ("leftover", "doubled", "edge", "stutter")   # speaker-cut check findings at a cut edge
KV = "speech_gate:"
# sounds and words a speaker puts between a broken start and the new one (any word of 1-2 letters counts too)
FILLERS = {"äh", "ähm", "äm", "ehm", "hm", "hmm", "uh", "uhm", "um", "umm", "er", "erm", "also", "ja", "nee", "naja",
           "sorry", "nochmal", "okay", "ok"}


class Blocked(ValueError):
    """A preview card refused: the video fails the speech gate, or the gate has not checked it yet."""

    def __init__(self, message: str, verdict: dict | None = None):
        super().__init__(message)
        self.verdict = verdict or {}


def settings() -> dict:
    raw = config.get("crewcut", "speech_gate", {}) or {}
    out = dict(DEFAULTS)
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if v is not None})
    mode = str(out.get("mode") or DEFAULTS["mode"]).lower()
    out["mode"] = mode if mode in MODES else "block"        # a typo stays strict
    kinds = out.get("kinds")
    out["kinds"] = [str(k) for k in kinds] if isinstance(kinds, list) else list(DEFAULTS["kinds"])
    return out


# ---- words ---------------------------------------------------------------------------------------------------------
def word_tokens(words: list[dict], same: dict | None = None) -> list[dict]:
    """One entry per normalised token, with the times of its word: 'KI-Modell' gives 'ki' and 'modell'."""
    out = []
    for w in words:
        for t in tokens(str(w.get("w") or ""), same):
            out.append({"t": t, "s": float(w["s"]), "e": float(w["e"])})
    return out


def _matches(seq: list[str], phrase: list[str]) -> list[int]:
    """Non-overlapping places of a phrase in a token list. From 4 words on, 3 of 4 equal words count (the recognizer
    spells names its own way: 'Homozi' for 'Hormozi')."""
    n = len(phrase)
    need = n if n < 4 else math.ceil(0.75 * n)
    out, i = [], 0
    while i <= len(seq) - n:
        if sum(1 for a, b in zip(seq[i:i + n], phrase, strict=False) if a == b) >= need:
            out.append(i)
            i += n
        else:
            i += 1
    return out


def intended(phrase: list[str], scripts: list[list[str]], restart: bool, gap_words: int) -> bool:
    """True when the approved script says it the same way: twice (a repeat), or doubled right after itself (a
    restart)."""
    for seq in scripts:
        pos = _matches(seq, phrase)
        if restart:
            if any(0 <= b - (a + len(phrase)) <= gap_words for a in pos for b in pos if b > a):
                return True
        elif len(pos) >= 2:
            return True
    return False


def double_takes(words: list[dict], scripts: list[str] | None = None, *, min_run: int = 4, window_s: float = 20.0,
                 gap_words: int = 2, same: dict | None = None,
                 heard: Callable[[float, float], float] | None = None) -> list[dict]:
    """Repeats in a transcript. Each row: kind "restart" (started again right after) or "repeat" (the same run of
    words twice within window_s), the words, both places in seconds, and `intended` (the script has it so) or
    `unheard` (one place is no speech)."""
    from .transcribe import HALLUCINATIONS
    tk = word_tokens(words, same)
    t = [x["t"] for x in tk]
    seqs = [tokens(s, same) for s in (scripts or []) if s]
    out, seen = [], set()
    for i in range(len(t)):
        for j in range(i + 1, len(t)):
            if tk[j]["s"] - tk[i]["s"] > window_s:
                break
            if t[i] != t[j] or (i, j) in seen:
                continue
            n = 0
            while i + n < j and j + n < len(t) and t[i + n] == t[j + n]:
                n += 1
            seen.update((i + k, j + k) for k in range(1, n))
            gap = j - (i + n)
            fill = all(x in FILLERS or len(x) <= 2 for x in t[i + n:j])   # "und das ganze äh und das ganze …"
            restart = (n >= 2 and gap == 0) or (n >= 3 and gap <= gap_words and fill)
            repeat = n >= min_run and any(len(x) >= 5 for x in t[i:i + n])   # not four little words ("und das ist die")
            if not (restart or repeat):
                continue
            phrase = t[i:i + n]
            text = " ".join(phrase)
            if any(h in text for h in HALLUCINATIONS):
                continue
            first = (tk[i]["s"], tk[i + n - 1]["e"])
            second = (tk[j]["s"], tk[j + n - 1]["e"])
            row = {"kind": "restart" if restart else "repeat", "words": text, "count": n,
                   "first": [round(first[0], 2), round(first[1], 2)], "second": [round(second[0], 2), round(second[1], 2)],
                   "between": " ".join(t[i + n:j]), "at": round(first[0], 2)}
            if intended(phrase, seqs, restart, gap_words):
                row["intended"] = True
            elif heard is not None and min(heard(*first), heard(*second)) < HEARD_MIN:
                row["unheard"] = True
            out.append(row)
    return out


def speech_mask(levels, floor: float | None = None):
    """Speech frames of a level track (10 ms): above the floor + 10 dB and within 20 dB of the loud parts (a music bed
    raises the floor, the voice stays on top)."""
    import numpy as np
    lv = np.asarray(levels, dtype=float)
    if not len(lv):
        return lv.astype(bool), -70.0, -70.0
    fl = max(float(np.percentile(lv, 8)), -70.0) if floor is None else floor
    loud = float(np.percentile(lv, 90))
    return lv > min(max(fl + 10.0, loud - 20.0), loud - 6.0), fl, loud   # all speech, no pause: the floor is speech


def uncovered(words: list[dict], mask, hop: float = 0.01, min_s: float = 0.5, merge_s: float = 0.3,
              per_letter: float = 0.09, base: float = 0.15, slack: float = 0.1) -> list[tuple[float, float]]:
    """Stretches of speech that no word covers. A word covers its own time, at most base + per_letter per letter (the
    recognizer stretches the word before a part it skipped), plus slack on both sides."""
    import numpy as np
    m = np.asarray(mask, dtype=bool).copy()
    n = len(m)
    for w in words:
        letters = len(re.sub(r"\W", "", str(w.get("w") or "")))
        a = float(w["s"]) - slack
        b = min(float(w["e"]), float(w["s"]) + base + per_letter * letters) + slack
        m[max(0, int(a / hop)):max(0, min(n, int(math.ceil(b / hop))))] = False
    runs: list[list[int]] = []
    k = 0
    while k < n:
        if not m[k]:
            k += 1
            continue
        j = k
        while j < n and m[j]:
            j += 1
        if runs and (k - runs[-1][1]) * hop < merge_s:
            runs[-1][1], runs[-1][2] = j, runs[-1][2] + (j - k)
        else:
            runs.append([k, j, j - k])
        k = j
    return [(round(a * hop, 2), round(b * hop, 2)) for a, b, sp in runs if sp * hop >= min_s]


def reread(samples, spans: list[tuple[float, float]], engine, rate: int = RATE, pad: float = 0.25,
           limit: int = 30) -> list[dict]:
    """Read each stretch on its own (with pad seconds around it and half a second of silence behind) and return the
    words whose middle lies in the stretch, on the time of the whole file."""
    import numpy as np
    added = []
    for a, b in spans[:limit]:
        lo, hi = max(0.0, a - pad), b + pad
        seg = np.asarray(samples[int(lo * rate):int(hi * rate)], dtype=np.float32)
        if len(seg) < rate * 0.2:
            continue
        seg = np.concatenate([seg, np.zeros(rate // 2, dtype=np.float32)])
        for w in engine.words(seg):
            s, e = float(w["s"]) + lo, float(w["e"]) + lo
            if a - 0.05 <= (s + e) / 2 <= b + 0.05:
                added.append({"w": w["w"], "s": round(s, 2), "e": round(e, 2), "reread": True})
    return added


# ---- the cut behind the preview ----------------------------------------------------------------------------------
def find_cut(ep_dir: Path, video: Path) -> dict:
    """The speaker cut of the plan whose output is the video: {"kind": "short"|"long"|None, "path", "version", "plan"}."""
    from .shortcheck import find_plan
    plan_path = find_plan(ep_dir, video)
    plan = (read_json(plan_path) or {}) if plan_path else {}
    found = re.findall(r"v\d{3,}", Path(str(plan.get("base") or "")).name)
    out: dict = {"kind": None, "plan": rel(ep_dir, plan_path) if plan_path else None, "path": None,
                 "version": found[-1] if found else None}
    if found:
        v = found[-1]
        for kind, name in (("short", f"short-cut-{v}.json"), ("long", f"edit-decisions-{v}.json")):
            if (ep_dir / "work" / name).is_file():
                out.update(kind=kind, path=ep_dir / "work" / name)
                break
    return out


def _joined(a: dict | None, b: dict | None) -> bool:
    """b goes on with a's sound without a cut: same recording, no faded tail, b starts where a ends."""
    return bool(a and b and a.get("source") == b.get("source") and a.get("audio") == b.get("audio")
                and not float(a.get("tail") or 0) and abs(float(b["start"]) - float(a["end"])) < 0.02
                and float(a.get("speed") or 1) == float(b.get("speed") or 1))


def long_edges(dec: dict, src_dir: Path) -> list[dict]:
    """Every speech start and end of a built speaker cut, with its time on the cut's timeline."""
    fps = float(dec.get("fps") or 25)
    clips = dec.get("clips") or []
    out = []
    for k, c in enumerate(clips):
        sp = float(c.get("speed") or 1) or 1.0
        t0 = float(c.get("timeline_in_frame") or 0) / fps
        prev = clips[k - 1] if k else None
        nxt = clips[k + 1] if k + 1 < len(clips) else None
        base = {"clip": c.get("id"), "source": c.get("source"), "audio": c.get("audio"), "src_dir": src_dir}
        out.append({**base, "side": "start", "src_t": float(c["start"]), "at": round(t0, 2),
                    "continuous": _joined(prev, c)})
        out.append({**base, "side": "end", "src_t": float(c["end"]),
                    "at": round(t0 + (float(c["end"]) - float(c["start"])) / sp, 2), "continuous": _joined(c, nxt)})
    return out


def short_edges(report: dict, src_dir: Path, dec: dict) -> list[dict]:
    """Every piece start and end of a Short, mapped to the source cut's clip and its recording. A piece that goes on in
    the same clip right where the one before ended is no cut."""
    fps = float(report.get("fps") or dec.get("fps") or 25)
    clips = {c.get("id"): c for c in dec.get("clips") or []}
    pieces = report.get("pieces") or []
    out = []
    for k, p in enumerate(pieces):
        c = clips.get(p.get("clip")) or {}
        sp = float(p.get("speed") or 1) or 1.0
        a = float(p["source_from"])
        b = a + float(p["seconds"]) * sp
        if c.get("end") is not None:
            b = min(b, float(c["end"]))      # the piece runs into the clip's tail: the speech ended at the clip's end
        prev = pieces[k - 1] if k else None
        nxt = pieces[k + 1] if k + 1 < len(pieces) else None

        def goes_on(x: dict | None, y: dict | None) -> bool:
            return bool(x and y and x.get("clip") == y.get("clip")
                        and abs(float(x["to"]) - float(y["from"])) <= 1.0 / fps + 1e-6)
        base = {"piece": p.get("id"), "clip": p.get("clip"), "source": c.get("source") or p.get("source"),
                "audio": c.get("audio"), "src_dir": src_dir}
        out.append({**base, "side": "start", "src_t": a, "at": round(float(p["short_from"]), 2),
                    "continuous": goes_on(prev, p)})
        out.append({**base, "side": "end", "src_t": round(b, 4), "at": round(float(p["short_from"]) + (b - a) / sp, 2),
                    "continuous": goes_on(p, nxt)})
    return out


def _levels(x, w: int) -> list[float]:
    import numpy as np
    n = len(x) // w
    if n <= 0:
        return []
    a = np.asarray(x[:n * w], dtype=np.float64).reshape(n, w)
    return [round(float(v), 1) for v in 20 * np.log10(np.sqrt(np.mean(a * a, axis=1)) + 1e-9)]


def edge_verdict(samples, cut_index: int, side: str, cfg: dict, rate: int = RATE) -> dict:
    """The level at one cut in the source: windows over the edge_s inside the piece (`inside`, in time order), the
    window right at the cut (`at_cut`), the edge_s outside it (`outside`, nearest first), the floor, and `loud`."""
    import numpy as np
    w = max(1, int(round(float(cfg["window_s"]) * rate)))
    n = max(1, int(round(float(cfg["edge_s"]) / float(cfg["window_s"]))))
    x = np.asarray(samples, dtype=np.float32)
    off = cut_index % w                       # the floor's windows are aligned to the cut, like the edge windows
    every = _levels(x[off:], w)
    floor = max(float(np.percentile(every, 8)), -70.0) if every else -70.0

    def lv(i0: int) -> float | None:
        seg = x[max(0, i0):max(0, i0 + w)]
        return _levels(seg, w)[0] if len(seg) == w else None
    far = max(n, int(round(QUIET_SEARCH_S / float(cfg["window_s"]))))   # the fix looks a little further for a pause
    if side == "end":
        inside_lv = [lv(cut_index - (k + 1) * w) for k in reversed(range(n))]
        outside_lv = [lv(cut_index + k * w) for k in range(far)]
        at_cut = inside_lv[-1]
    else:
        inside_lv = [lv(cut_index + k * w) for k in range(n)]
        outside_lv = [lv(cut_index - (k + 1) * w) for k in range(far)]
        at_cut = inside_lv[0]
    limit = floor + float(cfg["loud_db"])
    quiet = next((k for k, v in enumerate(outside_lv) if v is not None and v <= limit), None)
    return {"floor_db": round(floor, 1), "limit_db": round(limit, 1), "at_cut_db": at_cut, "inside_db": inside_lv,
            "outside_db": outside_lv[:n], "loud": at_cut is not None and at_cut > limit,
            "quiet_after_s": None if quiet is None else round((quiet + 1) * float(cfg["window_s"]), 2)}


def measure_edges(edges: list[dict], cfg: dict, load: Callable | None = None, log=print) -> None:
    """Measure every real cut of `edges` in its source recording (adds `level` or `level_error` to each edge)."""
    if load is None:
        from .transcribe import load_audio as load
    span = float(cfg["floor_span_s"])
    for e in edges:
        if e.get("continuous"):
            continue
        a = e.get("audio") or None
        try:
            src = inside(e["src_dir"], a["source"] if a else e["source"])
            t = float(e["src_t"]) - (float(a.get("offset") or 0) if a else 0.0)
            if not src.is_file():
                raise CutError(f"{e['source']} is not there")
            lo = max(0.0, t - span)
            x = load(src, None, lo, t + span)
            e["level"] = edge_verdict(x, int(round((t - lo) * RATE)), e["side"], cfg)
        except (CutError, OSError, ValueError, KeyError, TypeError) as exc:
            e["level_error"] = str(exc)[:300]
            log(f"speech gate: the {e['side']} of {e.get('piece') or e.get('clip')} could not be measured: {exc}")


def _edge_name(e: dict) -> str:
    who = f"piece {e['piece']} (clip {e['clip']})" if e.get("piece") else f"clip {e['clip']}"
    return f"{who} {e['side']}"


def _fix_for(e: dict) -> str:
    lv = e.get("level") or {}
    q = lv.get("quiet_after_s")
    t = float(e["src_t"])
    if e["side"] == "end":
        if q is not None:
            return (f"end {e.get('clip')} at {t + q:.2f} s in {e['source']} (quiet there), not at {t:.2f} s; build "
                    "the cut again, render, check again")
        return (f"the speech goes on after {t:.2f} s in {e['source']}: a word is cut in the middle. End "
                f"{e.get('clip')} after that word, in the gap before the next one (`crewcut cut dips <episode> "
                f"{e['source']} {t - 0.2:.2f} {t + 1.0:.2f}`), or before the word")
    if q is not None:
        return (f"start {e.get('clip')} at {t - q:.2f} s in {e['source']} (quiet there), not at {t:.2f} s; build the "
                "cut again, render, check again")
    return (f"{t:.2f} s in {e['source']} lies inside speech: a word rest. Start {e.get('clip')} at the next gap "
            f"(`crewcut cut dips <episode> {e['source']} {t - 0.5:.2f} {t + 0.8:.2f}`) or take the sentence from one take")


def edge_findings(edges: list[dict], short_loud: dict | None = None) -> tuple[list[dict], list[str]]:
    """(fails, notes) of the measured cuts; short_loud maps (piece, side) of a Short to its cut report's edge."""
    fails, notes = [], []
    for e in edges:
        if e.get("continuous"):
            continue
        lv = e.get("level")
        mark = (short_loud or {}).get((e.get("piece"), e["side"])) if e.get("piece") else None
        marked = bool(mark and mark.get("loud"))
        base = {"at": e["at"], "clip": e.get("clip"), "piece": e.get("piece"), "side": e["side"],
                "source": e.get("source"), "source_at": round(float(e["src_t"]), 2)}
        if lv and lv["loud"]:
            word = "end" if e["side"] == "end" else "start"
            text = (f"{_edge_name(e)}: the source is loud at the cut ({lv['at_cut_db']} dB in the 50 ms at the {word}, "
                    f"floor {lv['floor_db']} dB, limit {lv['limit_db']} dB)"
                    + (": a clipped word" if e["side"] == "end" else ": a word rest or a clipped start")
                    + (f"; the Short's cut report marked this edge loud too ({mark['level_db']} dB)" if marked else ""))
            fails.append({**base, "type": "clipped" if e["side"] == "end" else "word-rest", "text": text,
                          "fix": _fix_for(e), "evidence": {"source_db": lv, "short_edge": mark}})
        elif marked and lv:
            notes.append(f"{_edge_name(e)} at {e['at']:.2f} s: the Short's voice is loud just inside the edge "
                         f"({mark['level_db']} dB), but the source is quiet at the cut ({lv['at_cut_db']} dB, limit "
                         f"{lv['limit_db']} dB): the word ends before the cut")
        elif marked:
            fails.append({**base, "type": "clipped" if e["side"] == "end" else "word-rest",
                          "text": f"{_edge_name(e)}: the Short's cut report marks this edge loud ({mark['level_db']} "
                                  f"dB, floor {mark['floor_db']} dB) and the source could not be measured "
                                  f"({e.get('level_error') or 'no source'}): a clipped word or a foreign syllable",
                          "fix": "move the edge into the pause (find it with `crewcut cut dips`), build, render, check "
                                 "again", "evidence": {"short_edge": mark}})
        elif e.get("level_error"):
            notes.append(f"{_edge_name(e)} at {e['at']:.2f} s: not measured ({e['level_error']})")
    return fails, notes


def cut_check_findings(path: Path, to_preview: Callable[[float | None, str | None], float | None]) -> list[dict]:
    """ERRORs of the speaker-cut check at a cut edge, on the preview's time (left out when that part is not in it)."""
    data = read_json(path) if path.is_file() else None
    out = []
    for f in (data or {}).get("findings") or []:
        fid = str(f.get("id") or "")
        parts = fid.split(":")
        if f.get("level") != "ERROR" or parts[0] not in CUT_IDS:
            continue
        clip = parts[1] if len(parts) > 1 else None
        at = to_preview(f.get("time"), clip)
        if at is None:
            continue
        out.append({"type": "cut-check", "at": round(at, 2), "clip": clip, "text": f"{path.name} {fid}: {f.get('text')}",
                    "fix": f.get("fix") or "fix the edge in the cut plan, build, render, check again",
                    "source_at": None, "evidence": {"cut_check": f}})
    return out


# ---- the check -----------------------------------------------------------------------------------------------------
def record_paths(ep_dir: Path, video: Path) -> dict[str, Path]:
    stem = f"speech-gate-{video.name}"
    return {"json": ep_dir / "review" / f"{stem}.json", "md": ep_dir / "review" / f"{stem}.md",
            "words": ep_dir / "review" / f"{stem}.words.json"}


def script_texts(ep_dir: Path, extra_dirs: list[Path] | None = None) -> tuple[list[str], list[str]]:
    """(texts, names) of the approved script, the selected recording script and, without those, the newest script
    draft, of this episode and of the episode a Short comes from."""
    from .. import prompter
    texts, names = [], []
    for d in [ep_dir, *(extra_dirs or [])]:
        found: list[Path] = []
        try:
            p = prompter.script_file(d.name)
            if p is not None:
                found.append(p)
        except Exception:  # noqa: BLE001 - a missing script only makes the gate stricter
            pass
        try:
            sel = (read_json(d / "project.json") or {}).get("recording_script") or {}
            if sel.get("file") and inside(d, sel["file"]).is_file():
                found.append(inside(d, sel["file"]))
        except (CutError, OSError, ValueError, TypeError):
            pass
        for p in dict.fromkeys(found):
            try:
                texts.append(p.read_text(encoding="utf-8", errors="replace"))
                names.append(f"{d.name}/{rel(d, p)}")
            except OSError:
                continue
    return texts, names


def _to_source(t: float, cut: dict) -> dict:
    """The clip and the second in its recording for a time in the preview."""
    if cut.get("kind") == "short":
        for p in (cut.get("report") or {}).get("pieces") or []:
            if float(p["short_from"]) - 1e-6 <= t < float(p["short_to"]):
                sp = float(p.get("speed") or 1)
                return {"piece": p.get("id"), "clip": p.get("clip"), "source": p.get("source"),
                        "source_at": round(float(p["source_from"]) + (t - float(p["short_from"])) * sp, 2)}
    elif cut.get("kind") == "long":
        dec = cut.get("decisions") or {}
        fps = float(dec.get("fps") or 25)
        for c in dec.get("clips") or []:
            t0 = float(c.get("timeline_in_frame") or 0) / fps
            t1 = float(c.get("timeline_out_frame") or 0) / fps
            if t0 - 1e-6 <= t < t1:
                sp = float(c.get("speed") or 1)
                return {"clip": c.get("id"), "source": c.get("source"),
                        "source_at": round(float(c["start"]) + (t - t0) * sp, 2)}
    return {}


def _double_finding(r: dict, cut: dict) -> dict:
    where = _to_source(r["first"][0], cut)
    again = _to_source(r["second"][0], cut)
    said = (f"started and started again: «{r['words']}» at {r['first'][0]:.2f}-{r['first'][1]:.2f} s, then again "
            f"from {r['second'][0]:.2f} s" if r["kind"] == "restart" else
            f"said twice: «{r['words']}» at {r['first'][0]:.2f}-{r['first'][1]:.2f} s and "
            f"{r['second'][0]:.2f}-{r['second'][1]:.2f} s")
    src = (f" Source: {where.get('clip')} in {where.get('source')} at {where.get('source_at')} s"
           + (f", again at {again.get('source_at')} s" if again.get("source_at") is not None else "") + "."
           if where else "")
    fix = ("cut the first, broken attempt out (the select begins at the second attempt"
           + (f", {again.get('source_at'):.2f} s in {again.get('source')}" if again.get("source_at") is not None else "")
           + "), build the cut, render, check again" if r["kind"] == "restart" else
           "keep one of the two (a select taken twice, or a sentence from two takes); if both are meant, the approved "
           "script has to say it twice")
    return {"type": "double-take", "at": r["first"][0], "words": r["words"], "text": f"Double take: {said}.{src}",
            "fix": fix, "clip": where.get("clip"), "piece": where.get("piece"), "source": where.get("source"),
            "source_at": where.get("source_at"), "evidence": {"transcript": r}}


def check(ep_dir: Path, video: Path, *, engine=None, sha: str | None = None, log=print,
          load: Callable | None = None) -> dict:
    """Run the gate on one video, write review/speech-gate-<video>.json, .md and .words.json, keep the verdict in the
    database. engine: transcribe.Engine (or anything with .words(samples)); load(path, channel, start, end): samples."""
    import numpy as np

    from .. import approvals
    from .transcribe import Engine, load_audio
    from .verify import level_track
    cfg = settings()
    load = load or load_audio
    video = Path(video).resolve()
    sha = sha or approvals.sha256(video)
    out = record_paths(ep_dir, video)
    out["json"].parent.mkdir(parents=True, exist_ok=True)
    info = media.probe(video)
    if not media.audio_streams(info):
        raise CutError(f"{video.name} has no sound track")
    seconds = media.duration(info) or 0.0

    x = load(video, None, None, None)
    levels = level_track(x, RATE) if len(x) else np.zeros(0)
    mask, floor, loud = speech_mask(levels)

    cached = read_json(out["words"]) if out["words"].is_file() else None
    if cached and cached.get("sha256") == sha and isinstance(cached.get("words"), list):
        words, added, described = cached["words"], cached.get("reread") or [], cached.get("engine")
        log(f"speech gate: words of {video.name} from {rel(ep_dir, out['words'])}")
    else:
        engine = engine or Engine()
        log(f"speech gate: reading {video.name} ({seconds:.0f} s)")
        heard_words = engine.words(x)
        spans = uncovered(heard_words, mask, min_s=float(cfg["uncovered_min_s"]))
        added = reread(x, spans, engine, limit=int(cfg["reread_max"])) if spans else []
        if spans:
            log(f"speech gate: {len(spans)} stretch(es) of speech without words read again, {len(added)} word(s) added")
        words = sorted(heard_words + added, key=lambda w: (w["s"], w["e"]))
        described = engine.describe() if hasattr(engine, "describe") else None
        write_replace(out["words"], json.dumps({"sha256": sha, "video": rel(ep_dir, video), "engine": described,
                                                "words": words, "reread": added}, ensure_ascii=False, indent=0) + "\n")
    still = uncovered(words, mask, min_s=float(cfg["uncovered_min_s"]))

    def heard(a: float, b: float) -> float:
        seg = mask[max(0, int(a * 100)):max(int(a * 100) + 1, int(b * 100))]
        return float(np.mean(seg)) if len(seg) else 0.0

    cut = find_cut(ep_dir, video)
    src_dirs: list[Path] = []
    edges: list[dict] = []
    short_loud: dict = {}
    notes: list[str] = []
    fails: list[dict] = []
    if cut["kind"] == "long":
        dec = read_json(cut["path"])
        cut["decisions"] = dec
        edges = long_edges(dec, ep_dir)
        check_file = ep_dir / "review" / f"speaker-cut-check-{cut['version']}.json"
        clip_ids = {c.get("id") for c in dec.get("clips") or []}

        def to_preview(t, clip):
            if t is not None:
                return float(t)
            hit = next((e for e in edges if e["clip"] == clip and e["side"] == "start"), None) if clip in clip_ids else None
            return hit["at"] if hit else None
    elif cut["kind"] == "short":
        rep = read_json(cut["path"])
        cut["report"] = rep
        try:
            from .common import episode_dir
            src_dir = episode_dir(str(rep["source_episode"]))
            dec = read_json(inside(src_dir, rep["decisions"]))
        except (CutError, KeyError, OSError, ValueError) as exc:
            src_dir, dec = None, None
            notes.append(f"the source cut of {cut['path'].name} could not be read ({exc}): edges measured only by "
                         "the Short's own report")
        if src_dir is not None and src_dir.resolve() != ep_dir.resolve():
            src_dirs.append(src_dir)
        edges = short_edges(rep, src_dir or ep_dir, dec or {})
        short_loud = {(e.get("piece"), e.get("side")): e for e in rep.get("edges") or []}
        dv = re.findall(r"v\d{3,}", str(rep.get("decisions") or ""))
        check_file = (src_dir or ep_dir) / "review" / f"speaker-cut-check-{dv[-1] if dv else 'none'}.json"
        pieces = rep.get("pieces") or []

        def to_preview(t, clip):
            for p in pieces:
                if t is not None and float(p["from"]) - 0.05 <= float(t) <= float(p["to"]) + 0.05:
                    return float(p["short_from"]) + max(0.0, float(t) - float(p["from"]))
                if t is None and clip and p.get("clip") == clip:
                    return float(p["short_from"])
            return None
    else:
        check_file = None
        to_preview = None
        notes.append("no edit plan names this video as its output, or its base has no cut record "
                     "(work/edit-decisions-vNNN.json, work/short-cut-vNNN.json): cut edges not measured, only the words")
    if edges:
        measure_edges(edges, cfg, load=load, log=log)
        ef, en = edge_findings(edges, short_loud)
        fails += ef
        notes += en
    if check_file is not None and to_preview is not None:
        for f in cut_check_findings(check_file, to_preview):
            twin = next((x for x in fails if x.get("clip") == f["clip"] and x.get("at") is not None
                         and abs(float(x["at"]) - f["at"]) <= 0.5), None)
            if twin:      # the same cut, measured in the source as well: one point with both reasons
                twin["evidence"]["cut_check"] = f["evidence"]["cut_check"]
                twin["text"] += f". The speaker-cut check says so too ({f['evidence']['cut_check'].get('id')})"
            else:
                fails.append(f)

    texts, names = script_texts(ep_dir, src_dirs)
    rows = double_takes(words, texts, min_run=int(cfg["run_min_words"]), window_s=float(cfg["repeat_window_s"]),
                        gap_words=int(cfg["restart_gap_words"]), same=spelling(), heard=heard)
    for r in rows:
        if r.get("intended"):
            notes.append(f"intended repeat (the script has it so): «{r['words']}» at {r['first'][0]:.2f} and "
                         f"{r['second'][0]:.2f} s")
        elif r.get("unheard"):
            notes.append(f"repeat over no speech (the recognizer's invention?): «{r['words']}» at "
                         f"{r['first'][0]:.2f} and {r['second'][0]:.2f} s; listen there")
        else:
            fails.append(_double_finding(r, cut))
    for a, b in still:
        notes.append(f"speech without words at {a:.2f}-{b:.2f} s even when read on its own: listen there")
    if not names:
        notes.append("no approved or selected script found: no repeat counts as intended")

    fails.sort(key=lambda f: (f.get("at") is None, f.get("at") or 0.0))
    record = {"version": RECORD, "video": rel(ep_dir, video), "sha256": sha, "seconds": round(seconds, 2),
              "checked": now_iso(), "pass": not fails, "findings": fails, "notes": notes,
              "cut": {"kind": cut["kind"], "file": rel(ep_dir, cut["path"]) if cut.get("path") else None,
                      "plan": cut.get("plan"), "speaker_cut_check": (str(check_file.name) if check_file is not None
                                                                     and check_file.is_file() else None)},
              "words": {"file": rel(ep_dir, out["words"]), "count": len(words), "reread": len(added),
                        "engine": described},
              "levels": {"floor_db": round(floor, 1), "loud_db": round(loud, 1)},
              "edges": [{k: v for k, v in e.items() if k != "src_dir"} for e in edges if not e.get("continuous")],
              "scripts": names, "settings": {k: cfg[k] for k in ("run_min_words", "repeat_window_s", "loud_db",
                                                                 "window_s", "edge_s")},
              "review": rel(ep_dir, out["md"]), "report": rel(ep_dir, out["json"])}
    write_replace(out["json"], json.dumps(record, ensure_ascii=False, indent=1, default=str) + "\n")
    write_replace(out["md"], markdown(record))
    keep_verdict(record)
    if record["pass"] and (ep_dir / "project.json").is_file():
        st = state(ep_dir.name)
        if st.get("open") and not st["open"].get("card"):   # a fixed version passes: the open fix list is done
            st["open"] = None
            _save(ep_dir.name, st)
    return record


# ---- verdicts, the card gate and the rounds -----------------------------------------------------------------------
def keep_verdict(record: dict) -> None:
    db.kv_set(f"{KV}verdict:{record['sha256']}", json.dumps(summary(record), ensure_ascii=False))


def verdict(sha: str) -> dict | None:
    raw = db.kv_get(f"{KV}verdict:{sha}")
    try:
        v = json.loads(raw) if raw else None
    except ValueError:
        return None
    return v if isinstance(v, dict) and v.get("version") == RECORD else None


def summary(record: dict) -> dict:
    return {"version": record.get("version"), "video": record.get("video"), "sha256": record.get("sha256"),
            "pass": bool(record.get("pass")), "fails": len(record.get("findings") or []),
            "checked": record.get("checked"), "review": record.get("review"), "report": record.get("report"),
            "points": [{"at": f.get("at"), "type": f.get("type"), "text": f.get("text"), "fix": f.get("fix")}
                       for f in record.get("findings") or []][:20]}


def markdown(record: dict) -> str:
    head = "passes" if record["pass"] else f"FAILS ({len(record['findings'])} point(s))"
    lines = [f"# Speech gate: {record['video']} {head}", "",
             f"Checked {record['checked']}. sha256 {record['sha256'][:12]}. Words: {record['words']['count']} "
             f"({record['words']['reread']} read again on their own). Cut: {record['cut']['file'] or 'none found'}"
             + (f", speaker-cut check {record['cut']['speaker_cut_check']}" if record['cut'].get('speaker_cut_check')
                else "") + ".", ""]
    if record["findings"]:
        lines += ["## Fix list (the preview does not go to the user while one is open)", ""]
        for k, f in enumerate(record["findings"], 1):
            at = f"{f['at']:.2f} s" if f.get("at") is not None else "?"
            lines.append(f"{k}. {at} in the preview, {f['type']}: {f['text']}")
            lines.append(f"   Fix: {f['fix']}.")
        lines.append("")
    if record["notes"]:
        lines += ["## Notes (no fail)", ""] + [f"- {n}" for n in record["notes"]] + [""]
    lines.append("Check a new render: `crewcut cut speech-gate <video>` (0 pass, 2 fail).")
    return "\n".join(lines) + "\n"


def describe(record: dict) -> str:
    return markdown(record)


def _key(episode: str) -> str:
    return f"{KV}{episode}"


def _since(episode: str) -> str:
    from ..conductor import review
    return review._since(episode, "edit")


def state(episode: str) -> dict:
    try:
        st = json.loads(db.kv_get(_key(episode)) or "{}")
    except ValueError:
        st = {}
    st = st if isinstance(st, dict) else {}
    since = _since(episode)
    if st.get("since") != since:   # the user decided a card of the edit step: the rounds start again
        st = {"since": since, "round": 0, "open": None, "allowed": st.get("allowed") or []}
    return st


def _save(episode: str, st: dict) -> None:
    db.kv_set(_key(episode), json.dumps(st, ensure_ascii=False))


def fix_list(v: dict, limit: int = 12) -> str:
    pts = v.get("points") or []
    lines = [f"- {p['at']:.2f} s {p['type']}: {p['text']} Fix: {p['fix']}." if p.get("at") is not None else
             f"- {p['type']}: {p['text']} Fix: {p['fix']}." for p in pts[:limit]]
    if len(pts) > limit or v.get("fails", 0) > len(pts):
        lines.append(f"- … and more in {v.get('review')}")
    return "\n".join(lines)


def _running_editor(episode: str) -> dict | None:
    with db.conn() as c:
        r = c.execute("SELECT * FROM jobs WHERE episode = ? AND identity = 'editor' AND kind = 'agent' AND "
                      "status = 'running' ORDER BY id DESC LIMIT 1", (episode,)).fetchone()
    return db.row(r)


def _resume(episode: str, job_id: int | None) -> dict:
    from .. import crewtalk, engines
    j = db.get("jobs", job_id) if job_id else None
    d = (j or {}).get("data") or {}
    if j and j.get("identity") == "editor" and d.get("session") and d.get("engine"):
        return {"resume": {"engine": d["engine"], "session": d["session"]}}
    try:
        res = crewtalk.last_session(episode, "editor", engines.current_name())
    except Exception:  # noqa: BLE001 - no engine set up: the Editor starts a fresh session
        res = None
    return {"resume": res} if res else {}


def route(episode: str, v: dict, job: int | None = None, again: bool = False) -> dict:
    """Send the fix list of a failing video back to the Editor (relay or new job), or after max_rounds put it on a card
    for the user. A video that was sent back already is not sent again (unless `again`, an Editor run ended)."""
    from ..conductor import flow, queue
    cfg = settings()
    st = state(episode)
    op = st.get("open") or {}
    if not again and op.get("sha256") == v.get("sha256"):
        return {"action": "none", "round": st.get("round"), **({"card": op["card"]} if op.get("card") else {})}
    n = int(st.get("round") or 0) + 1
    most = max(1, int(cfg["max_rounds"]))
    st["round"] = n
    line = (f"Speech check fails on {v.get('video')}: {v.get('fails')} point(s), the preview does not go to the user. "
            f"Fix list: {v.get('review')}.")
    if n > most:
        cid = limit_card(episode, v, n - 1)
        st["open"] = {"sha256": v.get("sha256"), "video": v.get("video"), "card": cid, "at": db.now()}
        _save(episode, st)
        return {"action": "card", "card": cid, "round": n}
    task = (f"The speech gate refused the preview {v.get('video')} (round {n} of {most}): a double take or a clipped "
            f"word that the user would hear. The full list with source clips and seconds is {v.get('review')}. Fix "
            f"every point in the cut (selects, cut plan, `crewcut cut build`), render the preview again, run "
            f"`crewcut cut speech-gate <new video>` until it passes (exit 0), then propose the preview card with that "
            f"file. Never propose a video the gate refused.\n{fix_list(v)}")
    running = _running_editor(episode)
    if running and running["id"] == job:          # the Editor itself proposed: the refusal is its fix list
        flow.post(episode, line + f" Round {n} of {most}; the Editor has the list.", author="critic",
                  cite=v.get("review"), step="edit")
        to = running["id"]
    elif running:                                  # it gets the list at its next crewcut call (deliver.py)
        flow.post(episode, f"{line} Round {n} of {most}. {task}", author="critic", cite=v.get("review"), step="edit",
                  relay_for=["editor"])
        to = running["id"]
    else:
        to = queue.add(episode, "editor", "edit", task,
                       data={**_resume(episode, job), "speech_gate_round": n, "speech_gate": {
                           "video": v.get("video"), "sha256": v.get("sha256"), "review": v.get("review")}})
        db.update("jobs", to, doing=f"Speech check round {n} of {most}"[:200])
        flow.post(episode, line + f" The Editor fixes it (round {n} of {most}).", author="critic",
                  cite=v.get("review"), step="edit")
    st["open"] = {"sha256": v.get("sha256"), "video": v.get("video"), "review": v.get("review"), "job": to,
                  "at": db.now()}
    _save(episode, st)
    return {"action": "editor", "job": to, "round": n}


def limit_card(episode: str, v: dict, rounds: int) -> int:
    from .. import approvals
    body = (f"The speech gate still refuses the preview after {rounds} round(s) with the Editor: "
            f"{v.get('fails')} point(s) a viewer would hear.\n\n{fix_list(v)}\n\nYes: you see {v.get('video')} as it "
            "is, with these points listed on its card. No, with your words: one more round for the Editor.")
    card = approvals.propose(episode, "edit", "other",
                             f"Speech check: {v.get('fails')} point(s) left in {Path(str(v.get('video'))).name}"[:160],
                             body=body, file=v.get("review"), identity="critic", job=None,
                             data={"speech_gate_limit": {k: v.get(k) for k in ("video", "sha256", "review", "fails")}})
    return card["id"]


def on_card(card: dict) -> bool:
    """The user's answer on the limit card. True when handled here."""
    d = (card.get("data") or {}).get("speech_gate_limit")
    if not d:
        return False
    from ..conductor import queue
    episode = card["episode"]
    st = state(episode)
    if card["status"] == "accepted":
        st["allowed"] = list(dict.fromkeys([*(st.get("allowed") or []), d.get("sha256")]))[-20:]
        st["open"] = None
        _save(episode, st)
        queue.add(episode, "editor", "edit",
                  f"The user wants to see {d.get('video')} as it is (card #{card['id']}), although the speech gate "
                  f"lists {d.get('fails')} point(s). Do not change it. Propose the preview card with exactly that file "
                  f"and list the open points from {d.get('review')} in its body.", data=_resume(episode, None))
    else:
        st.update(round=0, open=None)
        _save(episode, st)
        v = verdict(str(d.get("sha256"))) or {"video": d.get("video"), "review": d.get("review"), "fails": d.get("fails")}
        queue.add(episode, "editor", "edit",
                  f"The user wants one more round on the speech check (card #{card['id']}). Their words: "
                  f"{card.get('reason') or 'see the latest chat messages'}. Fix the points in {d.get('review')}, render, "
                  "run `crewcut cut speech-gate <new video>` until it passes, then propose the preview card.\n"
                  + fix_list(v), data={**_resume(episode, None), "speech_gate_round": 1})
    return True


def after_job(job: dict, res=None) -> dict | None:
    """An Editor run ended while the video it was sent back for still fails: the next round (or the card)."""
    episode = job.get("episode")
    if job.get("identity") != "editor" or not episode or episode.startswith("_") or job.get("status") != "done":
        return None
    if settings()["mode"] != "block":
        return None
    st = state(episode)
    op = st.get("open") or {}
    if not op or op.get("card") or op.get("job") != job["id"]:
        return None
    with db.conn() as c:
        busy = c.execute("SELECT id FROM jobs WHERE episode = ? AND identity = 'editor' AND id != ? AND status IN "
                         "('queued', 'running')", (episode, job["id"])).fetchone()
        card = c.execute("SELECT id FROM cards WHERE episode = ? AND kind IN ('preview', 'final') AND status = 'open' "
                         "AND created >= ?", (episode, op.get("at") or "")).fetchone()
    if busy or card:
        return None
    v = verdict(str(op.get("sha256"))) or {"video": op.get("video"), "sha256": op.get("sha256"),
                                             "review": op.get("review"), "fails": "?"}
    return route(episode, v, job=job["id"], again=True)


def require(episode: str, video: Path, sha: str | None = None, job: int | None = None) -> dict:
    """The card gate (approvals.propose): pass, or raise Blocked. A refusal sends the fix list to the Editor."""
    from .. import approvals
    cfg = settings()
    if cfg["mode"] == "off":
        return {"skipped": "the speech gate is off"}
    video = Path(video)
    if video.suffix.lower() not in VIDEO_EXT:
        return {"skipped": "not a video"}
    try:
        info = media.probe(video)
    except (CutError, OSError, ValueError):
        return {"skipped": "not a readable video"}
    if not media.audio_streams(info):
        return {"skipped": "no sound track"}
    sha = sha or approvals.sha256(video)
    ep = paths.episode_dir(episode)
    name = rel(ep, video.resolve()) if ep.resolve() in video.resolve().parents else video.name
    v = verdict(sha)
    if v is None:
        raise Blocked(f"The speech gate has not checked {name} yet (double takes, clipped words). Run "
                      f"`crewcut cut speech-gate {name}` (it reads the whole video: about one minute per minute of "
                      "video, give the command a timeout of 10 minutes), then propose the card again.")
    st = state(episode)
    if v.get("pass"):
        if (st.get("open") or {}).get("sha256") and not (st["open"]).get("card"):
            st["open"] = None
            _save(episode, st)
        return v
    if sha in (st.get("allowed") or []):
        return {**v, "allowed": "the user said yes on the speech check card"}
    if cfg["mode"] == "warn":
        key = f"{KV}told:{sha}"
        if not db.kv_get(key):
            db.kv_set(key, "1")
            from ..conductor import flow
            flow.post(episode, f"Speech check fails on {name} ({v.get('fails')} point(s), list in {v.get('review')}). "
                      "The gate only warns in this studio.", author="critic", step="edit")
        return v
    routed = route(episode, v, job=job)
    where = ("a card asks the user what to do" if routed.get("action") == "card" or routed.get("card") else
             "this is the Editor's fix list" if routed.get("job") == job and job else "the Editor has the fix list")
    raise Blocked(f"The preview {name} may not go to the user: the speech gate fails ({v.get('fails')} point(s); "
                  f"{where}). Fix every point, render a new version, run `crewcut cut speech-gate <new video>` until "
                  f"it passes, then propose the card with that file. Full list: {v.get('review')}\n{fix_list(v)}", v)


def editor_note() -> str:
    """The line the Editor and the Critic get in the edit step while the gate is on."""
    cfg = settings()
    if cfg["mode"] == "off":
        return ""
    kinds = ", ".join(cfg["kinds"])
    return (f"\nThe speech gate is on ({cfg['mode']}): a card of kind {kinds} with a video needs `crewcut cut "
            "speech-gate <video>` to pass on exactly that file first (give it a 10 minute timeout). It transcribes "
            "the video, fails on a double take (a run of 4 words said twice within 20 s, or a restarted phrase, unless "
            "the approved script has it so) and on a clipped word or word rest at a cut (the source recording loud "
            "at the cut, a loud edge in a Short's cut report, an ERROR of the speaker-cut check). A failing video "
            "gets no card; the fix list (preview time, words, source clip and second) is in "
            "review/speech-gate-<video>.md. A loud edge is never a 'listen' hint: fix it.")


__all__ = ["Blocked", "DEFAULTS", "after_job", "check", "cut_check_findings", "double_takes", "edge_findings",
           "edge_verdict", "editor_note", "find_cut", "intended", "long_edges", "measure_edges", "on_card", "require",
           "reread", "route", "settings", "short_edges", "speech_mask", "state", "summary", "uncovered", "verdict"]

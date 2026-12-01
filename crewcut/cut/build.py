"""Build the speaker cut from a cut plan: one clip per cut, the joined picture, and the cleaned voice.

All plan paths are relative to the episode. Sources stay untouched. Output names are versioned and never overwritten:
  work/cut-vNNN/NN-<id>.mov         one clip per cut (DNxHR HQX, 10 bit, PCM sound)
  work/speaker-vNNN.mov             the joined speaker picture with camera sound (the edit plan's "base")
  audio/voice-vNNN.wav              the cleaned, levelled voice (the edit plan's "voice")
  work/edit-decisions-vNNN.json     what was built, frame by frame (verify, srt and the cut-check skill read it)

ffmpeg applies the source rotation before scaling; nothing is cropped or mirrored except the planned zoom.
Optional per cut: "zoom" with "zoom_center" (punch-in without a lens change), "tail" (picture after the last word with
the voice faded out), "audio" {"source", "offset"} (sound from a separate recorder: recorder time = picture time -
offset).
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path

from . import audio, media
from .common import CutError, check_version, inside, read_json, rel, write_new_json

RATE = 48000


def out_paths(ep_dir: Path, version: str) -> dict[str, Path]:
    return {"folder": ep_dir / "work" / f"cut-{version}", "rough": ep_dir / "work" / f"speaker-{version}.mov",
            "voice": ep_dir / "audio" / f"voice-{version}.wav",
            "manifest": ep_dir / "work" / f"edit-decisions-{version}.json"}


def frames_of(c: dict, fps: int) -> int:
    return round((c["end"] - c["start"] + float(c.get("tail", 0))) / float(c.get("speed", 1)) * fps)


def check_clip(c: dict, info: dict, width: int, height: int) -> int:
    """Validate one cut against its source probe. Returns the source rotation."""
    start, end, speed = c["start"], c["end"], c.get("speed", 1)
    if not all(math.isfinite(float(n)) for n in (start, end, speed)) or not 0 <= start < end or not 0.5 <= speed <= 2:
        raise CutError(f"cut {c.get('id')}: start, end or speed out of range")
    video = media.video_stream(info)
    if not video:
        raise CutError(f"cut {c['id']}: the source has no picture")
    if media.is_hdr(video):
        raise CutError(f"cut {c['id']}: HDR source. Decide the colour conversion first; nothing is converted on its own.")
    rot = media.rotation(video)
    w, h = int(video["width"]), int(video["height"])
    if rot % 180:
        w, h = h, w
    if abs(w / h - width / height) > 0.002:
        raise CutError(f"cut {c['id']}: source is {w}x{h}, the cut is {width}x{height}. Decide the framing first.")
    dur = media.duration(info)
    if dur is not None and end > dur:
        raise CutError(f"cut {c['id']}: ends at {end} s, after the end of the source ({dur:.2f} s)")
    if not media.audio_streams(info) and not c.get("audio"):
        raise CutError(f"cut {c['id']}: the source has no sound and no separate sound is given")
    return rot


def clip_filters(c: dict, fps: int, width: int, height: int) -> tuple[str, str, float]:
    """(video filter, audio filter, clip duration in seconds) for one cut."""
    speed = float(c.get("speed", 1))
    frames = frames_of(c, fps)
    if frames < 2:
        raise CutError(f"cut {c['id']} is too short")
    duration = frames / fps
    z = float(c.get("zoom", 1))
    cx, cy = c.get("zoom_center", [0.5, 0.5])
    crop = f"crop=iw/{z}:ih/{z}:(iw-iw/{z})*{cx}:(ih-ih/{z})*{cy}," if z > 1 else ""
    tail = float(c.get("tail", 0))
    speak = (c["end"] - c["start"]) / speed
    # The clip is `frames` long (rounded); trim must pass at least that much picture plus one frame, else ffmpeg waits
    # for a last frame that never comes (a real hang on a 1.52 s clip with a 1.50 s trim).
    keep = max(c["end"] - c["start"] + tail, duration * speed + 1 / fps)
    vf = (f"trim=duration={keep},setpts=(PTS-STARTPTS)/{speed},{crop}"
          f"fps={fps},scale={width}:{height}:flags=lanczos,setsar=1")
    if c.get("roll"):                               # level a tilted camera: rotate, edges hidden by 2.5 % zoom
        mw, mh = round(width * 1.025 / 2) * 2, round(height * 1.025 / 2) * 2
        vf = vf.replace(f"scale={width}:{height}:flags=lanczos,setsar=1",
                        f"scale={mw}:{mh}:flags=lanczos,format=gbrp,rotate=a={float(c['roll']):g}*PI/180:ow=iw:oh=ih:"
                        f"c=black,crop={width}:{height},format=yuv420p,setsar=1")
    if c.get("exposure"):                           # the camera's exposure ramp at the take start, evened out
        vf += "," + exposure_filter(c["exposure"], speed)
    if c.get("gain") and abs(float(c["gain"]) - 1) > 0.002:   # this take's exposure matched to the others (luma gain)
        g = float(c["gain"])
        vf += f",eq=contrast={g:.4f}:brightness={-(0.5 - BLACK / 255) * (1 - g):.5f}"
    if c.get("lut"):                                # shot matching: a 3D LUT that maps this shooting day's look to the target
        vf += f",format=rgb24,lut3d=file='{c['lut']}':interp=tetrahedral,format=yuv420p"
    if c.get("chroma"):                             # colour of one shooting day matched to the others (U, V offsets)
        du, dv = (float(x) for x in c["chroma"])
        vf += f",format=yuv420p,lutyuv=u='clip(val{du:+.2f},16,240)':v='clip(val{dv:+.2f},16,240)'"
    # With a tail the fade-out already silences everything after the last word. A leading atrim there deadlocked
    # ffmpeg (sound cut 0.5 s before the picture, the last frames never came).
    head = (f"asetpts=PTS-STARTPTS,atempo={speed}," if tail
            else f"atrim=duration={c['end'] - c['start']},asetpts=PTS-STARTPTS,atempo={speed},")
    if c.get("mic") is not None:                    # this take's microphone channel on both sides
        head = f"pan=stereo|c0=c{int(c['mic'])}|c1=c{int(c['mic'])}," + head
    af = (head + (f"afade=t=out:st={max(0, speak - 0.03)}:d=0.03," if tail else "")
          + f"apad,atrim=end_sample={round(duration * RATE)},"
          + f"afade=t=in:d=0.004,afade=t=out:st={max(0, duration - 0.006)}:d=0.006")
    return vf, af, duration


EXPOSURE_CHECK = 1        # version of the exposure-ramp correction; part of the reuse key
EXPOSURE_WINDOW = 5.0     # source seconds measured from a cut's start
BLACK = 16                # video black level (8-bit code value); the gain keeps it in place


def exposure_ramp(ys: list[float], fps: float) -> dict | None:
    """Pure: mean luma per frame (8-bit YAVG) of a cut's first seconds in the source -> the camera's exposure ramp.

    A camera on auto exposure (Sony ZV-E10, 30.11.2026) starts a take too bright and settles over one to three
    seconds; often it holds first and then drops. Cuts land on take starts, so a video pumped bright-dark after every
    cut. A ramp is a fall from the first frames to a settled level without a hard step (a cut, a flash, a hand before
    the lens) and without rising again (movement). The answer holds the measured curve as knots of (source seconds,
    gain); the gain scales luma around black so every frame lands on the settled level."""
    n = len(ys)
    if fps <= 0 or n < int(4.0 * fps):
        return None
    w = max(1, int(round(fps / 10)))                 # ~0.1 s on each side
    sm = [sum(ys[max(0, i - w):i + w + 1]) / len(ys[max(0, i - w):i + w + 1]) for i in range(n)]
    tail = sorted(ys[int(3.5 * fps):])
    settle = tail[len(tail) // 2]
    head = sum(ys[:3]) / 3
    k = head - settle
    if k < 4 or settle <= BLACK + 8:
        return None
    end = next((i for i in range(n) if sm[i] <= settle + 1.0), None)
    if end is None or end < 2:
        return None
    if any(abs(ys[i] - ys[i - 1]) > max(3.0, 0.5 * k) for i in range(1, end + 1)):
        return None                                  # a hard step: a cut, a flash or a hand, not the camera
    low = sm[0]
    for y in sm[:end + 1]:
        if y > low + max(2.0, 0.2 * k):
            return None                              # rises again: movement, not a ramp
        low = min(low, y)
    step = max(1, int(round(0.2 * fps)))
    idx = list(range(0, end, step)) + [end]
    knots = [[round(i / fps, 3), round((settle - BLACK) / max(sm[i] - BLACK, 1.0), 4)] for i in idx]
    knots[-1][1] = 1.0
    return {"settle": round(settle, 1), "excess": round(k, 1), "seconds": round(end / fps, 2), "knots": knots}


def exposure_filter(e: dict, speed: float) -> str:
    """eq filter: luma gain around black, linear between the measured knots (t is clip time, after the speed)."""
    parts = []
    for (t0, g0), (t1, g1) in zip(e["knots"], e["knots"][1:], strict=False):
        a, b = t0 / speed, t1 / speed
        parts.append(f"gte(t,{a:.4f})*lt(t,{b:.4f})*({g0 - 1:.4f}+({g1 - g0:.4f})*(t-{a:.4f})/{b - a:.4f})")
    g = "(1+" + "+".join(parts) + ")"
    return f"eq=eval=frame:contrast='{g}':brightness='-{0.5 - BLACK / 255:.5f}*(1-{g})'"


def luma_cmd(src: Path, start: float, seconds: float = EXPOSURE_WINDOW) -> list:
    return ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start:g}", "-t", f"{seconds:g}", "-i", str(src), "-an",
            "-vf", "scale=160:-2,signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-", "-f", "null", "-"]


def measure_exposure(c: dict, ep_dir: Path, fps: float) -> dict | None:
    out = media.run(luma_cmd(inside(ep_dir, c["source"]), float(c["start"])), check=False).stdout or ""
    ys = [float(v) for v in re.findall(r"YAVG=([\d.]+)", out)]
    return exposure_ramp(ys, fps)


def clip_cmd(c: dict, ep_dir: Path, dest: Path, fps: int, width: int, height: int) -> list:
    vf, af, duration = clip_filters(c, fps, width, height)
    a = c.get("audio")
    a_in = ["-ss", c["start"] - float(a["offset"]), "-i", inside(ep_dir, a["source"])] if a else []
    return ["ffmpeg", "-nostdin", "-v", "error", "-n", "-threads", "3", "-ss", c["start"],
            "-i", inside(ep_dir, c["source"]), *a_in, "-map", "0:v:0", "-map", "1:a:0" if a else "0:a:0",
            "-vf", vf, "-af", af, "-filter_threads", "2", "-t", duration,
            "-c:v", "dnxhd", "-profile:v", "dnxhr_hqx", "-pix_fmt", "yuv422p10le", "-threads", "3",
            "-c:a", "pcm_s24le", "-ar", str(RATE), "-ac", "2", "-map_metadata", "-1",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
            "-video_track_timescale", "30000", dest]


def concat_text(clips: list[dict], fps: int) -> str:
    """concat demuxer list; file names are relative to the list's own folder."""
    out = []
    for c in clips:
        name = Path(c["file"]).name.replace("'", "'\\''")
        out.append(f"file '{name}'\nduration {c['frames'] / fps}\n")
    return "".join(out)


def voice_cmds(rough: Path, voice: Path, filters: str, total_seconds: float, plan: dict,
               ) -> tuple[list, Callable[[dict], list]]:
    """First pass measures loudness; the returned function builds the second pass from the measurement."""
    i, tp, lra = float(plan.get("voice_lufs", -16)), float(plan.get("voice_tp", -2)), float(plan.get("voice_lra", 7))
    measure = ["ffmpeg", "-nostdin", "-hide_banner", "-i", rough, "-vn", "-af",
               f"{filters},{audio.loudnorm_filter(i, tp, lra)}", "-f", "null", "-"]

    def apply(measured: dict) -> list:
        return ["ffmpeg", "-nostdin", "-v", "error", "-n", "-i", rough, "-vn", "-af",
                f"{filters},{audio.loudnorm_filter(i, tp, lra, measured)}", "-ar", str(RATE), "-ac", "2",
                "-t", total_seconds, "-c:a", "pcm_s24le", voice]
    return measure, apply


CLIP_KEYS = ("source", "start", "end", "speed", "zoom", "zoom_center", "tail", "audio", "mic", "exposure_check", "roll",
             "chroma", "gain", "lut")


def same_clip(a: dict, b: dict) -> bool:
    """A clip of an older version can be reused when every value that shapes it is the same."""
    return all(a.get(k) == b.get(k) for k in CLIP_KEYS)


def prepare(plan_path: Path, ep_dir: Path, probe=media.probe) -> tuple[dict, list[dict], dict[str, Path]]:
    """Read and check the plan and all sources. No file is written."""
    cfg = read_json(plan_path)
    fps, version = int(cfg["fps"]), check_version(cfg["version"])
    if not 1 <= fps <= 120:
        raise CutError("frame rate must be between 1 and 120")
    width, height = int(cfg["width"]), int(cfg["height"])
    out = out_paths(ep_dir, version)
    clips, total, infos = [], 0, {}
    for i, c in enumerate(cfg["cuts"], 1):
        src = inside(ep_dir, c["source"])
        if not src.is_file():
            raise CutError(f"cut {c['id']}: source not found: {c['source']}")
        if c["source"] not in infos:
            infos[c["source"]] = probe(src)
        rot = check_clip(c, infos[c["source"]], width, height)
        a = c.get("audio")
        if a:
            a_src = inside(ep_dir, a["source"])
            a_start = c["start"] - float(a["offset"])
            a_len = media.duration(probe(a_src)) if a_src.is_file() else None
            if a_len is None or a_start < 0 or a_start + (c["end"] - c["start"]) > a_len:
                raise CutError(f"cut {c['id']}: the separate sound does not cover the cut")
        frames = frames_of(c, fps)
        if frames < 2:
            raise CutError(f"cut {c['id']} is too short")
        dest = out["folder"] / f"{i:02d}-{c['id']}.mov"
        clips.append({**c, "file": rel(ep_dir, dest), "frames": frames, "exposure_check": EXPOSURE_CHECK,
                      "timeline_in_frame": total, "timeline_out_frame": total + frames, "source_rotation": rot})
        total += frames
    return cfg, clips, out


def mic_channels(clips: list[dict], ep_dir: Path, plan: dict, levels=None) -> dict[str, int]:
    """Each take's microphone channel, also for a plan written by hand or by a script (not `crewcut cut plan`).

    A camera can record the radio mic on the left channel one day and on the right the next; a plan without "mic"
    per cut then kept raw stereo and the voice jumped sides (043 v018, 30.11.2026). Sets "mic" on every cut whose
    source has the voice on one side; a voice filter that already pans, and separate sound, stay as they are."""
    if str(plan.get("voice_filter", "")).startswith("pan="):
        return {}
    levels = levels or (lambda src: audio.channel_levels(src, 0.0, 120.0))
    found: dict[str, int | None] = {}
    for c in clips:
        if c.get("mic") is not None or c.get("audio"):
            continue
        if c["source"] not in found:
            found[c["source"]] = audio.mic_verdict(levels(inside(ep_dir, c["source"]))).get("channel")
        if found[c["source"]] is not None:
            c["mic"] = int(found[c["source"]])
    return {k: v for k, v in found.items() if v is not None}


def reuse_from(ep_dir: Path, old_version: str, clips: list[dict], folder: Path) -> list[str]:
    """Hard-link unchanged clips of an older version into the new folder. Returns the reused ids."""
    old_manifest = ep_dir / "work" / f"edit-decisions-{check_version(old_version)}.json"
    old_clips = read_json(old_manifest)["clips"]
    old = {Path(c["file"]).name: c for c in old_clips}
    reused = []
    for c in clips:
        prev = old.get(Path(c["file"]).name)
        if not (prev and same_clip(prev, c) and prev.get("frames") == c["frames"]):
            # by content: a split or removed piece shifts every later file number (043 v021, 30.11.2026)
            prev = next((o for o in old_clips if same_clip(o, c) and o.get("frames") == c["frames"]), None)
        if prev and same_clip(prev, c) and prev.get("frames") == c["frames"]:
            src = inside(ep_dir, prev["file"])
            dest = inside(ep_dir, c["file"])
            if src.is_file() and not dest.exists():
                try:
                    os.link(src, dest)
                except OSError:
                    shutil.copy2(src, dest)
                if prev.get("exposure"):
                    c["exposure"] = prev["exposure"]
                reused.append(c["id"])
    return reused


def build(plan_path: Path, ep_dir: Path, resume: bool = False, reuse: str | None = None, log=print) -> dict:
    cfg, clips, out = prepare(plan_path, ep_dir)
    fps, width, height = int(cfg["fps"]), int(cfg["width"]), int(cfg["height"])
    for key in ("rough", "voice", "manifest"):
        if out[key].exists():
            raise CutError(f"{rel(ep_dir, out[key])} exists already. Make a new plan version.")
    if out["folder"].exists() and not (resume or reuse):
        raise CutError(f"{rel(ep_dir, out['folder'])} exists. Use --resume to continue an interrupted build.")
    out["folder"].mkdir(parents=True, exist_ok=True)
    for source, ch in mic_channels(clips, ep_dir, cfg).items():
        log(f"microphone on the {'left' if ch == 0 else 'right'} channel, put on both sides: {source}")
    reused = reuse_from(ep_dir, reuse, clips, out["folder"]) if reuse else []
    for c in clips:
        dest = inside(ep_dir, c["file"])
        if dest.is_file():
            got = probe_frames(dest)
            if got == c["frames"]:
                log(f"reused: {c['id']}")
                continue
            dest.unlink()
        c["exposure"] = measure_exposure(c, ep_dir, fps)
        if c["exposure"]:
            log(f"exposure ramp evened out: {c['id']} {c['exposure']}")
        media.run(clip_cmd(c, ep_dir, dest, fps, width, height))
        got = probe_frames(dest)
        if got != c["frames"]:
            raise CutError(f"frame count of {c['id']} is {got}, expected {c['frames']}")
        one_sided(c["id"], audio.channel_levels(dest), cfg)
        log(f"prepared: {c['id']} {c['frames']} frames")
    concat = out["folder"] / "concat.txt"
    concat.write_text(concat_text(clips, fps), encoding="utf-8")
    media.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "concat", "-safe", "0", "-i", concat, "-c", "copy",
               out["rough"]])
    total = sum(c["frames"] for c in clips)
    measure, apply = voice_cmds(out["rough"], out["voice"], cfg["voice_filter"], total / fps, cfg)
    measured = audio.parse_loudnorm(media.run(measure).stderr)
    media.run(apply(measured))
    levels = audio.channel_levels(out["voice"])
    if len(levels) == 2 and abs(levels[0] - levels[1]) > 10:
        raise CutError(f"the voice is one-sided (channels {levels} dB). Set mic_channel in the selects "
                       "(0 left, 1 right) and make a new plan version.")
    manifest = {"version": cfg["version"], "fps": fps, "frames": total, "duration_seconds": total / fps,
                "width": width, "height": height, "clips": clips, "rough": rel(ep_dir, out["rough"]),
                "voice": rel(ep_dir, out["voice"]), "voice_measurement_before_normalization": measured,
                "voice_channel_levels_db": levels, "framing": "full rotated source frame, only the planned zoom",
                "plan": rel(ep_dir, plan_path), "reused": reused}
    write_new_json(out["manifest"], manifest)
    from . import prune
    prune.after_write(ep_dir, log)   # only the newest two speaker cuts and clip folders stay
    return {"frames": total, "seconds": round(total / fps, 2), "clips": len(clips),
            "manifest": rel(ep_dir, out["manifest"]), "speaker": manifest["rough"], "voice": manifest["voice"]}


def one_sided(cut_id: str, levels: list[float], plan: dict) -> None:
    """Every clip, not only the whole voice track: a track half left, half right looks balanced on average."""
    if len(levels) != 2 or max(levels) < -60:       # mono, or a clip with no sound to speak of
        return
    if abs(levels[0] - levels[1]) > 10 and not str(plan.get("voice_filter", "")).startswith("pan="):
        raise CutError(f"cut {cut_id}: the voice is on one side only (channels {levels} dB). Make a new plan "
                       "version: `crewcut cut plan` sets each take's microphone channel, or set mic_channel "
                       "(0 left, 1 right) on the selects when all takes share it.")


def probe_frames(path: Path) -> int | None:
    """Frame count from the clip header (MOV writes it); counted from the packets only when missing."""
    for extra, key in (([], "nb_frames"), (["-count_packets"], "nb_read_packets")):
        out = media.run(["ffprobe", "-v", "error", "-select_streams", "v:0", *extra, "-show_entries",
                         f"stream={key}", "-of", "json", path]).stdout
        try:
            return int((json.loads(out).get("streams") or [{}])[0][key])
        except (KeyError, TypeError, ValueError):
            continue
    return None

"""Building the speaker cut: command lines, checks of the sources, reuse of unchanged clips. ffmpeg never runs."""

import json

import pytest

from crewcut.cut import build, common

VIDEO = {"format": {"duration": "568.32"},
         "streams": [{"codec_type": "video", "width": 3840, "height": 2160, "color_transfer": "bt709"},
                     {"codec_type": "audio", "channels": 2}]}


def cut(**kw):
    c = {"id": "s1", "source": "originals/a.MP4", "start": 81.1, "end": 89.24, "speed": 1.1, "zoom": 1.12,
         "zoom_center": [0.36, 0], "expected_text": "x"}
    c.update(kw)
    return c


def test_frames_follow_speed_and_tail():
    assert build.frames_of(cut(), 25) == 185          # a real clip: 8.14 s at 1.1x and 25 fps
    assert build.frames_of(cut(tail=0.24), 25) == round((8.14 + 0.24) / 1.1 * 25)


def test_filters_crop_for_zoom_and_fade_with_tail():
    vf, af, dur = build.clip_filters(cut(), 25, 1920, 1080)
    assert vf.startswith("trim=duration=") and "crop=iw/1.12:ih/1.12:(iw-iw/1.12)*0.36:(ih-ih/1.12)*0" in vf
    assert vf.endswith("fps=25,scale=1920:1080:flags=lanczos,setsar=1")
    assert af.startswith("atrim=duration=") and "atempo=1.1" in af and abs(dur - 7.4) < 1e-9
    vf, af, _ = build.clip_filters(cut(zoom=1.0, tail=0.24), 25, 1920, 1080)
    assert "crop=" not in vf
    assert af.startswith("asetpts=PTS-STARTPTS,atempo=1.1,afade=t=out:")     # no leading atrim with a tail


def test_too_short_clip_is_refused():
    with pytest.raises(common.CutError):
        build.clip_filters(cut(start=1.0, end=1.03, speed=1.0), 25, 1920, 1080)


def test_clip_command_maps_separate_sound(episode):
    dest = episode / "work" / "cut-v001" / "01-s1.mov"
    argv = build.clip_cmd(cut(), episode, dest, 25, 1920, 1080)
    assert argv[:6] == ["ffmpeg", "-nostdin", "-v", "error", "-n", "-threads"]
    assert "0:a:0" in argv and "dnxhr_hqx" in argv and argv[-1] == dest
    argv = build.clip_cmd(cut(audio={"source": "audio/rec.wav", "offset": 2.5}), episode, dest, 25, 1920, 1080)
    assert argv[argv.index("1:a:0") - 1] == "-map"
    second_input = [i for i, a in enumerate(argv) if a == "-i"][1]
    assert str(argv[second_input + 1]).endswith("audio/rec.wav")
    assert argv[second_input - 2:second_input] == ["-ss", pytest.approx(81.1 - 2.5)]   # recorder time


def test_clip_command_refuses_paths_outside_the_episode(episode):
    with pytest.raises(common.CutError):
        build.clip_cmd(cut(source="../../secret.MP4"), episode, episode / "x.mov", 25, 1920, 1080)


def test_source_checks():
    assert build.check_clip(cut(), VIDEO, 1920, 1080) == 0
    hdr = json.loads(json.dumps(VIDEO))
    hdr["streams"][0]["color_transfer"] = "arib-std-b67"
    with pytest.raises(common.CutError, match="HDR"):
        build.check_clip(cut(), hdr, 1920, 1080)
    with pytest.raises(common.CutError, match="framing"):
        build.check_clip(cut(), VIDEO, 1080, 1920)
    rotated = json.loads(json.dumps(VIDEO))
    rotated["streams"][0]["side_data_list"] = [{"rotation": -90}]
    assert build.check_clip(cut(), rotated, 1080, 1920) == -90
    with pytest.raises(common.CutError, match="after the end"):
        build.check_clip(cut(start=560, end=570), VIDEO, 1920, 1080)
    with pytest.raises(common.CutError):
        build.check_clip(cut(speed=3), VIDEO, 1920, 1080)


def test_concat_list_uses_names_next_to_it():
    clips = [{"file": "work/cut-v001/01-a.mov", "frames": 50}, {"file": "work/cut-v001/02-it's.mov", "frames": 25}]
    text = build.concat_text(clips, 25)
    assert text == "file '01-a.mov'\nduration 2.0\nfile '02-it'\\''s.mov'\nduration 1.0\n"


def test_voice_passes():
    measure, apply = build.voice_cmds("r.mov", "v.wav", "highpass=f=75", 10.0, {"voice_lufs": -16})
    assert measure[measure.index("-af") + 1] == "highpass=f=75,loudnorm=I=-16:TP=-2:LRA=7:print_format=json"
    second = apply({"input_i": "-18", "input_tp": "-1", "input_lra": "2", "input_thresh": "-28",
                    "target_offset": "0.1"})
    assert "measured_I=-18" in second[second.index("-af") + 1] and second[-1] == "v.wav"


def test_prepare_checks_everything_before_writing(episode):
    (episode / "originals" / "a.MP4").write_bytes(b"x")
    plan = {"version": "v002", "fps": 25, "width": 1920, "height": 1080, "voice_filter": "anull",
            "cuts": [cut(), cut(id="s2", start=100.0, end=102.0)]}
    p = episode / "edit" / "cut-plan-v002.json"
    p.write_text(json.dumps(plan))
    cfg, clips, out = build.prepare(p, episode, probe=lambda path: VIDEO)
    assert [c["file"] for c in clips] == ["work/cut-v002/01-s1.mov", "work/cut-v002/02-s2.mov"]
    assert clips[1]["timeline_in_frame"] == 185 and clips[1]["timeline_out_frame"] == 185 + 45
    assert out["manifest"].name == "edit-decisions-v002.json" and out["manifest"].parent.name == "work"
    assert out["rough"].name == "speaker-v002.mov" and out["voice"].name == "voice-v002.wav"
    assert not (episode / "work" / "cut-v002").exists()
    plan["version"] = "2"
    p.write_text(json.dumps(plan))
    with pytest.raises(common.CutError):
        build.prepare(p, episode, probe=lambda path: VIDEO)


def test_reuse_only_identical_clips(episode):
    old = episode / "work" / "cut-v001"
    old.mkdir(parents=True)
    (old / "01-s1.mov").write_bytes(b"same")
    (old / "02-s2.mov").write_bytes(b"old")
    a, b = cut(), cut(id="s2", start=100.0, end=102.0)
    old_clips = [{**a, "file": "work/cut-v001/01-s1.mov", "frames": 185},
                 {**b, "file": "work/cut-v001/02-s2.mov", "frames": 45}]
    (episode / "work" / "edit-decisions-v001.json").write_text(json.dumps({"clips": old_clips}))
    new = episode / "work" / "cut-v002"
    new.mkdir()
    clips = [{**a, "file": "work/cut-v002/01-s1.mov", "frames": 185},
             {**b, "start": 100.1, "file": "work/cut-v002/02-s2.mov", "frames": 45}]   # s2 changed, same frames
    assert build.reuse_from(episode, "v001", clips, new) == ["s1"]
    assert (new / "01-s1.mov").read_bytes() == b"same" and not (new / "02-s2.mov").exists()


def test_cut_with_its_own_mic_channel_puts_it_on_both_sides():
    _, af, _ = build.clip_filters(cut(mic=1), 25, 1920, 1080)
    assert af.startswith("pan=stereo|c0=c1|c1=c1,atrim=duration=")
    _, af, _ = build.clip_filters(cut(), 25, 1920, 1080)
    assert not af.startswith("pan=")
    assert not build.same_clip(cut(mic=1), cut(mic=0))               # a clip of the other channel is not reused


def test_one_sided_clip_is_refused_unless_the_voice_filter_pans():
    with pytest.raises(common.CutError, match="one side only"):
        build.one_sided("s3", [-24.0, -71.0], {"voice_filter": "highpass=f=75"})
    build.one_sided("s3", [-24.0, -71.0], {"voice_filter": "pan=stereo|c0=c0|c1=c0,highpass=f=75"})
    build.one_sided("s3", [-24.5, -24.0], {"voice_filter": "highpass=f=75"})   # both sides alike
    build.one_sided("s3", [-80.0, -91.0], {"voice_filter": "highpass=f=75"})   # no sound to speak of
    build.one_sided("s3", [], {"voice_filter": "highpass=f=75"})               # mono


def _ramp(fps=25, seconds=5.0, settle=94.5, excess=17.6, tau=1.7):
    import math
    return [settle + excess * math.exp(-(i / fps) / tau) for i in range(int(seconds * fps))]


def test_exposure_ramp_found_at_a_take_start():
    e = build.exposure_ramp(_ramp(), 25)
    assert e and abs(e["settle"] - 94.5) < 2 and e["excess"] > 14 and e["knots"][0][0] == 0
    assert e["knots"][0][1] < 0.85 and e["knots"][-1][1] == 1.0
    # 039 v016 at 10.56 s, measured: holds about one second, then drops to the settled level
    real = [112, 110] + [107] * 20 + [106] * 10 + [103] * 6 + [99] * 6 + [97] * 6 + [93] * 6 + [94] * 6 + [95] * 63
    e = build.exposure_ramp([float(y) for y in real], 25)
    assert e and e["settle"] == 95 and 1.3 < e["seconds"] < 2.4


def test_no_exposure_ramp_for_flat_steps_and_movement():
    assert build.exposure_ramp([90.0] * 125, 25) is None                                  # settled from the start
    flash = [230.0] + [47.0] * 124                                                         # a white frame, a graphic
    assert build.exposure_ramp(flash, 25) is None
    wobble = [95 + (6 if (i // 10) % 2 else -6) for i in range(125)]                       # a hand moves, no ramp
    assert build.exposure_ramp([float(y) for y in wobble], 25) is None
    assert build.exposure_ramp(_ramp(seconds=2.0), 25) is None                             # too short to know
    assert build.exposure_ramp(_ramp(excess=2.5), 25) is None                              # too small to see


def test_exposure_filter_follows_the_knots_in_clip_time():
    e = {"settle": 95.0, "excess": 17.0, "seconds": 0.4, "knots": [[0.0, 0.83], [0.2, 0.9], [0.4, 1.0]]}
    vf, _, _ = build.clip_filters(cut(exposure=e), 25, 1920, 1080)
    assert "setsar=1,eq=eval=frame:contrast='(1+gte(t,0.0000)*lt(t,0.1818)*(-0.1700+(0.0700)*(t-0.0000)/0.1818)" in vf
    assert ":brightness='-0.43725*(1-(1+" in vf
    vf, _, _ = build.clip_filters(cut(), 25, 1920, 1080)
    assert "eq=" not in vf
    assert not build.same_clip(cut(exposure_check=build.EXPOSURE_CHECK), cut())   # old clips are built again


def test_build_finds_each_takes_mic_channel_when_the_plan_has_none(episode):
    clips = [cut(id="a", source="originals/day1.MP4"), cut(id="b", source="originals/day2.MP4"),
             cut(id="c", source="originals/day1.MP4", mic=1), cut(id="d", source="originals/rec.MP4",
                                                                  audio={"source": "x.wav", "offset": 0})]
    lv = {"day1.MP4": [-22.0, -70.0], "day2.MP4": [-71.0, -21.0]}
    found = build.mic_channels(clips, episode, {"voice_filter": "highpass=f=75"}, lambda src: lv[src.name])
    assert found == {"originals/day1.MP4": 0, "originals/day2.MP4": 1}
    assert [c.get("mic") for c in clips] == [0, 1, 1, None]       # a set channel and separate sound stay
    clips = [cut(id="a", source="originals/day1.MP4")]
    assert build.mic_channels(clips, episode, {"voice_filter": "pan=stereo|c0=c0|c1=c0,x"}, lambda s: lv[s.name]) == {}
    assert "mic" not in clips[0]


def test_roll_and_chroma_per_cut():
    # 043: day one tilted -0.5 degrees, the pickup -0.1; the day clips were warmer than the pickup
    vf, _, _ = build.clip_filters(cut(roll=-0.5, chroma=[1.6, -1.15]), 25, 1920, 1080)
    assert "scale=1968:1108:flags=lanczos,format=gbrp,rotate=a=-0.5*PI/180:ow=iw:oh=ih:c=black,crop=1920:1080" in vf
    assert vf.endswith("lutyuv=u='clip(val+1.60,16,240)':v='clip(val-1.15,16,240)'")
    vf, _, _ = build.clip_filters(cut(), 25, 1920, 1080)
    assert "rotate" not in vf and "lutyuv" not in vf
    assert not build.same_clip(cut(roll=-0.5), cut())


def test_reuse_finds_a_clip_whose_number_moved(episode):
    # 043 v021: a split piece early on shifted every later file number; those clips are the same and are reused
    old = episode / "work" / "cut-v001"
    old.mkdir(parents=True)
    (old / "01-s1.mov").write_bytes(b"same")
    a = cut()
    (episode / "work" / "edit-decisions-v001.json").write_text(
        json.dumps({"clips": [{**a, "file": "work/cut-v001/01-s1.mov", "frames": 185}]}))
    new = episode / "work" / "cut-v002"
    new.mkdir()
    clips = [cut(id="s0", start=10.0, end=12.0) | {"file": "work/cut-v002/01-s0.mov", "frames": 50},
             {**a, "file": "work/cut-v002/02-s1.mov", "frames": 185}]
    assert build.reuse_from(episode, "v001", clips, new) == ["s1"]
    assert (new / "02-s1.mov").read_bytes() == b"same" and not (new / "01-s0.mov").exists()


def test_gain_per_cut_matches_a_takes_exposure():
    # 043: the wall measured 132.6 to 143.6 between takes of the same camera; each cut gets its own luma gain
    vf, _, _ = build.clip_filters(cut(gain=1.08), 25, 1920, 1080)
    assert vf.endswith("eq=contrast=1.0800:brightness=0.03498")
    vf, _, _ = build.clip_filters(cut(gain=1.0), 25, 1920, 1080)
    assert "eq=contrast" not in vf
    assert not build.same_clip(cut(gain=1.05), cut())


def test_lut_per_cut_for_shot_matching():
    vf, _, _ = build.clip_filters(cut(lut="/studio/episodes/x/luts/abend.cube"), 25, 1920, 1080)
    assert "format=rgb24,lut3d=file='/studio/episodes/x/luts/abend.cube':interp=tetrahedral,format=yuv420p" in vf
    assert not build.same_clip(cut(lut="a.cube"), cut())

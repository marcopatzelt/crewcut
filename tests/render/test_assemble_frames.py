"""The finished picture holds exactly the frames of its pieces (043 v017 had 6047 for 6042: overlays slipped)."""
import shutil
import subprocess

import pytest

from crewcut.render import assemble

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def _piece(path, frames, color):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"color=c={color}:s=64x36:r=25",
                    "-frames:v", str(frames), "-c:v", "libx264", "-g", "25", "-video_track_timescale", "12800",
                    str(path)], check=True)


def test_final_encode_keeps_every_frame(tmp_path):
    sizes = [7, 13, 3, 29, 1, 11, 17]
    files = []
    for i, n in enumerate(sizes):
        f = tmp_path / f"{i:03d}.mkv"
        _piece(f, n, "red" if i % 2 else "blue")
        files.append(f)
    lst = tmp_path / "list.txt"
    lst.write_text("".join(f"file '{f}'\n" for f in files))
    raw = tmp_path / "raw.mkv"
    subprocess.run(assemble.concat_cmd(lst, sum(sizes) / 25, raw), check=True)
    wav = tmp_path / "a.m4a"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                    "-t", f"{sum(sizes) / 25:.3f}", "-c:a", "aac", str(wav)], check=True)
    out = tmp_path / "out.mp4"
    subprocess.run(assemble.final_cmd(raw, wav, 20, 25, out), check=True)
    n = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v", "-show_entries",
                        "stream=nb_read_frames", "-of", "csv=p=0", str(out)], capture_output=True, text=True).stdout
    assert int(n) == sum(sizes)


def test_final_encode_numbers_frames_and_concat_has_no_time_limit(tmp_path):
    cmd = assemble.final_cmd(tmp_path / "v.mkv", tmp_path / "a.m4a", 17, 25, tmp_path / "o.mp4")
    assert "settb=1/25,setpts=N" in cmd and "-r" not in cmd
    assert "-t" not in assemble.concat_cmd(tmp_path / "l.txt", 10.0, tmp_path / "o.mkv")

#!/usr/bin/env python3
"""Record a PS1 FMV's audio unattended via the runtime debug server.

Launches the (debug-tools) runtime with PSX_AUDIO_CAPTURE set, injects pad
input over the TCP debug protocol (localhost:4370) until the runtime logs
the target movie run starting, lets the movie play out, then trims the raw
capture at the exact audio sample logged for the trigger — producing the
<stem>.wav that pairs with the carved <stem>.str for the Extras gallery.

PS1 FMV music is SPU-sequenced by the game (there is no XA stream on the
disc to demux), so recording the live mix is the faithful extraction path.
Spells are silent in both versions; this targets story FMVs (opening,
endings). For endings, boot from a savestate near the scene (the runtime
auto-loads slot 0 when present) and drive the trigger with the title-menu
sequence (--menu-downs + Cross), or extend with timed input scripts.

Usage:
  record_fmv.py --exe build-debug/ValkyrieRecomp \
      --disc "disc/Disc1/Valkyrie Profile (USA) (Disc 1).cue" \
      --pattern d1_movie_00 --movie-seconds 79 \
      --out ps1_assets/movies/d1_movie_00_320x240.wav
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import wave
from pathlib import Path


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(errors="replace")
            except Exception:
                pass


class DebugClient:
    """One request per connection (the IO thread answers ping itself with a
    frameless pong and closes; everything else is forwarded to the emu
    thread, one reply, then close). Connect per call."""

    def __init__(self, port: int):
        self.port = port
        self.seq = 0
        self.sock = True  # truthy once connect() probe succeeded

    def connect(self, timeout_s: float) -> bool:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if self.call("frame") is not None:
                return True
            time.sleep(0.5)
        self.sock = None
        return False

    def call(self, cmd: str, **kw) -> dict | None:
        self.seq += 1
        req = {"id": self.seq, "cmd": cmd, **kw}
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
                s.settimeout(15)
                s.sendall((json.dumps(req) + "\n").encode())
                buf = b""
                while b"\n" not in buf:
                    chunk = s.recv(65536)
                    if not chunk:
                        return None
                    buf += chunk
                return json.loads(buf.split(b"\n", 1)[0].decode("utf-8", "replace"))
        except Exception:
            return None


def trim_wav(raw_wav: Path, out_wav: Path, start_frame: int, max_seconds: float):
    """Copy raw[start_frame : start_frame+max_seconds] to out_wav (PCM16)."""
    src = wave.open(str(raw_wav), "rb")
    params = src.getparams()
    total = src.getnframes()
    take = min(total - start_frame, int(max_seconds * params.framerate))
    if take <= 0:
        src.close()
        raise SystemExit(f"raw capture too short: {total} frames, trigger at {start_frame}")
    src.setpos(start_frame)
    data = src.readframes(take)
    src.close()
    dst = wave.open(str(out_wav), "wb")
    dst.setparams(params)
    dst.writeframes(data)
    dst.close()
    return take / params.framerate


def onset_after(wav_path: Path, from_sec: float) -> float | None:
    """First 0.25 s block (at/after from_sec) whose RMS exceeds -36 dBFS."""
    w = wave.open(str(wav_path), "rb")
    rate = w.getframerate()
    block = rate // 4
    w.setpos(int(from_sec * rate))
    thresh = 500.0  # int16 RMS
    pos = from_sec
    while True:
        data = w.readframes(block)
        if len(data) < block * 4:
            break
        samples = struct.unpack(f"<{len(data) // 2}h", data)
        rms = (sum(s * s for s in samples) / len(samples)) ** 0.5
        if rms > thresh:
            w.close()
            return pos
        pos += 0.25
    w.close()
    return None


def main() -> int:
    _configure_stdio()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--exe", required=True, help="debug-tools runtime binary")
    ap.add_argument("--disc", required=True, help="disc image/cue to boot")
    ap.add_argument("--pattern", required=True,
                    help="substring of the ps1_assets .str filename to trigger on")
    ap.add_argument("--out", required=True, help="final trimmed .wav path")
    ap.add_argument("--raw", default="",
                    help="raw capture path (default: <out>.raw.wav)")
    ap.add_argument("--movie-seconds", type=float, default=90,
                    help="expected movie duration (wait = this + 8 s tail)")
    ap.add_argument("--timeout-run", type=float, default=240,
                    help="seconds to wait for the run-start log line")
    ap.add_argument("--port", type=int, default=4370)
    ap.add_argument("--menu-downs", type=int, default=5,
                    help="Down presses before Cross in the fallback menu "
                         "sequence (title-menu item offset; 5 with a save "
                         "present, 6 without — VP opening option)")
    ap.add_argument("--down-mask", default="0040", help="pad bit for Down (hex)")
    ap.add_argument("--cross-mask", default="4000", help="pad bit for Cross (hex)")
    ap.add_argument("--no-press", action="store_true",
                    help="do not inject pad presses (movie autoplays)")
    ap.add_argument("--clean-profile", default="",
                    help="dir for a clean exe profile (exe copied, assets "
                         "symlinked, NO savestate/settings -> cold boot "
                         "autoplays boot FMVs like the opening)")
    args = ap.parse_args()

    exe = Path(args.exe).expanduser().resolve()
    disc = Path(args.disc).expanduser()
    if not disc.is_absolute():
        disc = (Path.cwd() / disc).resolve()
    out = Path(args.out).expanduser().resolve()
    raw = Path(args.raw).expanduser().resolve() if args.raw else out.with_suffix(".raw.wav")
    raw.parent.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    press_word = None  # (per-button words computed in press())

    env = dict(os.environ)
    env["PSX_AUDIO_CAPTURE"] = str(raw)
    env["PSX_ANDROID_ASSETS"] = "0"  # record the original disc playback
    env["PSX_DISPLAY_RING"] = "0"    # forensic VRAM ring off (guest pace)
    env.pop("PSX_MOVIE_TEST", None)
    env.pop("PSX_MOVIE_TEST_DECODE", None)
    if args.clean_profile:
        prof = Path(args.clean_profile).expanduser().resolve()
        prof.mkdir(parents=True, exist_ok=True)
        dst_exe = prof / exe.name
        if not dst_exe.exists() or dst_exe.stat().st_size != exe.stat().st_size:
            shutil.copy2(exe, dst_exe)
        for name in ("android_assets", "ps1_assets", "bios", "mods"):
            link, srcd = prof / name, exe.parent / name
            if srcd.is_dir() and not link.exists():
                link.symlink_to(srcd, target_is_directory=True)
        for name in ("game.toml", "game_options.toml", "cheats.txt"):
            link, srcf = prof / name, exe.parent / name
            if srcf.is_file() and not link.exists():
                link.symlink_to(srcf)
        exe = dst_exe
        print(f"clean profile: {prof} (no savestate/settings -> cold boot)")

    # Preflight: a stale runtime on the debug port would answer frame/press
    # calls meant for ours (observed live: an orphaned guided session).
    _pre = DebugClient(args.port)
    if _pre.call("frame") is not None:
        print(f"error: something already answers on 127.0.0.1:{args.port} "
              "(stale runtime?); kill it before recording", file=sys.stderr)
        return 1

    log_path = raw.with_suffix(".runtime.log")
    log_fh = open(log_path, "wb")
    print(f"launching {exe} (capture -> {raw}, log -> {log_path})")
    proc = subprocess.Popen(
        [str(exe), "--no-launcher", "--disc", str(disc)],
        stdout=log_fh, stderr=subprocess.STDOUT, env=env)

    found = {}
    lines: list[str] = []
    log_pos = [0]

    def scan_log():
        # Poll the runtime stdout file (pipe buffering delayed lines by
        # minutes in earlier iterations; a file tail is exact).
        try:
            data = log_path.read_bytes()
        except OSError:
            return
        text = data[log_pos[0]:].decode("utf-8", "replace")
        log_pos[0] = len(data)
        for line in text.splitlines():
            lines.append(line + "\n")
            if "ps1 movie run start:" in line and args.pattern in line and "at" not in found:
                mg = re.search(r"guest_frame=(\d+)", line)
                ma = re.search(r"audio_frames=(\d+)", line)
                mf = re.search(r"ps1 movie run start: (\S+)", line)
                if mg and ma and mf:
                    found.update(at=time.time(), file=mf.group(1),
                                 guest_frame=int(mg.group(1)), audio_frames=int(ma.group(1)))
                    print(f"TRIGGER {mf.group(1)} guest_frame={mg.group(1)} audio_frames={ma.group(1)}", flush=True)

    client = DebugClient(args.port)
    if not args.no_press:
        if client.connect(60):
            print("debug server connected")
        else:
            print("warning: debug server unreachable; continuing without input injection")

    def guest_frame() -> int | None:
        r = client.call("frame") if client.sock else None
        return r.get("frame") if r else None

    def wait_guest(delta: int, timeout_s: float = 180) -> None:
        f0 = guest_frame()
        if f0 is None:
            time.sleep(min(10, timeout_s))
            return
        end = time.time() + timeout_s
        while time.time() < end:
            scan_log()
            f = guest_frame()
            if f is not None and f - f0 >= delta:
                return
            time.sleep(0.3)

    def press(mask_hex: str, frames: int = 15):
        word = (~int(mask_hex, 16)) & 0xFFFF
        client.call("press", buttons=word, frames=frames)

    # Phase A: wait for autoplay (boot-triggered FMVs play on their own;
    # pressing anything can skip them). Paced by guest frames, not wall
    # time, so debug-build slowdown doesn't matter.
    deadline = time.time() + args.timeout_run
    while time.time() < deadline and "at" not in found:
        scan_log()
        if proc.poll() is not None:
            scan_log()
            print(f"error: runtime exited early (code {proc.returncode})")
            print("".join(lines[-15:]))
            return 1
        gf = guest_frame()
        if gf is not None and gf >= 3600:
            break  # title/demo reached -> dialogue-advance phase
        time.sleep(0.5)

    # Phase B: advance the attract demo dialogue with repeated Cross
    # presses (every 300 guest frames) until the FMV segment starts.
    # Verified live: title -> demo dialogue scenes -> opening FMV follows
    # a Cross that advances the last dialogue box. Stop pressing the
    # moment the run-start log line lands (scan_log runs every iteration).
    if "at" not in found and not args.no_press and client.sock:
        print("dialogue advance: Cross every 300 guest frames until trigger")
        presses = 0
        while "at" not in found and time.time() < deadline and presses < 60:
            scan_log()
            if "at" in found:
                break
            press(args.cross_mask, frames=20)
            presses += 1
            wait_guest(300)
    if "at" not in found:
        print(f"error: movie pattern {args.pattern!r} never started within {args.timeout_run}s")
        print("--- runtime stdout (last 30 lines) ---")
        print("".join(lines[-30:]))
        proc.terminate()
        return 1

    wait_s = args.movie_seconds + 8
    print(f"movie playing; waiting {wait_s:.0f} s for it to finish...")
    time.sleep(wait_s)
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()

    dur = trim_wav(raw, out, found["audio_frames"], args.movie_seconds + 4)
    onset = onset_after(out, 0.0)
    delta = (onset if onset is not None else -1.0)
    print(f"trimmed wav: {out} ({dur:.1f} s), music onset at +{delta:.2f} s after trigger")

    report = out.with_suffix(".recording.txt")
    report.write_text(
        "PS1 FMV audio recording — execution report (automated)\n"
        "========================================================\n"
        f"Movie:        {found['file']}\n"
        f"Audio file:   {out.name} (PCM16, trimmed from runtime capture)\n"
        "Method:       tools/record_fmv.py — PSX_AUDIO_CAPTURE tap +\n"
        "              debug-server pad injection until the run-start log.\n"
        f"Disc:         {disc}\n"
        f"Exe:          {exe}\n"
        f"Trigger:      guest_frame={found['guest_frame']}, "
        f"audio_frames={found['audio_frames']} (run-start log line)\n"
        f"Music onset:  +{delta:.2f} s after trim point (RMS scan)\n"
        f"Trim:         start_sample={found['audio_frames']} of {raw.name}, "
        f"length {dur:.1f} s\n"
        "Replicating:  same command; for endings boot from a savestate\n"
        "              near the scene and adjust --pattern/--movie-seconds.\n",
        encoding="utf-8")
    print(f"report: {report}")
    return 0 if onset is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())

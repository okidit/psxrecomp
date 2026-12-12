#!/usr/bin/env python3
"""Carve PS1 disc FMVs (STR/MDEC sector runs) out of the game discs and stage
them for the runtime's Extras gallery / asset-substitution layer.

Framework tool — title identity comes from ``game.toml``: the disc roster is
``[game] discs`` and the optional ``[ps1_assets]`` section holds ``enabled``
and ``out_dir`` (default ``ps1_assets``). Extra disc paths may be given with
repeated ``--disc`` (the CLI passes the prepared working disc first, then the
remaining roster discs that exist on disk).

Method: scan each disc image sector-by-sector (2048-byte user-data units) for
STR sector headers (status 0x0160, type 0x8001 = MDEC), group contiguous
sectors with a consistent frame/sector-offset sequence into runs, carve each
run verbatim to ``movies/d<disc>_movie_<idx>_<W>x<H>.str`` and dedupe across
discs by content hash (multi-disc sets usually duplicate spell movies).
Prints RESULT_MANIFEST=<path> last; manifest lines are
``disc<TAB>start_lba<TAB>end_lba<TAB>file`` (same format as the Android
asset manifest, so one gallery can list both sets).
"""

from __future__ import annotations

import argparse
import hashlib
import re
import struct
import sys
from pathlib import Path


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(errors="replace")
            except Exception:
                pass


def _parse_array_items(inner: str):
    items, cur, in_str = [], "", False
    i = 0
    while i < len(inner):
        c = inner[i]
        if in_str:
            if c == "\\" and i + 1 < len(inner):
                cur += inner[i + 1]; i += 2; continue
            if c == '"':
                in_str = False
            else:
                cur += c
        elif c == '"':
            in_str = True
        elif c == ",":
            items.append(cur.strip()); cur = ""
        else:
            cur += c
        i += 1
    if cur.strip():
        items.append(cur.strip())
    return items


def parse_toml_simple(text: str) -> dict:
    sections: dict = {"": {}}
    cur = ""
    array_key = None
    array_buf: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if array_key is not None:
            array_buf.append(line)
            joined = " ".join(array_buf)
            if "]" in joined:
                inner = joined.split("]", 1)[0]
                if inner.startswith("["):
                    inner = inner[1:]
                sections[cur][array_key] = _parse_array_items(inner)
                array_key = None
                array_buf = []
            continue
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            cur = line[1:-1].strip()
            sections.setdefault(cur, {})
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if val.startswith("["):
            if val.endswith("]") and val.count("[") == val.count("]"):
                sections[cur][key] = _parse_array_items(val[1:-1])
            else:
                array_key = key
                array_buf = [val[1:]]
            continue
        if val.startswith('"') and val.endswith('"'):
            sections[cur][key] = val[1:-1]
        elif val.lower() in ("true", "false"):
            sections[cur][key] = val.lower() == "true"
        else:
            try:
                sections[cur][key] = int(val, 0)
            except ValueError:
                sections[cur][key] = val
    return sections


def resolve_cue_bin(cue: Path) -> Path:
    text = cue.read_text(encoding='utf-8', errors='replace')
    m = re.search(r'FILE\s+"([^"]+)"\s+BINARY', text, flags=re.I) or \
        re.search(r'FILE\s+(\S+)\s+BINARY', text, flags=re.I)
    if not m:
        raise SystemExit(f"no BINARY FILE entry in cue: {cue}")
    cand = Path(m.group(1))
    if not cand.is_absolute():
        cand = cue.parent / cand
    return cand


def user_bytes(path: Path) -> bytes:
    raw = path.read_bytes()
    if len(raw) % 2352 == 0 and len(raw) >= 2352:
        out = bytearray()
        for i in range(0, len(raw), 2352):
            out += raw[i + 24:i + 24 + 2048]
        return bytes(out)
    if len(raw) % 2048 == 0:
        return raw
    raise SystemExit(
        f"{path}: size {len(raw)} is neither a multiple of 2352 "
        "(raw disc image) nor 2048 (.iso)")


def _str_header(ub: bytes, off: int):
    if off + 32 > len(ub):
        return None
    st, typ, so, ss = struct.unpack_from('<HHHH', ub, off)
    if st != 0x0160 or typ != 0x8001:
        return None
    fn, _fs = struct.unpack_from('<II', ub, off + 8)
    w, h = struct.unpack_from('<HH', ub, off + 16)
    return so, ss, fn, w, h


def scan_runs(ub: bytes):
    """Group contiguous STR sectors into movie runs."""
    runs, cur = [], None
    for sec in range(len(ub) // 2048):
        h = _str_header(ub, sec * 2048)
        if h is None:
            if cur:
                runs.append(cur); cur = None
            continue
        so, ss, fn, w, hh = h
        if cur and so == 0 and fn == 1 and \
                not (cur['last_so'] == cur['last_ss'] - 1 and cur['last_fn'] == 0):
            runs.append(cur); cur = None
        if cur:
            exp_so = cur['last_so'] + 1
            exp_fn = cur['last_fn']
            if exp_so >= cur['last_ss']:
                exp_so, exp_fn = 0, exp_fn + 1
            if so != exp_so or fn != exp_fn or (w, hh) != (cur['w'], cur['h']):
                runs.append(cur); cur = None
        if cur is None:
            cur = dict(start=sec, w=w, h=hh, last_so=so, last_ss=ss,
                       last_fn=fn, frames=fn)
        else:
            cur['last_so'], cur['last_ss'], cur['last_fn'] = so, ss, fn
            cur['frames'] = max(cur['frames'], fn)
        cur['end'] = sec
    if cur:
        runs.append(cur)
    return runs


def main() -> int:
    _configure_stdio()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--disc", action="append", default=[],
                    help="disc image (.cue/.bin/.iso); repeatable. "
                         "Default: [game] discs from game.toml")
    ap.add_argument("--config", default="")
    ap.add_argument("--project-root", default="")
    ap.add_argument("--out-dir", default="")
    ap.add_argument("--force", action="store_true",
                    help="re-carve movies even if outputs exist")
    args = ap.parse_args()

    config_path = Path(args.config).expanduser() if args.config else None
    if args.project_root:
        project_root = Path(args.project_root).expanduser().resolve()
    elif config_path:
        project_root = config_path.parent.resolve()
    else:
        project_root = Path.cwd().resolve()
    if not config_path:
        cand = project_root / 'game.toml'
        if cand.is_file():
            config_path = cand

    sections = {}
    if config_path and config_path.is_file():
        sections = parse_toml_simple(config_path.read_text(encoding='utf-8'))
    sec = sections.get('ps1_assets') or {}
    if sec.get('enabled', True) is False:
        print("[ps1_assets] enabled=false in game.toml; skipping")
        print("RESULT_MANIFEST=")
        return 0
    out_dir = Path(args.out_dir).expanduser() if args.out_dir else \
        (project_root / str(sec.get('out_dir') or 'ps1_assets'))
    if not out_dir.is_absolute():
        out_dir = (project_root / out_dir).resolve()

    disc_paths = []
    for d in args.disc:
        p = Path(d).expanduser()
        if not p.is_absolute():
            p = (project_root / p).resolve()
        disc_paths.append(p)
    if not disc_paths:
        for d in (sections.get('game') or {}).get('discs') or []:
            p = project_root / str(d)
            disc_paths.append(p.resolve() if p.is_absolute() else p)
    if not disc_paths:
        print("error: no disc images (pass --disc or set [game] discs)",
              file=sys.stderr)
        return 1

    movies_dir = out_dir / 'movies'
    movies_dir.mkdir(parents=True, exist_ok=True)
    seen: dict[str, str] = {}
    rows = []
    for disc_no, disc_path in enumerate(disc_paths, 1):
        path = resolve_cue_bin(disc_path) if disc_path.suffix.lower() == '.cue' else disc_path
        if not path.is_file():
            print(f"warning: disc {disc_no} not found ({disc_path}); skipping",
                  file=sys.stderr)
            continue
        ub = user_bytes(path)
        runs = scan_runs(ub)
        print(f"disc {disc_no} ({path.name}): {len(runs)} STR runs")
        for idx, r in enumerate(runs):
            blob = ub[r['start'] * 2048:(r['end'] + 1) * 2048]
            digest = hashlib.sha1(blob).hexdigest()
            if digest in seen:
                print(f"  dup of {seen[digest]}: LBA {r['start']}..{r['end']} "
                      f"{r['w']}x{r['h']} {r['frames']}f")
                continue
            rel = f"d{disc_no}_movie_{idx:02d}_{r['w']}x{r['h']}.str"
            seen[digest] = rel
            dst = movies_dir / rel
            if args.force or not dst.is_file() or dst.stat().st_size != len(blob):
                dst.write_bytes(blob)
            rows.append((disc_no, r['start'], r['end'], rel))
            print(f"  {rel}: LBA {r['start']}..{r['end']}, "
                  f"{len(blob) / 1e6:.2f} MB, ~{r['frames']} frames")

    manifest_path = out_dir / 'manifest.txt'
    with open(manifest_path, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write("# disc<TAB>start_lba<TAB>end_lba<TAB>movie_file\n")
        for disc_no, start, end, rel in rows:
            fh.write(f"{disc_no}\t{start}\t{end}\t{rel}\n")
    print(f"wrote {manifest_path} ({len(rows)} unique movies)")
    print(f"RESULT_MANIFEST={manifest_path.resolve()}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

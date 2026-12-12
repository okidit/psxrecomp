#!/usr/bin/env python3
"""Extract higher-quality movies/images from an official Android APK of the
game and stage them for the runtime's asset-substitution layer.

Framework tool — title identity comes from ``game.toml`` ``[android_assets]``
(section keys: enabled, out_dir, cpk, marker, image_dirs, movies). Movies are
declared as ``"disc:start_lba:end_lba:file.usm"`` strings (disc 0 = extra with
no disc trigger, e.g. gallery-only cinematics). The APK is a plain zip holding
a CRIWARE CPK archive of USM movies (ITOC-only or TOC) plus loose PNG art.

Outputs (under out_dir, default ``android_assets/`` next to the project root):
  movies/<stem>.mjpeg.avi + <stem>.wav   (transcoded; needs ffmpeg, see below)
  movies/<stem>.usm                      (only with --no-transcode)
  images/<dir>/<png>                     (copied from the APK as-is)
  manifest.txt                           ("disc<TAB>start<TAB>end<TAB>file"
                                          per movie; the runtime reads this)

Transcoding needs ffmpeg. Resolution order: --ffmpeg, $PSX_FFMPEG_EXE,
ffmpeg on PATH, shared cache, then a static build downloaded into the shared
cache (same pattern as the portable clang toolchain). Set
PSX_FFMPEG_NO_DOWNLOAD=1 to forbid the download.

Stdlib only, plus the ffmpeg subprocess. Prints RESULT_MANIFEST=<path> last.
"""

from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(errors="replace")
            except Exception:
                pass


# --------------------------------------------------------------------------
# Minimal TOML reader (same dialect as prepare_disc.py / psxrecomp_cli.py:
# [section] tables, string/bool/int scalars, multi-line string arrays).
# --------------------------------------------------------------------------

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


# --------------------------------------------------------------------------
# CRI @UTF tables + CPK archive reader (TOC and ITOC forms)
# --------------------------------------------------------------------------

_UTF_FMT = {0: '>B', 1: '>b', 2: '>H', 3: '>h', 4: '>I', 5: '>i',
            6: '>Q', 7: '>q', 8: '>f'}


def _unmask(b: bytes) -> bytes:
    out, m = bytearray(len(b)), 0x655F
    for i, x in enumerate(b):
        out[i] = x ^ (m & 0xFF)
        m = (m * 0x4115) & 0xFFFF
    return bytes(out)


class Utf:
    """One CRI @UTF table. Rows are dicts keyed by column name."""

    def __init__(self, d: bytes):
        if d[:4] != b'@UTF':
            d = _unmask(d)
        if d[:4] != b'@UTF':
            raise ValueError(f"not an @UTF table: {d[:8]!r}")
        self.d = d
        (self.ver, self.rows_off, self.str_off, self.data_off,
         self.name_off, self.ncols, self.row_width, self.nrows) = \
            struct.unpack_from('>HHIIIHHI', d, 8)
        self.str_base = 8 + self.str_off
        self.data_base = 8 + self.data_off
        self.cols = []
        p = 32
        for _ in range(self.ncols):
            flag = d[p]
            name = self.s(struct.unpack_from('>I', d, p + 1)[0])
            p += 5
            ty, st = flag & 0x0F, flag & 0xF0
            const = None
            if st == 0x30:
                const, n = self.val(ty, p); p += n
            self.cols.append((name, ty, st, const))

    def s(self, off: int) -> str:
        a = self.str_base + off
        return self.d[a:self.d.index(b'\0', a)].decode('utf-8', 'replace')

    def val(self, ty: int, p: int):
        if ty in _UTF_FMT:
            return struct.unpack_from(_UTF_FMT[ty], self.d, p)[0], struct.calcsize(_UTF_FMT[ty])
        if ty == 0x0A:
            return self.s(struct.unpack_from('>I', self.d, p)[0]), 4
        if ty == 0x0B:
            o, n = struct.unpack_from('>II', self.d, p)
            return self.d[self.data_base + o:self.data_base + o + n], 8
        raise ValueError(f"@UTF column type {ty:#x} at {p}")

    def rows(self):
        out = []
        base = 8 + self.rows_off
        for i in range(self.nrows):
            p, row = base + i * self.row_width, {}
            for name, ty, st, const in self.cols:
                if st == 0x30:
                    row[name] = const
                elif st == 0x50:
                    row[name], n = self.val(ty, p); p += n
                else:
                    row[name] = None
            out.append(row)
        return out


def _frame_utf(d: bytes, off: int) -> Utf:
    """Parse the @UTF table of a TOC/ITOC frame at `off` (16-byte header)."""
    size = struct.unpack_from('<I', d, off + 8)[0]
    return Utf(d[off + 16:off + 16 + size])


def read_cpk(data: bytes):
    """Return [(name_or_None, offset, stored_size, extract_size), ...]."""
    if data[:4] != b'CPK ':
        raise SystemExit("not a CPK archive (bad signature)")
    info_size = struct.unpack_from('<I', data, 8)[0]
    info = Utf(data[16:16 + info_size]).rows()[0]

    def present(key):
        v = info.get(key)
        return v if isinstance(v, int) and 0 < v < 0xFFFFFFFFFFFFFFFF else None

    toc_off, content_off = present('TocOffset'), present('ContentOffset')
    align = info.get('Align') or 1
    entries = []
    if toc_off:
        toc = _frame_utf(data, toc_off)
        base = min(x for x in (toc_off, content_off) if x) if content_off else toc_off
        for r in toc.rows():
            nm = (r['DirName'] + '/' if r.get('DirName') else '') + r['FileName']
            entries.append((nm, base + r['FileOffset'], r['FileSize'],
                            r.get('ExtractSize') or r['FileSize']))
        return entries
    itoc_off = present('ItocOffset')
    if itoc_off and content_off:
        itoc = _frame_utf(data, itoc_off)
        sizes, csizes, ids = {}, {}, []
        for col in ('DataL', 'DataH'):
            raw = next((r.get(col) for r in itoc.rows() if r.get(col)), None)
            if not raw:
                continue
            nested = Utf(raw)
            for row in nested.rows():
                i = row.get('ID')
                if i is None:
                    continue
                ids.append(i)
                sizes[i] = row.get('FileSize') or 0
                if row.get('ExtractSize') is not None:
                    csizes[i] = row['ExtractSize']
        off = content_off
        seen = set()
        for i in ids:
            if i in seen:
                continue
            seen.add(i)
            stored = sizes.get(i, 0)
            entries.append((None, off, stored, csizes.get(i, stored)))
            off += stored
            if align > 1 and stored % align:
                off += align - (stored % align)
        return entries
    raise SystemExit("CPK has neither TOC nor ITOC table")


# --------------------------------------------------------------------------
# USM (Sofdec2) demux: CRID header + @SFV video / @SFA audio chunks
# --------------------------------------------------------------------------

def usm_headers(data: bytes):
    """(filename, fps) from the CRID/@SFV stream-header @UTF tables."""
    filename, fps = "", 30.0
    off = 0
    for _ in range(8):
        if off + 8 > len(data):
            break
        sig = data[off:off + 4].decode('latin1')
        size = struct.unpack_from('>I', data, off + 4)[0]
        pay = data[off + 8:off + 8 + size]
        ctype = struct.unpack_from('>H', pay, 6)[0] if len(pay) >= 8 else 0
        try:
            tbl = Utf(pay[24:24 + size]) if sig == 'CRID' else (
                Utf(pay[24:24 + size]) if (sig == '@SFV' and ctype == 1) else None)
        except Exception:
            tbl = None
        if tbl:
            rows = tbl.rows()
            if sig == 'CRID' and rows and rows[0].get('filename'):
                filename = str(rows[0]['filename'])
            if sig == '@SFV' and ctype == 1 and rows:
                n, dn = rows[0].get('framerate_n'), rows[0].get('framerate_d')
                if n and dn:
                    fps = n / dn
        off += 8 + size
    if not filename:
        m = re.search(rb'[A-Za-z0-9_\-]{3,80}\.usm', data[:8192])
        filename = m.group().decode() if m else ""
    return filename, fps


def usm_demux(data: bytes):
    """Split @SFV (video elementary) and @SFA (audio elementary) payloads.

    Subheader type (+6): 1=stream header (skip), 2=marker chunk (skip),
    3=data chunk prefixed by an @UTF chunk-index table (skip table),
    0=data (keep body).

    Audio needs care: each @SFA data chunk body is a run of 18-byte ADX
    frames padded to the chunk boundary, so naive concatenation destroys
    frame alignment (and the per-chunk end flags stop ffmpeg after ~1 s).
    Rebuild a proper ADX stream: per-chunk trim to a multiple of 18
    (first chunk carries the 44-byte header) behind a reconstructed
    288-byte header with the (c)CRI copyright mark at offset 282, which
    is what ffmpeg's ADX demuxer validates."""
    video = bytearray()
    audio_chunks = []
    off = 0
    while off + 8 <= len(data):
        sig = data[off:off + 4].decode('latin1')
        size = struct.unpack_from('>I', data, off + 4)[0]
        if size > len(data) - off:
            break
        if sig in ('@SFV', '@SFA'):
            pay = data[off + 8:off + 8 + size]
            ctype = struct.unpack_from('>H', pay, 6)[0] if len(pay) >= 8 else 0
            body = pay[24:]
            if sig == '@SFV':
                if ctype == 0:
                    video += body
                elif ctype == 3 and body[:4] == b'@UTF':
                    skip = 8 + struct.unpack_from('>I', body, 4)[0]
                    video += body[skip:]
            elif ctype == 0:
                audio_chunks.append(body)
        off += 8 + size
    audio = b''
    if audio_chunks:
        first = audio_chunks[0]
        if len(first) >= 44 and first[:2] == b'\x80\x00':
            hdr = bytearray(288)
            hdr[:44] = first[:44]
            hdr[282:288] = b'(c)CRI'
            frames = bytearray()
            for i, body in enumerate(audio_chunks):
                fr = body[44:] if i == 0 else body
                frames += fr[:(len(fr) // 18) * 18]
            audio = bytes(hdr) + bytes(frames)
        else:
            audio = b''.join(audio_chunks)
    return bytes(video), audio


# --------------------------------------------------------------------------
# ffmpeg resolution (PATH -> env -> shared cache -> static download)
# --------------------------------------------------------------------------

_FFMPEG_ASSETS = {
    ('linux', 'x86_64'): ('ffmpeg-master-latest-linux64-gpl.tar.xz', 'tar'),
    ('linux', 'aarch64'): ('ffmpeg-master-latest-linuxarm64-gpl.tar.xz', 'tar'),
    ('win32', 'x86_64'): ('ffmpeg-master-latest-win64-gpl.zip', 'zip'),
    ('win32', 'amd64'): ('ffmpeg-master-latest-win64-gpl.zip', 'zip'),
    ('darwin', 'arm64'): ('ffmpeg-master-latest-macosarm64-gpl.tar.xz', 'tar'),
    ('darwin', 'x86_64'): ('ffmpeg-master-latest-macosx64-gpl.tar.xz', 'tar'),
}


def _ffmpeg_cache_roots():
    roots = []
    for var in ('PSX_FFMPEG_CACHE', 'RETCOMM_TOOLCHAIN_CACHE'):
        v = (os.environ.get(var) or '').strip()
        if v:
            roots.append(Path(v).expanduser())
    data_home = os.environ.get('XDG_DATA_HOME') or str(Path.home() / '.local' / 'share')
    roots.append(Path(data_home) / 'retcomm' / 'toolchains')
    home = Path.home()
    roots.append(home / '.local' / 'share' / 'retcomm' / 'toolchains')
    out, seen = [], set()
    for r in roots:
        if str(r) not in seen:
            seen.add(str(r)); out.append(r)
    return out


def _ffmpeg_in(root: Path):
    for cand in (root / 'bin' / 'ffmpeg.exe', root / 'bin' / 'ffmpeg'):
        if cand.is_file():
            return cand
    return None


def find_ffmpeg(explicit: str = ""):
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return p
        raise SystemExit(f"--ffmpeg given but not a file: {explicit}")
    env = (os.environ.get('PSX_FFMPEG_EXE') or '').strip()
    if env and Path(env).is_file():
        return Path(env)
    w = shutil.which('ffmpeg')
    if w:
        return Path(w)
    for root in _ffmpeg_cache_roots():
        for cand in (root / 'ffmpeg' / 'latest', root / 'ffmpeg'):
            got = _ffmpeg_in(cand)
            if got:
                return got
    return None


def ensure_ffmpeg(explicit: str = ""):
    got = find_ffmpeg(explicit)
    if got:
        return got
    if (os.environ.get('PSX_FFMPEG_NO_DOWNLOAD') or '').strip() in ('1', 'true', 'yes'):
        raise SystemExit(
            "ffmpeg not found and download disabled (PSX_FFMPEG_NO_DOWNLOAD). "
            "Install ffmpeg or pass --ffmpeg <path>, or use --no-transcode.")
    key = (sys.platform, platform.machine().lower())
    asset = _FFMPEG_ASSETS.get(key)
    if not asset:
        raise SystemExit(
            f"ffmpeg not found and no static build known for {key}; "
            "install ffmpeg or pass --ffmpeg <path>, or use --no-transcode.")
    fname, kind = asset
    url = f"https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/{fname}"
    dest_root = _ffmpeg_cache_roots()[0] / 'ffmpeg' / 'latest'
    print(f"ffmpeg not found; downloading static build\n  {url}\n  -> {dest_root}")
    dest_root.mkdir(parents=True, exist_ok=True)
    tmp = dest_root / fname
    req = urllib.request.Request(url, headers={'User-Agent': 'psxrecomp-android-assets'})
    with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, 'wb') as fh:
        shutil.copyfileobj(resp, fh)
    bin_dir = dest_root / 'bin'
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe_name = 'ffmpeg.exe' if sys.platform == 'win32' else 'ffmpeg'
    if kind == 'zip':
        with zipfile.ZipFile(tmp) as z:
            for name in z.namelist():
                if name.endswith('/' + exe_name) or name == exe_name:
                    (bin_dir / exe_name).write_bytes(z.read(name)); break
    else:
        with tarfile.open(tmp) as t:
            for m in t.getmembers():
                if m.name.endswith('/' + exe_name) or m.name == exe_name:
                    src = t.extractfile(m)
                    if src:
                        (bin_dir / exe_name).write_bytes(src.read()); break
    out = bin_dir / exe_name
    if not out.is_file():
        raise SystemExit(f"ffmpeg download did not contain {exe_name}: {url}")
    out.chmod(0o755)
    print(f"ffmpeg ready: {out}")
    return out


# --------------------------------------------------------------------------
# Main extraction
# --------------------------------------------------------------------------

def load_android_config(project_root: Path, config_path: Path | None):
    cfg = dict(enabled=True, out_dir='android_assets', cpk='assets/movieData.cpk',
               marker='lib/arm64-v8a/libMyGame.so',
               image_dirs=['assets/cg', 'assets/face'], movies=[])
    if config_path and config_path.is_file():
        secs = parse_toml_simple(config_path.read_text(encoding='utf-8'))
        sec = secs.get('android_assets') or {}
        for k in ('enabled', 'out_dir', 'cpk', 'marker', 'image_dirs', 'movies'):
            if k in sec:
                cfg[k] = sec[k]
    cfg['out_dir'] = Path(str(cfg['out_dir'])).expanduser()
    if not cfg['out_dir'].is_absolute():
        cfg['out_dir'] = (project_root / cfg['out_dir']).resolve()
    movies = []
    for raw in cfg.get('movies') or []:
        m = re.match(r'\s*(\d+):(\d+):(\d+):(.+?)\s*$', str(raw))
        if not m:
            raise SystemExit(f"bad [android_assets] movies entry: {raw!r} "
                             "(want \"disc:start_lba:end_lba:file.usm\")")
        disc, start, end, name = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)
        if disc == 0 and (start or end):
            raise SystemExit(f"extra movie (disc 0) must use 0:0: {raw!r}")
        if disc > 0 and not (0 < start < end):
            raise SystemExit(f"mapped movie needs 0 < start < end: {raw!r}")
        if not name.lower().endswith('.usm'):
            raise SystemExit(f"movie entry must name a .usm file: {raw!r}")
        movies.append(dict(disc=disc, start=start, end=end, name=name))
    keys = [(m['disc'], m['start']) for m in movies if m['disc'] > 0]
    if len(keys) != len(set(keys)):
        raise SystemExit("[android_assets] duplicate (disc,start) movie mapping")
    cfg['movies'] = movies
    return cfg


def transcode_movie(ffmpeg: Path, usm: bytes, stem: str, movies_dir: Path, force: bool):
    avi = movies_dir / f'{stem}.mjpeg.avi'
    wav = movies_dir / f'{stem}.wav'
    _name, fps = usm_headers(usm)
    video, audio = usm_demux(usm)
    if not video:
        raise SystemExit(f"{stem}: USM demux produced no video stream")
    have_avi = avi.is_file() and avi.stat().st_size > 1024
    if have_avi and not force and (wav.is_file() or len(audio) <= 65536):
        print(f"  skip (exists): {avi.name}")
        return avi.name, wav.is_file()
    with tempfile.TemporaryDirectory(prefix='psx-and-') as td:
        vp = Path(td) / 'v.m1v'; vp.write_bytes(video)
        cmd = [str(ffmpeg), '-v', 'error', '-r', f'{fps:.4f}', '-i', str(vp),
               '-c:v', 'mjpeg', '-q:v', '3', '-pix_fmt', 'yuvj420p', '-y', str(avi)]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0 or not avi.is_file():
            raise SystemExit(f"{stem}: ffmpeg video transcode failed:\n{r.stderr[-500:]}")
        have_wav = False
        if len(audio) > 65536:
            ap = Path(td) / 'a.adx'; ap.write_bytes(audio)
            r = subprocess.run([str(ffmpeg), '-v', 'error', '-i', str(ap),
                                '-c:a', 'pcm_s16le', '-y', str(wav)],
                               capture_output=True, text=True)
            have_wav = r.returncode == 0 and wav.is_file() and wav.stat().st_size > 1024
            if not have_wav:
                wav.unlink(missing_ok=True)
                print(f"  aviso: {stem}: sin audio utilizable ({r.stderr[-160:].strip()})")
    print(f"  ok: {avi.name}" + (" + wav" if have_wav else " (sin audio)"))
    return avi.name, have_wav


def main() -> int:
    _configure_stdio()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("apk", nargs="?", default="", help="path to the Android .apk")
    ap.add_argument("--config", default="", help="game.toml (reads [android_assets])")
    ap.add_argument("--project-root", default="")
    ap.add_argument("--out-dir", default="", help="override [android_assets] out_dir")
    ap.add_argument("--ffmpeg", default="", help="path to ffmpeg binary")
    ap.add_argument("--no-transcode", action="store_true",
                    help="copy .usm movies as-is (no ffmpeg needed)")
    ap.add_argument("--skip-check", action="store_true",
                    help="do not require the expected APK marker entry")
    ap.add_argument("--force", action="store_true", help="re-transcode existing movies")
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

    cfg = load_android_config(project_root, config_path)
    if not cfg.get('enabled', True):
        print("[android_assets] enabled=false in game.toml; skipping")
        print("RESULT_MANIFEST=")
        return 0
    if args.out_dir:
        cfg['out_dir'] = Path(args.out_dir).expanduser().resolve()

    if not args.apk:
        print("error: APK path required (pass the .apk file)", file=sys.stderr)
        return 1
    apk_path = Path(args.apk).expanduser().resolve()
    if not apk_path.is_file():
        print(f"error: APK not found: {apk_path}", file=sys.stderr)
        return 1
    try:
        zf = zipfile.ZipFile(apk_path)
    except zipfile.BadZipFile:
        print(f"error: not a zip/APK file: {apk_path}", file=sys.stderr)
        return 1
    names = set(zf.namelist())
    cpk_name = str(cfg['cpk'])
    if cpk_name not in names:
        print(f"error: {apk_path.name} has no {cpk_name}; not the expected game APK",
              file=sys.stderr)
        return 1
    marker = str(cfg.get('marker') or '')
    if marker and marker not in names and not args.skip_check:
        print(f"error: {apk_path.name} lacks expected marker {marker!r}; "
              "wrong APK? (pass --skip-check to force)", file=sys.stderr)
        return 1

    out_dir: Path = cfg['out_dir']
    movies_dir = out_dir / 'movies'
    images_dir = out_dir / 'images'
    movies_dir.mkdir(parents=True, exist_ok=True)

    ffmpeg = None if args.no_transcode else ensure_ffmpeg(args.ffmpeg)

    # --- movies from the CPK -------------------------------------------------
    cpk_data = zf.read(cpk_name)
    entries = read_cpk(cpk_data)
    print(f"CPK {cpk_name}: {len(entries)} entries")
    by_name = {}
    for idx, (nm, off, stored, extract) in enumerate(entries):
        blob = cpk_data[off:off + stored]
        if stored != extract or blob[:8] == b'CRILAYLA':
            raise SystemExit(
                f"CPK entry {idx} ({nm or 'unnamed'}) is CRILAYLA-compressed; "
                "this extractor only handles stored (uncompressed) entries")
        internal, _fps = usm_headers(blob)
        stem_src = internal or nm or f"movie_{idx:03d}.usm"
        stem = Path(stem_src).stem
        if stem in by_name:
            raise SystemExit(f"duplicate movie name in CPK: {stem_src}")
        by_name[stem] = blob
    print(f"movies in CPK: {len(by_name)}")

    manifest_rows = []
    mapped_names = set()
    for m in cfg['movies']:
        stem = Path(m['name']).stem
        blob = by_name.get(stem)
        if blob is None:
            avail = ", ".join(sorted(by_name)[:12])
            raise SystemExit(
                f"[android_assets] mapped movie {m['name']} not in APK "
                f"(available: {avail}, ...)")
        mapped_names.add(stem)
        if args.no_transcode:
            rel = f"{stem}.usm"
            dst = movies_dir / rel
            if args.force or not dst.is_file():
                dst.write_bytes(blob)
        else:
            assert ffmpeg is not None
            rel, _wav = transcode_movie(ffmpeg, blob, stem, movies_dir, args.force)
        manifest_rows.append((m['disc'], m['start'], m['end'], rel))
        print(f"mapped disc{m['disc']} LBA {m['start']}..{m['end']} -> {rel}")
    for stem, blob in sorted(by_name.items()):
        if stem in mapped_names:
            continue
        if args.no_transcode:
            rel = f"{stem}.usm"
            dst = movies_dir / rel
            if args.force or not dst.is_file():
                dst.write_bytes(blob)
        else:
            assert ffmpeg is not None
            rel, _wav = transcode_movie(ffmpeg, blob, stem, movies_dir, args.force)
        manifest_rows.append((0, 0, 0, rel))
        print(f"extra (no disc trigger): {rel}")

    # --- loose images ---------------------------------------------------------
    n_img = 0
    for d in cfg.get('image_dirs') or []:
        prefix = str(d).rstrip('/') + '/'
        for name in names:
            if name.startswith(prefix) and name.lower().endswith(('.png', '.jpg', '.jpeg', '.webp')):
                dst = images_dir / Path(prefix).name / Path(name).relative_to(prefix)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if args.force or not dst.is_file():
                    dst.write_bytes(zf.read(name))
                n_img += 1
    print(f"images copied: {n_img}")

    manifest_path = out_dir / 'manifest.txt'
    with open(manifest_path, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write("# disc<TAB>start_lba<TAB>end_lba<TAB>movie_file (disc 0 = extra)\n")
        for disc, start, end, rel in manifest_rows:
            fh.write(f"{disc}\t{start}\t{end}\t{rel}\n")
    print(f"wrote {manifest_path}")
    print(f"RESULT_MANIFEST={manifest_path.resolve()}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

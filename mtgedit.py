#!/usr/bin/env python3
"""mtgedit - turn a raw top-down Magic: The Gathering recording into a finished video.

Needs only Python 3 and ffmpeg/ffprobe. You describe the game in a small notes
file (see example.notes). The script finds the dead time on its own, keeps the
active parts, and adds corner tags, the turn banner, card pop-ups, intro/outro/
promo clips and music.

  mtgedit.py game.notes                        full render  -> game.mp4
  mtgedit.py game.notes --plan-only            only write game.plan.txt (what is kept)
  mtgedit.py game.notes --preview              quick 720p render -> game.preview.mp4
  mtgedit.py game.notes --preview --limit 120  preview of the first 2 min of gameplay
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

RATE = 4                 # activity samples per second
OUT_FPS = 30
MIN_BURST = 1.0          # ignore movement shorter than this (seconds)
MAX_SEGS_PER_RENDER = 50 # ffmpeg rejects select expressions with more than 100 terms
PAD = 0.5                # extra footage around every kept part (seconds)
CORNERS = ('tl', 'tr', 'bl', 'br')
DEFAULT_COLORS = {'tl': '#f5e17a', 'tr': '#9db8ef', 'bl': '#a6e3a1', 'br': '#f29b9b'}
IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.webp', '.bmp'}


def die(msg):
    sys.exit(f'mtgedit: {msg}')


def parse_time(s, where):
    try:
        v = 0.0
        for p in s.strip().split(':'):
            v = v * 60 + float(p)
        return v
    except ValueError:
        die(f'{where}: "{s}" is not a time (write 12:34, 1:02:03 or seconds)')


def fmt(t):
    t = max(0.0, t)
    h, m, s = int(t // 3600), int(t % 3600 // 60), t % 60
    return f'{h}:{m:02d}:{s:04.1f}' if h else f'{m}:{s:04.1f}'


EARLY_DEFAULT = 600.0                    # early game: first 10 minutes after start
MIN_SPACE = 2.0                          # seconds between two kept parts, at least
POPUP_KINDS = ('land', 'spell', 'trigger', 'activated')
STAMPS = {'trigger': '#c92a2a', 'activated': '#1c64c9'}    # stamp box colours


def popup_seconds(n, kind):
    return {'land': n.land_seconds, 'spell': n.spell_seconds, 'trigger': n.trigger_seconds,
            'activated': n.activated_seconds}[kind]


def even(x):
    return int(x) // 2 * 2


def crop_filter(w, h, n):
    """Zoom crop for a w x h picture, placed according to crop_x/crop_y."""
    cw, ch = even(w / n.zoom), even(h / n.zoom)
    return f'crop={cw}:{ch}:{round((w - cw) * n.crop_x)}:{round((h - ch) * n.crop_y)}'


# ---------------------------------------------------------------- notes file

@dataclass
class Notes:
    path: Path
    video: Path = None
    font: Path = None
    start: float = None
    end: float = None
    rotate: float = 0.0
    zoom: float = 1.0
    crop_x: float = 0.5      # where the zoomed crop sits: 0 = left edge, 0.5 = centre, 1 = right edge
    crop_y: float = 0.5      # 0 = top edge, 0.5 = centre, 1 = bottom edge
    keep_ratio: float = 0.32
    early_game: float = None     # raw time where the early turns end (default: start + 10 minutes)
    early_keep: float = 0.85     # share of the early game that is kept
    snap: float = 2.0            # move each cut up to this many seconds to a calm moment (0 = off)
    crossfade: float = 0.4       # fade between kept parts in seconds (0 = hard cuts)
    min_gap: float = 6.0
    min_segment: float = 5.0
    land_seconds: float = 3.0
    spell_seconds: float = 5.0
    trigger_seconds: float = 5.0
    activated_seconds: float = 5.0
    card_height: float = 0.62
    turn_label: str = 'Turn'
    trigger_label: str = 'Trigger'
    activated_label: str = 'Activated'
    music: Path = None
    music_volume: float = 1.0
    table_audio: float = None
    players: dict = field(default_factory=dict)   # corner -> (name, commander, colour)
    intro: list = field(default_factory=list)     # (file, seconds or None)
    outro: list = field(default_factory=list)
    promos: list = field(default_factory=list)    # (raw time, file, seconds or None)
    turns: list = field(default_factory=list)     # (number, raw time)
    popups: list = field(default_factory=list)    # (raw time, 'land'|'spell'|'trigger'|'activated', card)
    keeps: list = field(default_factory=list)     # (from, to)
    skips: list = field(default_factory=list)


def split_seconds(rest):
    """'some file.png 4' -> ('some file.png', 4.0); 'file.png' -> ('file.png', None)"""
    toks = rest.rsplit(None, 1)
    if len(toks) == 2:
        try:
            return toks[0], float(toks[1])
        except ValueError:
            pass
    return rest, None


def load_notes(path):
    n = Notes(path=path.resolve())
    base = n.path.parent

    def file(p, where):
        q = Path(p).expanduser()
        q = q if q.is_absolute() else base / q
        if not q.exists():
            die(f'{where}: file not found: {q}')
        return q

    numbers = {'rotate', 'zoom', 'crop_x', 'crop_y', 'keep_ratio', 'early_keep', 'snap', 'crossfade', 'min_gap', 'min_segment', 'land_seconds',
               'spell_seconds', 'trigger_seconds', 'activated_seconds', 'card_height', 'music_volume', 'table_audio'}
    auto_turn = 0
    for no, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        line = re.sub(r'(^|\s)#(\s.*)?$', '', line).strip()     # '# comment', but not '#a6e3a1'
        if not line:
            continue
        where = f'{path.name} line {no}'
        key, rest = (line.split(None, 1) + [''])[:2]
        key, rest = key.lower(), rest.strip()
        if key == 'video':
            n.video = file(rest, where)
        elif key == 'font':
            n.font = file(rest, where)
        elif key in ('start', 'end', 'early_game'):
            setattr(n, key, parse_time(rest, where))
        elif key in numbers:
            try:
                setattr(n, key, float(rest))
            except ValueError:
                die(f'{where}: "{rest}" is not a number')
        elif key in ('turn_label', 'trigger_label', 'activated_label'):
            setattr(n, key, rest)
        elif key == 'player':
            corner, _, desc = rest.partition(' ')
            corner = corner.lower()
            if corner not in CORNERS:
                die(f'{where}: corner must be one of {", ".join(CORNERS)}')
            bits = [b.strip() for b in desc.split('|')] + ['', '']
            n.players[corner] = (bits[0], bits[1], bits[2] or DEFAULT_COLORS[corner])
        elif key in ('intro', 'outro'):
            f, sec = split_seconds(rest)
            getattr(n, key).append((file(f, where), sec))
        elif key == 'promo':
            t, _, r2 = rest.partition(' ')
            f, sec = split_seconds(r2.strip())
            n.promos.append((parse_time(t, where), file(f, where), sec))
        elif key == 'music':
            f, vol = split_seconds(rest)
            n.music = file(f, where)
            if vol is not None:
                n.music_volume = vol
        elif key == 'turn':
            toks = rest.split()
            if len(toks) == 1:
                auto_turn += 1
            elif len(toks) == 2 and toks[0].isdigit():
                auto_turn = int(toks[0])
            else:
                die(f'{where}: write "turn 8:05" or "turn 3 14:30"')
            n.turns.append((auto_turn, parse_time(toks[-1], where)))
        elif key in POPUP_KINDS:
            t, _, card = rest.partition(' ')
            if not card.strip():
                die(f'{where}: card name missing')
            n.popups.append((parse_time(t, where), key, card.strip()))
        elif key in ('keep', 'skip'):
            a, sep, b = rest.partition('-')
            if not sep:
                die(f'{where}: write "{key} 30:00-30:40"')
            getattr(n, key + 's').append((parse_time(a, where), parse_time(b, where)))
        else:
            die(f'{where}: unknown keyword "{key}"')
    if not n.video:
        die(f'{path.name}: the "video" line is missing')
    if n.zoom < 1:
        die(f'{path.name}: zoom must be 1 or more')
    for key in ('crop_x', 'crop_y', 'keep_ratio', 'early_keep'):
        if not 0 <= getattr(n, key) <= 1:
            die(f'{path.name}: {key} must be between 0 and 1')
    n.turns.sort(key=lambda x: x[1])
    n.popups.sort(key=lambda x: x[0])                   # same time: keep the notes order
    queued, free = [], float('-inf')
    for t, kind, card in n.popups:                      # one pop-up at a time: overlaps wait their turn
        if t < free:
            print(f'  note: {kind} "{card}" at {fmt(t)} overlaps the previous pop-up, '
                  f'shown at {fmt(free)} instead')
            t = free
        queued.append((t, kind, card))
        free = t + popup_seconds(n, kind)
    n.popups = queued
    n.promos.sort(key=lambda x: x[0])
    return n


# ---------------------------------------------------------------- ffmpeg helpers

def probe(path):
    r = subprocess.run(['ffprobe', '-v', 'error', '-print_format', 'json', '-show_format',
                        '-show_streams', str(path)], capture_output=True, text=True)
    if r.returncode:
        die(f'cannot read {path}: {r.stderr.strip()}')
    j = json.loads(r.stdout)
    v = next((s for s in j['streams'] if s['codec_type'] == 'video'), None)
    return {'w': v and v['width'], 'h': v and v['height'],
            'dur': float(j['format'].get('duration') or 0),
            'size': int(j['format'].get('size') or 0),
            'audio': any(s['codec_type'] == 'audio' for s in j['streams'])}


def ffmpeg(args, what):
    print(f'  {what} ...', flush=True)
    r = subprocess.run(['ffmpeg', '-hide_banner', '-v', 'error', '-stats', '-y', *map(str, args)])
    if r.returncode:
        die(f'ffmpeg failed while {what}')


def quoted(p):
    s = str(p)
    if "'" in s:
        die(f'path contains an apostrophe, please rename: {s}')
    return f"'{s}'"


def find_font(n):
    if n.font:
        return n.font
    try:
        f = subprocess.run(['fc-match', '-f', '%{file}', 'sans:bold'],
                           capture_output=True, text=True).stdout.strip()
        if f and Path(f).exists():
            return Path(f)
    except FileNotFoundError:
        pass
    die('no font found; add a line "font /path/to/font.ttf" to the notes')


def encoders(cpu, preview):
    have = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'],
                          capture_output=True, text=True).stdout
    nv = not cpu and 'hevc_nvenc' in have
    if preview:
        e = (['-c:v', 'h264_nvenc', '-preset', 'p2', '-rc', 'vbr', '-cq', '27', '-b:v', '0'] if nv
             else ['-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '27'])
        return e, e
    # 10 bit avoids banding on the plain mats and in fades; adaptive quantisation keeps card detail
    aq = ['-spatial-aq', '1', '-temporal-aq', '1', '-rc-lookahead', '32']
    ten = ['-pix_fmt', 'p010le', '-profile:v', 'main10']
    inter = (['-c:v', 'hevc_nvenc', '-preset', 'p5', '-tune', 'hq', '-rc', 'vbr', '-cq', '12', '-b:v', '0',
              *aq, *ten] if nv
             else ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '10'])
    final = (['-c:v', 'hevc_nvenc', '-preset', 'p7', '-tune', 'hq', '-multipass', 'fullres', '-rc', 'vbr',
              '-cq', '18', '-b:v', '0', *aq, *ten, '-tag:v', 'hvc1'] if nv
             else ['-c:v', 'libx265', '-preset', 'slow', '-crf', '18', '-pix_fmt', 'yuv420p10le',
                   '-tag:v', 'hvc1'])
    return inter, final


# ---------------------------------------------------------------- 1. analyse

def analyze(n, info, cache_dir, gpu):
    """Average frame-to-frame change of the table, RATE times per second (cached)."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    offset = '' if (n.crop_x, n.crop_y) == (0.5, 0.5) else f'-x{n.crop_x:g}-y{n.crop_y:g}'
    key = re.sub(r'[^\w.-]', '_', f'{n.video.name}-{info["size"]}-z{n.zoom:g}{offset}')
    cache = cache_dir / f'{key}.activity.json'
    if cache.exists():
        return json.loads(cache.read_text())
    tmp = cache_dir / f'{key}.tmp.txt'
    tail = (f'{crop_filter(512, 288, n)},scale=128:72:flags=area,format=gray,'
            f'tblend=all_mode=difference,signalstats,'
            f'metadata=print:key=lavfi.signalstats.YAVG:file={quoted(tmp)}')
    tries = []
    if gpu:
        tries.append((['-hwaccel', 'cuda', '-hwaccel_output_format', 'cuda'],
                      f'fps={RATE},scale_cuda=512:288:format=nv12,hwdownload,format=nv12,' + tail))
    tries.append(([], f'fps={RATE},scale=512:288:flags=area,' + tail))
    print(f'Analysing table movement in {n.video.name} (only needed once) ...', flush=True)
    for pre, vf in tries:
        tmp.unlink(missing_ok=True)
        r = subprocess.run(['ffmpeg', '-hide_banner', '-v', 'error', '-stats', '-y', *pre,
                            '-i', str(n.video), '-an', '-vf', vf, '-f', 'null', '-'])
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size:
            break
        print('  GPU analysis did not work, trying on the CPU ...', flush=True)
    else:
        die('analysis failed')
    vals, t = [0.0] * (int(info['dur'] * RATE) + 2), None
    for line in tmp.read_text().splitlines():
        if line.startswith('frame:'):
            m = re.search(r'pts_time:(\S+)', line)
            t = float(m.group(1)) if m else None
        elif line.startswith('lavfi.signalstats.YAVG=') and t is not None:
            i = int(round(t * RATE))
            if 0 <= i < len(vals):
                vals[i] = float(line.split('=', 1)[1])
    tmp.unlink()
    cache.write_text(json.dumps(vals))
    return vals


# ---------------------------------------------------------------- 2. plan

def runs(mask):
    out, i, n = [], 0, len(mask)
    while i < n:
        if mask[i]:
            j = i
            while j < n and mask[j]:
                j += 1
            out.append([i, j])
            i = j
        else:
            i += 1
    return out


def plan(n, act, dur):
    N = len(act)
    s0, s1 = n.start or 0.0, min(n.end or dur, dur)
    if s1 <= s0:
        die('"end" must be after "start"')
    idx = lambda t: max(0, min(N, int(round(t * RATE))))
    k = 2 * RATE                                        # 2 s moving average
    pre = [0.0]
    for v in act:
        pre.append(pre[-1] + v)
    sm = [(pre[min(N, i + k // 2 + 1)] - pre[max(0, i - k // 2)]) /
          (min(N, i + k // 2 + 1) - max(0, i - k // 2)) for i in range(N)]

    forced, blocked = [False] * N, [True] * N
    for i in range(idx(s0), idx(s1)):
        blocked[i] = False

    def mark(arr, a, b, val=True):
        for i in range(idx(a), idx(b)):
            arr[i] = val
    for t, kind, _ in n.popups:
        mark(forced, t - 2, t + popup_seconds(n, kind) + 2)
    for _, t in n.turns:
        mark(forced, t - 1, t + 4)
    for a, b in n.keeps:
        mark(forced, a, b)
    for a, b in n.skips:
        mark(blocked, a, b)
    forced = [f and not b for f, b in zip(forced, blocked)]
    gap, seg, burst, pad = (int(x * RATE) for x in (n.min_gap, n.min_segment, MIN_BURST, PAD))
    calm = [sum(act[max(0, i - 2):i + 3]) / len(act[max(0, i - 2):i + 3]) for i in range(N)]

    early = n.early_game if n.early_game is not None else s0 + EARLY_DEFAULT
    e = max(idx(s0), min(idx(s1), idx(early)))         # early turns are short and quiet: own keep share

    def build(thr, thr_early):
        mask = [False] * N
        for a, b in runs([sm[i] > (thr_early if i < e else thr) and not blocked[i] for i in range(N)]):
            if b - a >= burst:
                mask[a:b] = [True] * (b - a)
        mask = [m or f for m, f in zip(mask, forced)]
        merged = []
        for r in runs(mask):
            if merged and r[0] - merged[-1][1] < gap:
                merged[-1][1] = r[1]
            else:
                merged.append(r)
        mask = [False] * N
        for a, b in merged:
            if b - a >= seg or any(forced[a:b]):
                a, b = max(0, a - pad), min(N, b + pad)
                mask[a:b] = [True] * (b - a)
        return snap_cuts(n, runs([m and not bl for m, bl in zip(mask, blocked)]), calm, forced, blocked)

    def kept(segs, a, b):
        return sum(max(0, min(y, b) - max(x, a)) for x, y in segs)

    def fit(make, a, b, ratio):
        target = ratio * (b - a)
        lo, hi = min(sm), max(sm) + 1
        for _ in range(30):
            mid = (lo + hi) / 2
            if kept(make(mid), a, b) > target:
                lo = mid
            else:
                hi = mid
        return min((lo, hi), key=lambda t: abs(kept(make(t), a, b) - target))

    top = max(sm) + 1
    thr_early = fit(lambda t: build(top, t), idx(s0), e, n.early_keep) if e > idx(s0) else top
    thr = fit(lambda t: build(t, thr_early), e, idx(s1), n.keep_ratio) if e < idx(s1) else top
    segs = build(thr, thr_early)
    segs = [(a / RATE, b / RATE) for a, b in segs]
    for t, kind, card in n.popups:                      # every pop-up must be shown without a cut
        e = t + popup_seconds(n, kind)
        if not any(a <= t and e <= b for a, b in segs):
            print(f'  warning: {kind} "{card}" at {fmt(t)} is cut: it runs past start/end or into a skip range')
    return segs


def snap_cuts(n, segs, calm, forced, blocked):
    """Move every cut to the calmest moment within n.snap seconds, so cuts don't land mid-movement.
    Forced parts (pop-ups, turns, keeps) stay inside, and parts never get closer than MIN_SPACE."""
    N, reach = len(calm), int(n.snap * RATE)
    if not reach:
        return segs
    space = int(max(MIN_SPACE, n.crossfade + 1) * RATE)

    def best(lo, hi, orig):
        cands = [i for i in range(lo, hi + 1) if 0 <= i < N]
        return min(cands, key=lambda i: (round(calm[i], 3), abs(i - orig))) if cands else orig

    out = []
    for k, (a, b) in enumerate(segs):
        f = [i for i in range(a, b) if forced[i]]
        prev_end = out[-1][1] if out else 0
        next_start = segs[k + 1][0] if k + 1 < len(segs) else N
        lo = max(a - reach, prev_end + space)
        while lo < a and any(blocked[lo:a]):            # don't grow into a skip range or past start
            lo += 1
        na = best(lo, min(a + reach, f[0] if f else b - 1), a)
        hi = min(b + reach, next_start - space)
        while hi > b and any(blocked[b:hi]):
            hi -= 1
        nb = best(max(b - reach, (f[-1] + 1) if f else na + 1, na + 1), hi, b)
        out.append([na, max(nb, na + 1)])
    return out


def to_local(segs, t):
    """raw time -> edit time within these segments (times in a cut gap go to the next segment)"""
    acc = 0.0
    for a, b in segs:
        if t < a:
            return acc
        if t <= b:
            return acc + t - a
        acc += b - a
    return acc


def build_timeline(n, segs, info):
    """List of parts in playback order: ('image'|'video'|'game', ...) with durations."""
    items, cur, pending = [], [], list(n.promos)
    for a, b in segs:
        while pending and pending[0][0] < a:            # promo goes in at the next cut
            if cur:
                items.append(['game', cur])
                cur = []
            items.append(['promo', pending.pop(0)])
        cur.append((a, b))
        if len(cur) >= MAX_SEGS_PER_RENDER:              # ffmpeg's select expression is limited
            items.append(['game', cur])
            cur = []
    if cur:
        items.append(['game', cur])
    items += [['promo', p] for p in pending]

    def clip(f, sec, default):
        if f.suffix.lower() in IMAGE_EXT:
            return {'kind': 'image', 'file': f, 'dur': sec or default, 'audio': False}
        p = probe(f)
        return {'kind': 'video', 'file': f, 'dur': min(sec, p['dur']) if sec else p['dur'],
                'audio': p['audio']}

    parts = [dict(clip(f, s, 4.0), label=f'intro {f.name}') for f, s in n.intro]
    prev_end = float('-inf')
    for kind, x in items:
        if kind == 'promo':
            parts.append(dict(clip(x[1], x[2], 10.0), label=f'promo {x[1].name}'))
            continue
        lo, hi = prev_end, x[-1][1]
        prev_end = hi
        pops = []
        for t, k, card in n.popups:
            if lo < t <= hi:
                pops.append((to_local(x, t), popup_seconds(n, k), card, k, t))
        starts = [(to_local(x, t) if t > x[0][0] else 0.0, num) for num, t in n.turns if t <= hi]
        dur = sum(b - a for a, b in x)
        turns = []                                       # (from, to, number)
        for i, (s, num) in enumerate(starts):
            e = starts[i + 1][0] if i + 1 < len(starts) else dur
            if e > s:
                turns.append((s, e, num))
        parts.append({'kind': 'game', 'segs': x, 'dur': dur, 'pops': pops, 'turns': turns,
                      'audio': info['audio'], 'label': f'game {fmt(x[0][0])}-{fmt(x[-1][1])}'})
    parts += [dict(clip(f, s, 10.0), label=f'outro {f.name}') for f, s in n.outro]
    return parts


def write_plan(n, parts, segs, info, path):
    s0, s1 = n.start or 0.0, min(n.end or info['dur'], info['dur'])
    kept = sum(b - a for a, b in segs)
    total = sum(p['dur'] for p in parts)
    L = [f'Plan for {n.path.name}   video {n.video.name} ({fmt(info["dur"])})',
         f'game {fmt(s0)}-{fmt(s1)}: keeping {fmt(kept)} of {fmt(s1 - s0)} '
         f'({kept / (s1 - s0):.0%}) in {len(segs)} parts; finished video {fmt(total)}', '']
    t = 0.0
    for p in parts:
        L.append(f'{fmt(t):>9}  {p["label"]}  ({fmt(p["dur"])})')
        if p['kind'] == 'game':
            e = t
            for a, b in p['segs']:
                L.append(f'{fmt(e):>15}  raw {fmt(a)} - {fmt(b)}  ({b - a:4.1f}s)')
                e += b - a
            for s, _, num in p['turns']:
                L.append(f'{fmt(t + s):>15}  banner: {n.turn_label} {num}')
            for s, d, card, k, raw in p['pops']:
                L.append(f'{fmt(t + s):>15}  pop-up {k} "{card}" for {d:g}s (raw {fmt(raw)})')
        t += p['dur']
    path.write_text('\n'.join(L) + '\n')
    print('\n'.join(L[:2]))
    print(f'  full plan: {path}')


# ---------------------------------------------------------------- 3. render

def card_image(card, n, cards_dir):
    p = Path(card).expanduser()
    if p.suffix.lower() in IMAGE_EXT:
        p = p if p.is_absolute() else n.path.parent / p
        if not p.exists():
            die(f'card image not found: {p}')
        return p
    cards_dir.mkdir(parents=True, exist_ok=True)
    f = cards_dir / (re.sub(r'[^\w-]+', '_', card.lower()).strip('_') + '.png')
    if f.exists():
        return f
    url = 'https://api.scryfall.com/cards/named?' + urllib.parse.urlencode(
        {'fuzzy': card, 'format': 'image', 'version': 'png'})
    req = urllib.request.Request(url, headers={'User-Agent': 'mtgedit/1.0', 'Accept': 'image/png'})
    try:
        data = urllib.request.urlopen(req, timeout=30).read()
    except urllib.error.HTTPError as e:
        die(f'Scryfall could not find the card "{card}" (HTTP {e.code}). '
            f'Fix the name in the notes or give an image file instead.')
    except urllib.error.URLError as e:
        die(f'could not reach Scryfall for "{card}": {e.reason}')
    if not data.startswith(b'\x89PNG'):
        die(f'Scryfall returned no image for "{card}"')
    f.write_bytes(data)
    print(f'  card image: {card}')
    time.sleep(0.12)                                     # Scryfall asks for <10 requests/s
    return f


def render_game(n, info, part, out, size, enc, work, font, cards_dir, gpu):
    W, H = size
    segs = part['segs']
    s0 = max(0.0, segs[0][0] - 1.0)
    sel = '+'.join(f'between(t,{a - s0:.3f},{b - s0:.3f})' for a, b in segs)
    texts = work / 'text'
    texts.mkdir(exist_ok=True)

    def textfile(s):
        f = texts / f'{len(list(texts.iterdir()))}.txt'
        f.write_text(s)                                   # no trailing newline on purpose
        return quoted(f)

    fs1, fs2, bb = round(H * 0.024), round(H * 0.016), max(2, round(H * 0.006))
    h1, h2 = fs1 + 2 * bb, fs2 + 2 * bb
    dt = f'drawtext=fontfile={quoted(font)}:fontcolor=black:box=1:boxborderw={bb}'
    # every kept part as its own branch; a part runs `cf` frames into the gap after it, and those
    # frames fade into the next part, so the timeline of the edit stays exactly the same
    fr, k = OUT_FPS, len(segs)
    cf = round(n.crossfade * fr) if k > 1 else 0
    fa = [round((a - s0) * fr) for a, _ in segs]
    fb = [round((b - s0) * fr) for _, b in segs]
    ends = [fb[i] + (cf if i < k - 1 else 0) for i in range(k)]
    pre = []
    if cf:
        pre.append(f'[0:v]fps={fr},format=yuv420p,split={k}' + ''.join(f'[p{i}]' for i in range(k)))
        pre += [f'[p{i}]trim=start={fa[i] / fr:.4f}:end={ends[i] / fr:.4f},setpts=PTS-STARTPTS[q{i}]'
                for i in range(k)]
        cur, off = 'q0', 0
        for i in range(1, k):
            off += fb[i - 1] - fa[i - 1]
            pre.append(f'[{cur}][q{i}]xfade=transition=fade:duration={cf / fr:.4f}:offset={off / fr:.4f}[x{i}]')
            cur = f'x{i}'
        v = f'[{cur}]null'
    else:
        v = f"[0:v]fps={fr},select='{sel}',setpts=N/{fr}/TB"
    if n.rotate:
        v += f',rotate={n.rotate}*PI/180:fillcolor=black'
    v += f',{crop_filter(info["w"], info["h"], n)},scale={W}:{H}:flags=lanczos,setsar=1'
    for corner, (name, commander, colour) in n.players.items():
        x = f'w-tw-{bb}' if corner[1] == 'r' else str(bb)
        if corner[0] == 't':
            y1, y2 = bb, h1 + bb
        else:
            y2 = H - h2 + bb
            y1 = y2 - h1 if commander else H - h1 + bb
        v += f",{dt}:textfile={textfile(name)}:fontsize={fs1}:boxcolor={colour}@0.95:x={x}:y={y1}"
        if commander:
            v += (f",{dt}:textfile={textfile(commander)}:fontsize={fs2}"
                  f":boxcolor=white@0.85:x={x}:y={y2}")
    for a, b, num in part['turns']:
        v += (f",{dt}:textfile={textfile(f'{n.turn_label} {num}')}:fontsize={fs1}"
              f":boxcolor=white@0.95:x=(w-tw)/2:y={bb}:enable='between(t,{a:.3f},{b:.3f})'")
    graph = pre + [v + '[g0]']
    last, imgs = 'g0', []
    ph = even(H * n.card_height)
    fs3 = round(ph * 0.12)
    for k, (s, d, card, kind, _) in enumerate(part['pops'], 1):
        imgs += ['-i', card_image(card, n, cards_dir)]
        if kind not in STAMPS:
            graph.append(f'[{k}:v]scale=-2:{ph},format=rgba[c{k}]')
        else:                                           # "Trigger"/"Activated" stamp rising at 45 degrees
            label, colour = getattr(n, f'{kind}_label'), STAMPS[kind]
            graph.append(f'[{k}:v]scale=-2:{ph},format=rgba[card{k}]')
            graph.append(f'color=c=black@0:s={ph}x{ph}:r=1:d=1,format=rgba,'
                         f'drawtext=fontfile={quoted(font)}:textfile={textfile(label)}'
                         f':fontsize={fs3}:fontcolor=white:box=1:boxcolor={colour}@0.92'
                         f':boxborderw={round(fs3 * 0.3)}:x=(w-tw)/2:y=(h-th)/2,'
                         f'rotate=-PI/4:c=black@0[stamp{k}]')
            graph.append(f'[card{k}][stamp{k}]overlay=x=(main_w-overlay_w)/2'
                         f':y=(main_h-overlay_h)/2:format=rgb[c{k}]')
        graph.append(f"[{last}][c{k}]overlay=x=(main_w-overlay_w)/2:y=(main_h-overlay_h)/2"
                     f":enable='between(t,{s:.3f},{s + d:.3f})'[g{k}]")
        last = f'g{k}'
    graph.append(f'[{last}]format=yuv420p[vout]')
    if info['audio'] and cf:
        graph.append(f'[0:a]aresample=48000,asplit={k}' + ''.join(f'[r{i}]' for i in range(k)))
        graph += [f'[r{i}]atrim=start={fa[i] / fr:.4f}:end={ends[i] / fr:.4f},asetpts=PTS-STARTPTS[u{i}]'
                  for i in range(k)]
        cur = 'u0'
        for i in range(1, k):
            graph.append(f'[{cur}][u{i}]acrossfade=d={cf / fr:.4f}[y{i}]')
            cur = f'y{i}'
        graph.append(f'[{cur}]anull[aout]')
    elif info['audio']:
        graph.append(f"[0:a]aselect='{sel}',asetpts=N/SR/TB,aresample=48000[aout]")
    else:
        graph.append(f'anullsrc=r=48000:cl=stereo:d={part["dur"]:.3f}[aout]')
    script = work / f'{out.stem}.filter'
    script.write_text(';\n'.join(graph))
    hw = ['-hwaccel', 'cuda'] if gpu else []
    ffmpeg(['-ss', f'{s0:.3f}', '-to', f'{segs[-1][1] + 1.0 + n.crossfade:.3f}', *hw, '-i', n.video, *imgs,
            '-/filter_complex', script, '-map', '[vout]', '-map', '[aout]', *enc,
            '-c:a', 'aac', '-b:a', '192k', out], f'rendering {part["label"]}')
    part['file'], part['kind_rendered'] = out, True
    part['dur'] = probe(out)['dur']


def assemble(n, parts, out, size, enc, gpu):
    W, H = size
    table_vol = n.table_audio if n.table_audio is not None else (0.0 if n.music else 1.0)
    inputs, graph, labels, total, promo_times = [], [], '', 0.0, []
    afmt = 'aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo'
    for i, p in enumerate(parts):
        d = p['dur']
        if p['kind'] == 'image':
            inputs += ['-loop', '1', '-framerate', OUT_FPS, '-t', f'{d:.3f}', '-i', p['file']]
        else:
            inputs += (['-hwaccel', 'cuda'] if gpu else []) + ['-t', f'{d:.3f}', '-i', p['file']]
        graph.append(f'[{i}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,'
                     f'pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps={OUT_FPS},'
                     f'format=yuv420p[v{i}]')
        vol = table_vol if p['kind'] == 'game' else 1.0
        if p['audio'] and vol > 0:
            graph.append(f'[{i}:a]aresample=48000,{afmt},volume={vol},apad,atrim=duration={d:.3f}[a{i}]')
            if p['kind'] == 'video':
                promo_times.append((total, total + d))
        else:
            graph.append(f'anullsrc=r=48000:cl=stereo:d={d:.3f},{afmt}[a{i}]')
        labels += f'[v{i}][a{i}]'
        total += d
    mix = '[ac]'
    graph.append(f'{labels}concat=n={len(parts)}:v=1:a=1[vout][ac]')
    if n.music:
        m = len(parts)
        inputs += ['-stream_loop', '-1', '-i', n.music]
        duck = ''.join(f",volume=0.15:enable='between(t,{a:.3f},{b:.3f})'" for a, b in promo_times)
        graph.append(f'[{m}:a]aresample=48000,{afmt},volume={n.music_volume}{duck},'
                     f'atrim=duration={total:.3f},afade=t=in:d=1,'
                     f'afade=t=out:st={max(0.0, total - 3):.3f}:d=3[mu]')
        graph.append('[ac][mu]amix=inputs=2:duration=first:normalize=0[aout]')
        mix = '[aout]'
    script = out.parent / f'.{out.stem}.assemble.filter'
    script.write_text(';\n'.join(graph))
    try:
        ffmpeg([*inputs, '-/filter_complex', script, '-map', '[vout]', '-map', mix, *enc,
                '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', out],
               f'putting together {len(parts)} parts -> {out.name}')
    finally:
        script.unlink(missing_ok=True)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('notes', type=Path, help='notes file describing the game')
    ap.add_argument('-o', '--output', type=Path, help='output video (default: next to the notes file)')
    ap.add_argument('--plan-only', action='store_true', help='only write the plan, do not render')
    ap.add_argument('--preview', action='store_true', help='fast 1280x720 render for checking')
    ap.add_argument('--limit', type=float, metavar='SEC', help='only use the first SEC seconds of gameplay')
    ap.add_argument('--cpu', action='store_true', help='do not use the NVIDIA GPU')
    ap.add_argument('--keep-work', action='store_true', help='keep the intermediate files')
    args = ap.parse_args()

    n = load_notes(args.notes)
    info = probe(n.video)
    if not info['w']:
        die(f'{n.video} has no video stream')
    for t, kind, card in n.popups:
        if not 0 <= t <= info['dur']:
            die(f'{kind} "{card}" at {fmt(t)} is after the end of the video ({fmt(info["dur"])})')
    if n.start is None:
        print('  note: no "start" line, so shuffling/mulligans at the beginning may be kept')
    gpu = not args.cpu and shutil.which('nvidia-smi') is not None
    base = n.path.parent
    act = analyze(n, info, base / '.mtgedit-cache', gpu)
    segs = plan(n, act, info['dur'])
    if args.limit:
        cut, acc = [], 0.0
        for a, b in segs:
            if acc >= args.limit:
                break
            cut.append((a, min(b, a + args.limit - acc)))
            acc += cut[-1][1] - a
        segs = cut
    suffix = '.preview.mp4' if args.preview else '.mp4'
    out = (args.output or n.path.with_suffix(suffix)).resolve()
    parts = build_timeline(n, segs, info)
    write_plan(n, parts, segs, info, out.with_suffix('.plan.txt'))
    if args.plan_only:
        return

    size = (1280, 720) if args.preview else (even(min(info['w'], 3840)), even(min(info['h'], 2160)))
    inter, final = encoders(args.cpu, args.preview)
    font = find_font(n)
    work = base / '.mtgedit-work' / out.stem
    work.mkdir(parents=True, exist_ok=True)
    start = time.time()
    try:
        games = [p for p in parts if p['kind'] == 'game']
        for i, p in enumerate(games, 1):
            render_game(n, info, p, work / f'game{i}.mkv', size, inter, work, font,
                        base / 'cards', gpu)
        assemble(n, parts, out, size, final, gpu)
    finally:
        if not args.keep_work:
            shutil.rmtree(work, ignore_errors=True)
    print(f'Done in {fmt(time.time() - start)}: {out} ({fmt(probe(out)["dur"])})')


if __name__ == '__main__':
    main()

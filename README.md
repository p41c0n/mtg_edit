# mtgedit

Turns a raw top-down recording of a Magic: The Gathering (Commander) game into a
finished video. The script measures how much is happening on the table, keeps the
active parts, and cuts out the dead time. It also adds:

- player name and commander tags in the four corners
- a "Turn N" banner
- card pop-ups for played lands and spells, and for triggered effects and
  activated abilities (with a diagonal "Trigger" or "Activated" stamp), with the card images taken from [Scryfall](https://scryfall.com)
- intro, promo and outro clips, and background music

You describe each game in a small text file, the *notes file*. Everything else is
automatic.

## Requirements

- Python 3.8 or newer (standard library only, nothing to install)
- `ffmpeg` and `ffprobe` with `drawtext` support (libfreetype)
- `fc-match` (fontconfig) to find a font, or a `font` line in the notes file
- Internet access the first time a card is used, for the Scryfall image
- Optional: an NVIDIA GPU for faster decoding and NVENC encoding. Use `--cpu` without one.

## Quick start

```bash
cp example.notes spiel24.notes      # one notes file per game
# edit spiel24.notes: video file, start/end, players, turns, cards ...

./mtgedit.py spiel24.notes --plan-only              # shows what would be kept → spiel24.plan.txt
./mtgedit.py spiel24.notes --preview --limit 120    # quick 720p check of the first 2 minutes
./mtgedit.py spiel24.notes                          # final 4K 10-bit HEVC → spiel24.mp4
```

The first run on a video analyses the table movement, which takes about 7 minutes
per hour of footage. The result is cached in `.mtgedit-cache/`, so later runs on
the same video start right away.

### Options

| Option | Effect |
|---|---|
| `--plan-only` | Only write `<notes>.plan.txt`: every kept part, banner and pop-up with its time in the finished video |
| `--preview` | Fast 1280×720 render, saved as `<notes>.preview.mp4` |
| `--limit SEC` | Only use the first `SEC` seconds of gameplay (handy with `--preview`) |
| `-o FILE` | Output file (default: next to the notes file) |
| `--cpu` | Don't use the NVIDIA GPU |
| `--keep-work` | Keep the intermediate files in `.mtgedit-work/` |

## The notes file

One setting or event per line. Times are positions in the **raw** video, written as
`12:34`, `1:02:03` or plain seconds. Lines starting with `# ` are comments.
Relative paths are resolved from the notes file's folder. `example.notes` is a
complete, commented example.

```
video   IMG_0151.MOV
start   7:45                 # first moment of the game (skips shuffling and mulligans)
end     64:50                # last moment to show

player  tl  Maurice | Lathril, Blade of the Elves     # corners: tl tr bl br
player  tr  Martin  | Kykar, Wind's Fury | #9db8ef     # optional tag colour

intro   assets/starthand_bruno.png 4    # image + seconds, or a video
promo   26:00 assets/podcast.mp4        # inserted at the first cut after 26:00
outro   assets/outro.png 15
music   assets/music.mp3 0.8            # optional volume; table sound is then muted

turn    7:45                 # counts up by itself ...
turn    3 14:30              # ... or set the number
spell   9:40  Mana Vault     # 5 s pop-up
land    8:42  Glacial Fortress            # 3 s pop-up
trigger 12:05 Rhystic Study               # 5 s pop-up with a red 45° "Trigger" stamp
activated 12:40 Gilded Lotus              # 5 s pop-up with a blue 45° "Activated" stamp
spell   10:26 cards/custom.png            # your own image instead of Scryfall

keep    30:00-30:40          # always keep this part
skip    41:00-42:30          # always remove this part
```

Card names are looked up on Scryfall with fuzzy matching, so small typos are fine.
Downloaded images are kept in `cards/`. Pop-ups are never cut. If two of them
overlap, the later one waits until the earlier one has ended. If you have no `turn` lines, no turn banner
is shown.

### Settings

| Setting | Default | Meaning |
|---|---|---|
| `rotate` | `0` | Straighten the camera, in degrees (positive = clockwise) |
| `zoom` | `1` | Zoom in to hide the table edges (e.g. `1.03`) |
| `crop_x`, `crop_y` | `0.5` | Where the zoomed picture sits: 0 = left/top, 0.5 = centre, 1 = right/bottom |
| `keep_ratio` | `0.32` | Share of the game that is kept (after the early game) |
| `early_game` | `start` + 10:00 | Raw time where the early turns end, e.g. `13:00` |
| `early_keep` | `0.85` | Share of the early game that is kept. The first turns are short and quiet, so they get their own share |
| `min_gap` | `6` | Pauses shorter than this (seconds) are not cut |
| `min_segment` | `5` | Active moments shorter than this (seconds) are dropped |
| `snap` | `2` | Move each cut up to this many seconds to the calmest moment nearby (`0` = off) |
| `crossfade` | `0.4` | Fade between kept parts in seconds (`0` = hard cuts) |
| `land_seconds`, `spell_seconds`, `trigger_seconds`, `activated_seconds` | `3`, `5`, `5`, `5` | Pop-up durations |
| `trigger_label` | `Trigger` | Text of the diagonal stamp on trigger pop-ups |
| `activated_label` | `Activated` | Text of the diagonal stamp on activated-ability pop-ups |
| `card_height` | `0.62` | Pop-up height as a share of the picture height |
| `turn_label` | `Turn` | Banner text, e.g. `Zug` |
| `table_audio` | `1`, or `0` with music | Volume of the table sound |
| `music_volume` | `1` | Volume of the music (can also be given on the `music` line) |
| `font` | from `fc-match` | Font file for tags and banner |

## How the cutting works

1. **Analyse:** ffmpeg compares consecutive frames four times per second and
   measures how much changes on the table.
2. **Plan:** the busiest stretches are kept until `keep_ratio` of the game between
   `early_game` and `end` is reached. The early game (by default the first 10 minutes)
   is cut much less, so that `early_keep` of it is kept. Pauses shorter than `min_gap` are bridged, short
   blips are dropped, and every noted turn, card pop-up (including triggers and activations) and `keep` range is always
   kept. Gameplay plays at normal speed. Dead time is cut, not sped up.
   Every cut is then moved (by up to `snap` seconds) to the calmest moment nearby, so
   cuts don't land in the middle of a hand movement.
3. **Render:** the kept parts are cut and joined with short crossfades, straightened and cropped, the overlays are
   drawn, and long games are rendered in chunks. Then the intro, game, promo and
   outro are joined and the music is mixed in.

The defaults match hand-edited Board Wipe Berlin episodes. Kept parts are mostly
5–22 s long, and 26–32% of the game is kept.

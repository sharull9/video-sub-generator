# Subtitle Workbench brand

![Subtitle Workbench](logo.svg)

## The mark

A screen holding two subtitle lines over a timeline. The grey line is the
spoken-language transcript and the yellow line is its translation. This is how
the app draws both lines on the review screen. The yellow playhead on the
timeline shows how far a job has come. Together they show what the app does:
turn speech into timed subtitles, then translate them.

| File | Use |
| --- | --- |
| `mark.svg` | App icon, favicon, avatar. Square, 64 × 64 grid. |
| `logo.svg` | Mark plus name, on dark backgrounds. |
| `logo-on-light.svg` | Mark plus name, on light backgrounds. |
| `app.ico` | Windows executable and installer icon (16–256 px). |
| `mark-256.png` | Places that take only bitmaps. |

The wordmark is outlined, so the logos look the same without the font installed.
To change the mark, edit `MARK` in `build_brand.py` and run
`python brand/build_brand.py` from the repository root. Copy `mark.svg` to
`web/assets/` if it changed.

## Colour

| Name | Hex | Role |
| --- | --- | --- |
| Graphite | `#1c1d21` | Icon tile, window and navigation background |
| Sheet | `#232428` | Content surface |
| Ink | `#ededef` | Text, screen outline in the mark |
| Muted | `#a3a4ab` | Secondary text, source subtitle line |
| Track | `#40414a` | Timeline track, strong dividers |
| Cue yellow | `#f2c94c` | Translation, playhead, the one primary action |
| Cue ink | `#1d1704` | Text on cue yellow |

Use cue yellow sparingly: on any screen, it marks the translated line or the next
step and nothing else. Never set body text in it on light backgrounds; it fails
contrast there.

## Type

Segoe UI Variable, the Windows 11 system face: **Display Semibold** for the
wordmark and headings, **Text** for interface copy, **Small** for captions.
Segoe UI is the fallback. Write in sentence case.

## Don'ts

- Don't recolour the subtitle lines. Grey is the source and yellow is the translation.
- Don't place the mark on a busy image or on a background close to graphite
  without the tile.
- Don't stretch the lockup, or set the name in another face next to the mark.
- Keep clear space of at least a quarter of the mark's width on every side.

# 🔥 Telnet Fireplace

A cozy fireplace for your terminal – dial in via telnet and watch a fire crackle.

```
telnet fireplace.awsm.de
```

![Telnet Fireplace](docs/preview.gif)

The nerdy version of the classic fireplace video: a small, dependency-free Python
server that renders an animated fire with ANSI colors and streams it to any telnet
client.

## Features

- **Realistic flames** – several independent flame sources on the logs that grow,
  shrink, merge and die out; flames pulse and pinch off their tips like real buoyant
  diffusion flames
- **Charred logs** with glowing cracks and an ember bed in the middle
- **Rising sparks** every now and then
- **Firebrick back wall**, lit by the fire and reacting to its intensity
- **Retro look** – a fixed palette of at most 32 xterm-256 colors, all gradients
  built with ordered (Bayer) dithering, half-block characters for double vertical
  resolution
- **Adapts to the window size** (telnet NAWS), also while running
- **Bandwidth-friendly** – only changed characters are sent each frame
- **No dependencies** – Python standard library only

## Run locally

Requires Python 3.10+.

```bash
python3 fireplace.py                 # play directly in your terminal
python3 fireplace.py --serve 2323    # start the telnet server
telnet localhost 2323                # …and dial in from a second terminal
```

Press `q` (or Ctrl-C) to leave.

> macOS no longer ships a telnet client: `brew install telnet`

## Run with Docker

```bash
docker compose up -d --build
telnet localhost 2424
```

Or deploy it as a stack in Portainer using the *Repository* build method and this
repo's `docker-compose.yml`.

## Configuration

| Environment variable    | Default | Description                                   |
|-------------------------|---------|-----------------------------------------------|
| `FIREPLACE_PORT`        | `2323`  | Port used by `--serve` when no port is given  |
| `FIREPLACE_MAX_CLIENTS` | `10`    | Max. simultaneous viewers                     |
| `FIREPLACE_MAX_MINUTES` | `180`   | Session length before the fire burns down (`0` = forever) |

Fine-tuning lives at the top of `fireplace.py`, e.g. `FPS`, `FIRE_RAMP`
(the flame palette), `WALL_GAIN` (brightness of the back wall).

## Terminal tips

- Use a dark background and a font with good block characters.
- Any terminal with 256-color support works (macOS Terminal, iTerm2, Windows
  Terminal, most Linux terminals).
- Bigger window = more fire.

## How it works

- Each flame is a source with its own strength, height and a pulse cycle of about
  1–2 Hz. Around the crest of the pulse the flame necks and the tip detaches as a
  short-lived flamelet – modelled after the periodic vortex shedding that makes real
  flames flicker.
- The flame body is shaped by smooth value noise that scrolls upwards (domain
  warping sideways), so no shape lasts longer than a moment.
- Heat is mapped to a 17-color fire ramp; between two ramp colors the pixel is chosen
  with a 4×4 Bayer matrix.
- The back wall's light is derived from the fire's total heat and centroid each frame.

- The server runs one shared fire per terminal size. Every viewer with the same
  window size watches the same fire, so additional viewers cost almost no CPU.
  Slow connections skip frames and get resynchronised with a full frame.
- Connections that never answer the telnet negotiation (port scanners) or stop
  reading for 10 seconds are dropped.

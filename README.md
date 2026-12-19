# virtual-mon

A virtual monitor for GNOME/Mutter, built for UU Remote (uuyc) remote capture.
It exposes a high-resolution virtual display (`Meta-0`) that UU Remote captures
and streams to a controller — with multi-resolution modes (2560x1440 default,
4K available) and steady 60 Hz rendering.

Tested on Ubuntu 26.04, Mutter 50.1, PipeWire 1.6.2, GStreamer 1.28.2,
uuyc 4.50, Intel Iris Xe (Alder Lake-P).

## Features

- **Virtual monitor over D-Bus** — Mutter's `org.gnome.Mutter.ScreenCast`
  `RecordVirtual`; no compositor patches, no extra daemons.
- **Multi-resolution** — default modes 2560x1440 (preferred), 3840x2160,
  1920x1080, 1280x720, all @60 Hz. UU Remote / GNOME display settings can
  switch among them at runtime (verified live 4K → 1080p on Mutter 50.1).
- **Integer scaling only by default** — fractional scales corrupt the
  rendered screen on mutter 50.1 virtual monitors (reproduced 2026-12-19),
  so modes come up at mutter's default integer scale. The default 2560x1440
  mode gives the same logical desktop area as 4K@1.5 with half the
  capture/encode load. Request a scale explicitly with `WxH@SCALE` (see
  Usage) if your stack tolerates it.
- **No local consumer** — UU Remote's own capture keeps the monitor rendered;
  attaching anything locally actively degrades it (see Performance).
- **Self-healing** — if the session is closed externally (e.g. UU Remote's
  display-restore wiping the layout), the script recreates it automatically
  (10 retries, 2 s backoff).
- **Stable by pinning** — run with a single mode (`--modes 2560x1440`) to
  expose exactly one resolution: mutter then rejects client-side resolution
  switches, which are the corruption trigger (see Troubleshooting). Change
  resolution deliberately by restarting the script with a new mode.
- **Cursor metadata mode** (`cursor-mode=2`, default) — UU Remote draws the
  cursor itself; cheaper than mutter-side compositing.

## Requirements

- Mutter with the `modes` property on `RecordVirtual` (verified on 50.1).
- `python3` + `python3-dbus` + PyGObject (`gi.repository.GLib`;
  `gi.repository.Gst` only for the experimental `--keep-alive`).
- For uuyc: uuyc installed and running. Hardware H.264 encoding needs a VAAPI
  driver — Intel: `sudo apt install intel-media-va-driver` (see Performance).

## Usage

```bash
./virtual-mon.py                     # default: 1440p / 4K / 1080p / 720p @ 60 Hz
./virtual-mon.py 2560 1440           # single mode, fps defaults to 60
./virtual-mon.py 3840 2160 60        # single mode with explicit fps
./virtual-mon.py --modes 3840x2160,1920x1080
./virtual-mon.py --cursor-mode 1     # embedded cursor instead of metadata
./virtual-mon.py --keep-alive        # experimental local consumer (see below)
./virtual-mon.py --quiet             # no keep-alive heartbeats
./virtual-mon.py --help              # print the full docstring
```

| argument | meaning |
|---|---|
| `w h [fps]` (positional) | single virtual monitor mode; `fps` defaults to 60 |
| `--modes WxH[@SCALE],...` | comma-separated mode list; each entry `WxH` or `WxH@SCALE` (SCALE sets that mode's preferred scale; no built-in default); **first entry = preferred/default**; `fps` applies to all; takes precedence over positional args |
| `--no-modes` | don't pass `modes` to `RecordVirtual` (legacy behavior — the monitor then only appears once a consumer negotiates a format; do not use with uuyc) |
| `--cursor-mode N` | `0`=hidden, `1`=embedded, `2`=metadata (default `2`) |
| `--keep-alive` | also consume the stream locally (off by default — harmful, see Performance) |
| `--quiet` | suppress heartbeats |

**Default scaling:** none — modes come up at mutter's default (integer)
scale; virtual monitors have no physical size, so mutter's heuristic picks
1.0 anyway. Fractional scales are deliberately avoided: on mutter 50.1 they
corrupt the rendered screen of this virtual-monitor setup (reproduced
2026-12-19: 4K@1.5 corrupted soon after being applied; integer scales stayed
stable). The default mode list starts at 2560x1440 — the same logical desktop
area as 4K@1.5 (2560x1440) at half the capture/encode pixel load. If you want
a scale anyway, pass `WxH@SCALE` (e.g. `--modes 3840x2160@1,1920x1080` for
1:1 pixels); mutter applies it as the mode's `preferred-scale` when the
layout is computed.

The script prints the exposed modes, the session's stream path, and the
virtual monitor's connector/mode so you can identify it in UU Remote.
Workflow:

1. Run the script and leave it running.
2. In UU Remote, pick the virtual monitor (e.g. `Meta-0`) as the screen to
   capture.
3. Switch resolution from the UU Remote client or GNOME display settings —
   the monitor exposes exactly the modes you gave it.

Stop with `Ctrl-C` (SIGINT/SIGTERM) — the script tears the pipe down, stops
the session, and the virtual monitor disappears.

### uuyc service notes

- The uuyc daemon is a **system** service: restart it with
  `sudo systemctl restart uuyc.service`. `uuyc.socket` is only its control
  socket (`/run/uuyc-control.sock`) — restarting the socket does *not* restart
  the daemon. The daemon is also socket-activated: any connection to the
  control socket starts it.

## How it works

Mutter's screen-cast API (`org.gnome.Mutter.ScreenCast`):

1. `CreateSession` → `RecordVirtual(opts)` → `Start`.
2. `opts` carries `cursor-mode`, `is-platform=true`, and a **`modes`** array
   (`aa{sv}`; each mode `{size:(uu), refresh-rate:(d, default 60),
   is-preferred:(b), preferred-scale:(d)}` — at least one preferred required).
3. With `modes`, the virtual monitor is created **immediately** at the
   preferred size, the stream is non-resizable, and the geometry is
   compositor-owned. A mode's `preferred-scale` becomes that mode's
   **default scale**, which mutter applies when it computes the layout for
   the freshly created monitor (verified: a 4K mode with `preferred-scale`
   1.5 came up at logical 2560x1440). Without `modes`, mutter only creates
   the monitor once a consumer negotiates a stream format (the original
   script's local consumer existed purely to bootstrap this).
4. The `PipeWireStreamAdded` signal reports capture nodes; the script uses it
   only for identification (and for the opt-in keep-alive), never attaches by
   default.
5. Runtime resolution changes go through
   `org.gnome.Mutter.DisplayConfig.ApplyMonitorsConfig` (tuple signature
   `a(iiduba(ssa{sv}))` = x, y, scale, transform, primary,
   [(connector, mode-string, props)]).
6. On the session's `Closed` signal the script recreates everything after 2 s
   (bounded: gives up after 10 consecutive closures).

Monitor capture streams (what uuyc uses) don't touch the frame clock at all —
mutter self-sustains their rendering with a follow-up repaint loop
(`enable → queue_redraw`, `queue_follow_up → clutter_stage_schedule_update`),
which is why no local consumer is needed.

## Performance: the two stutter causes (both fixed)

**1. Mutter side — local consumers force a passive frame clock.**
Any `pipewiresrc` consumer attached to the virtual stream (the original
script's bootstrap consumer, or a "keep-alive") makes mutter put the virtual
view's frame clock into **passive** mode: frames are paced by PipeWire process
callbacks instead of the clock's fixed refresh timer, and mutter **never
reverts** the clock — even after the consumer disconnects (`disable()` removes
the watches but leaves the clock passive with a dead driver). Measured with
uuyc attached: **35–52 fps with jitter** instead of a steady rate. The script
therefore advertises fixed `modes` and attaches **no consumer** (`--keep-alive`
is opt-in for experiments only).

**2. uuyc side — software encoding at 4K.**
uuyc was encoding with **OpenH264 (software)**: ~87 ms/frame at 4K (vs ~24 ms
for 1080p — frame time scales with pixel count) while the GPU encoder sat idle
(UU Remote's "Video Encoder/Decoder Usage" showed 0%). uuyc ships
QSV/NVENC/AMF support, but the host lacked the Intel VAAPI driver. Fix:

```bash
sudo apt install intel-media-va-driver
sudo systemctl restart uuyc.service
```

Afterwards VAAPI/iHD initializes (`va_openDriver() returns 0`,
`iHD_drv_video.so`), the OpenH264 warnings stop, CPU load drops 3.1 → 1.85,
and the virtual monitor is smooth at 4K@60 (user-confirmed).

**Remaining load factors** (optional tuning):

- uuyc captures **eDP-1 and Meta-0 simultaneously** — two capture+encode
  pipelines. Capture only the virtual screen in UU Remote if you can.
- The eDP mode flip-flops 1920x1080 ↔ 1920x1200 across sessions; each flip
  recreates uuyc's eDP capture stream/encoder (journal:
  `Actual input framerate 0.000000` restarts). Worth checking UU Remote's
  display settings.

## Troubleshooting

**Screen switch shows the previous screen frozen.** Stale uuyc client state —
screen↔stream bindings confused by repeated monitor recreations / consumer
churn — not a defect in the monitor setup. Fix: reconnect uuyc (fresh
session); that clears the bindings. The script's auto-recreate handles the
monitor side. Note: the recreate cap is 10 *consecutive* session closures, and
each uuyc reconnect consumes one retry.

**Screen corrupts (pink/garbled or color bands) in the UU Remote client.**
Reproduced three times on 2026-12-19 on mutter 50.1: colored bands/wash over
otherwise legible content on both captured screens, while kernel, mutter and
uuyc logs stay silent and all capture links stay healthy — so the corruption
lives in the uuyc capture/encode (or controller decode) session state, not in
mutter's rendering. A uuyc reconnect rebuilds the encoder/decoder context and
always clears it (3/3 episodes). Observed timing: every episode began within
~10 minutes of a uuyc encoder (re-)init; one onset coincided with a virtual
monitor being added (encoder init 14 s later); one followed a quiet period
with no host-side event; and a controlled test showed fractional scales
(1.5 on 4K) make it recur soon after being applied. The trigger is not
definitively isolated for episode 1, but episodes 3-4 pin it to a
**resolution change on a captured screen while uuyc is capturing**: mutter
reconfigures the capture buffers mid-session (stage logs `Can't update stage
views actor ... [MetaSurfaceActorWayland] ... needs an allocation` at the
switch; every link renegotiates, and the eDP links' dmabuf modifier changes
afterwards) while uuyc's encoder keeps stale descriptors and emits corrupted
frames. Operational rule: **reconnect uuyc after every resolution or scale
change** on a captured screen — that rebuilds the encoders against the new
buffers and has cleared every episode. Also: pin eDP-1 to a single mode (the
1200<->1080 flip-flop recreates uuyc's eDP encoder on every connect); keep
integer scales (fractional ones made it recur soonest). If it ever persists
through a reconnect, restart the UU client app on the controller — that
separates host-side from controller-side.

**pipewiresrc receives no real frames.** On this stack (gst 1.28.2 /
pipewire 1.6.2), `pipewiresrc` against mutter's screen-cast producers
negotiates fine (BGRx + size + max-framerate) but receives only empty
`CORRUPTED` buffers from virtual-stream producers and nothing at all from
monitor-stream producers; with **no caps filter** it fails outright
("target not found" — the capped form
`video/x-raw,format=BGRx,width=W,height=H` is required). Don't build fps
measurement or keep-alive tooling on pipewiresrc here — use uuyc's native
client, or observe via `pw-dump` / journalctl. (Root cause of the pipewiresrc
behavior was not determined; gst core was point-updated 2026-12-18. uuyc's
native PipeWire client is unaffected.)

**Virtual monitor disappears.** UU Remote's display-restore can wipe the
layout; the script recreates it within ~2 s (watch its output for the retry
counter). If it exhausts the retry cap, run the script again.

## Verified mechanics (source references)

Condensed from mutter 50.1 source and live testing (2026-12-19):

- `handle_record_virtual` (`meta-screen-cast-session.c`): options `cursor-mode`
  (0=hidden, 1=embedded, 2=metadata), `is-platform`, and `modes` (`aa{sv}`).
  Without `modes`, the monitor is created on the consumer's first format
  negotiation (`notify_params_updated → ensure_virtual_monitor`); refresh =
  negotiated `max_framerate`; initial advertised format 1280x720@60.
- `setup_view` makes the virtual view's frame clock **passive** when the stream
  is enabled and not driving; `disable()` never reverts passive mode. Passive
  pacing chain: `schedule_update → driver → request_process →
  pw_stream_trigger_process → on_stream_process → frame_clock_dispatch`; when
  nothing schedules a redraw, dispatch returns IGNORED and mutter queues empty
  `CORRUPTED` buffers at a steady 60 Hz cadence.
- Monitor streams self-sustain: `enable → queue_redraw` and
  `queue_follow_up → clutter_stage_schedule_update` after each recorded frame.
- Live evidence: `gdbus` (ScreenCast sessions/streams, DisplayConfig),
  `pw-dump` (nodes/links/formats/modifiers), journalctl (pipewire link errors,
  OpenH264 fps warnings), `GST_DEBUG` pipewiresrc traces.

## Files

- [virtual-mon.py](virtual-mon.py) — the script (main file).
- [virtual-mon.py.orig](virtual-mon.py.orig) — the original single-resolution
  script, kept for reference; its `pipewiresrc → fakesink` bootstrap consumer
  is the source of the passive-frame-clock problem described above.
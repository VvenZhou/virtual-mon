#!/usr/bin/env python3
"""Create a virtual monitor (for UU Remote / uuyc) via Mutter's ScreenCast API.

Usage: virtual-mon.py [width height fps] [--modes WxH,WxH,...] [--keep-alive]
                      [--no-modes] [--cursor-mode N] [--quiet]

  width height fps   single virtual monitor mode (e.g. 3840 2160 60)
  --modes LIST       comma-separated mode list; the monitor exposes ALL of them
                     so the resolution can be changed from the UU Remote client
                     (first entry = preferred/default). fps applies to all.
                     Each entry is WxH or WxH@SCALE (scale = UI scale factor
                     for that mode, e.g. 3840x2160@2).
                     Example: --modes 2560x1440,3840x2160
  (no mode args)     default to the multi-resolution list above

Default scaling: none — modes come up at mutter's default (integer) scale.
Fractional scales are deliberately NOT used by default: on mutter 50.1 they
corrupt the rendered screen of this virtual-monitor setup (reproduced
2026-12-19: 4K@1.5 corrupted within minutes of being applied; the corruption
is session-level — a uuyc reconnect clears it — but fractional scales made it
recur soonest). The default mode list therefore starts at 2560x1440 —
the same logical desktop area as 4K@1.5 (2560x1440) but with integer scaling
and half the capture/encode pixel load. WxH@SCALE in --modes still requests a
scale explicitly (not recommended on this stack).
  --keep-alive       ALSO consume the stream locally (off by default — see below)
  --no-modes         don't pass `modes` to RecordVirtual (legacy behaviour;
                     the monitor then only appears once a consumer negotiates
                     a format — do not use with uuyc)
  --cursor-mode N    0=hidden 1=embedded 2=metadata (default 2)
  --quiet            no heartbeats

Multi-resolution note: mutter creates the virtual monitor with exactly the
modes you pass; UU Remote (and GNOME display settings) can then switch among
them at runtime via ApplyMonitorsConfig — verified working on mutter 50.1.

How it works (verified against mutter 50.1 source + live testing, 2026-12-19):

- With `modes`, mutter creates the virtual monitor immediately at the requested
  size and the stream is non-resizable. UU Remote captures the monitor through
  its own RecordMonitor session; UU Remote's capture stream keeps the monitor
  rendered on its own (stage repaint follow-up loop), so NO local consumer is
  required.

- Why there is no keep-alive consumer by default: a local consumer on the
  RecordVirtual stream makes mutter switch the virtual view's frame clock to
  PASSIVE mode, paced by PipeWire process callbacks instead of the frame
  clock's fixed refresh timer. Measured with uuyc attached: 35-52 fps with
  jitter instead of a steady rate. Mutter never reverts the clock once a
  consumer has attached (disable() leaves the passive clock + dead driver
  behind), so the consumer degrades uuyc's capture even while it receives
  nothing. (Also: pipewiresrc cannot receive real frames from mutter's
  screen-cast producers on this stack — gst 1.28 / pipewire 1.6 — it only
  sees empty CORRUPTED buffers, so such a consumer is pure overhead anyway.)

- If the session is closed externally (e.g. a UU Remote display-restore
  wiping the layout), the script recreates it automatically (bounded retries).
"""
import sys, signal, time
import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

def fail(msg):
    print(f"virtual-mon: {msg}", file=sys.stderr)
    sys.exit(1)

# --- arguments -------------------------------------------------------------
positional = []
keep_alive = False
quiet = False
use_modes = True
cursor_mode = 2
modes_arg = None  # comma-separated "WxH,WxH,..." list
argv = sys.argv[1:]
i = 0
while i < len(argv):
    a = argv[i]
    if a == '--keep-alive':
        keep_alive = True
    elif a == '--no-modes':
        use_modes = False
    elif a == '--quiet':
        quiet = True
    elif a == '--modes':
        i += 1
        if i >= len(argv): fail('--modes needs a value')
        modes_arg = argv[i]
    elif a == '--cursor-mode':
        i += 1
        if i >= len(argv): fail('--cursor-mode needs a value')
        cursor_mode = int(argv[i])
    elif a in ('-h', '--help'):
        print(__doc__)
        sys.exit(0)
    else:
        positional.append(a)
    i += 1

fps = int(positional[2]) if len(positional) > 2 else 60
if cursor_mode not in (0, 1, 2):
    fail(f'invalid cursor-mode {cursor_mode}')

# No built-in default UI scales: fractional scales corrupt the screen on
# mutter 50.1 virtual monitors (see docstring). Request one explicitly with
# WxH@SCALE in --modes; it is passed to mutter as the mode's `preferred-scale`.

# Build the list of (w, h, scale) modes; scale is None for "mutter default".
# The first entry is the preferred/default mode.
# - --modes WxH[@S],...  -> explicit list (fps applies to all; @S sets that
#                           mode's preferred scale)
# - positional w h       -> single mode
# - neither              -> sensible multi-resolution default
if modes_arg is not None:
    mode_list = []
    for part in modes_arg.split(','):
        part = part.strip().lower()
        if not part:
            continue
        scale = None
        if '@' in part:
            part, scale_s = part.split('@', 1)
            try:
                scale = float(scale_s)
            except ValueError:
                fail(f'bad scale in --modes: {scale_s!r} (want a number)')
            if scale <= 0:
                fail(f'bad scale in --modes: {scale_s!r} (must be > 0)')
        if 'x' not in part:
            fail(f'bad mode in --modes: {part!r} (want WxH[@SCALE])')
        sw, sh = part.split('x', 1)
        mode_list.append((int(sw), int(sh), scale))
    if not mode_list:
        fail('--modes produced an empty list')
elif len(positional) >= 2:
    mode_list = [(int(positional[0]), int(positional[1]), None)]
else:
    # 2560x1440 first: same logical desktop as 4K@1.5, integer scaling,
    # half the encode load (fractional scales corrupt — see docstring).
    mode_list = [(mw, mh, None)
                 for mw, mh in [(2560, 1440), (3840, 2160),
                                (1920, 1080), (1280, 720)]]
w, h = mode_list[0][:2]  # kept for the keep-alive caps / messages

# --- globals ---------------------------------------------------------------
DBusGMainLoop(set_as_default=True)
bus = dbus.SessionBus()
sc_name = 'org.gnome.Mutter.ScreenCast'
sess_name = f'{sc_name}.Session'
strm_name = f'{sc_name}.Stream'

loop = GLib.MainLoop()
sess = None
strm = None
pipe = None
retries = 0
MAX_RETRIES = 10
ka = {'n': 0, 't0': None, 'last_n': 0}

# --- optional keep-alive consumer (see docstring: off by default) ----------
def start_keep_alive(node):
    global pipe
    if pipe is not None:
        return
    import gi
    gi.require_version('Gst', '1.0')
    from gi.repository import Gst
    Gst.init(None)

    def on_sample(sink):
        s = sink.emit('pull-sample')
        if s is not None:
            ka['n'] += 1
            if ka['t0'] is None:
                ka['t0'] = time.monotonic()
        return Gst.FlowReturn.OK

    desc = (f"pipewiresrc path={node} ! "
            f"video/x-raw,format=BGRx,width={w},height={h} ! "
            f"appsink name=ka sync=false max-buffers=8")
    pipe = Gst.parse_launch(desc)
    pipe.get_by_name('ka').connect('new-sample', on_sample)
    gst_bus = pipe.get_bus()
    gst_bus.add_signal_watch()
    def on_msg(b, msg):
        if msg.type == Gst.MessageType.ERROR:
            err, _ = msg.parse_error()
            print(f'keep-alive pipeline ERROR (ignored): {err}',
                  file=sys.stderr, flush=True)
    gst_bus.connect('message', on_msg)
    ret = pipe.set_state(Gst.State.PLAYING)
    print(f'keep-alive pipeline: {ret.value_nick}', flush=True)
    GLib.timeout_add(5000, ka_heartbeat)

def ka_heartbeat():
    if quiet:
        return True
    n, t0 = ka['n'], ka['t0']
    if t0:
        span = time.monotonic() - t0
        print(f'keep-alive: {n} frames, {(n - ka["last_n"]) / span:.1f} fps',
              flush=True)
    else:
        print('keep-alive: no frames', flush=True)
    ka['last_n'] = n
    return True

# --- monitor info ----------------------------------------------------------
def print_monitor_info():
    try:
        dc = bus.get_object('org.gnome.Mutter.DisplayConfig',
                            '/org/gnome/Mutter/DisplayConfig')
        state = dc.GetCurrentState(dbus_interface='org.gnome.Mutter.DisplayConfig')
        for mon in state[1]:
            connector, vendor, product, serial = mon[0]
            if vendor == 'MetaVendor' or 'virtual' in str(product).lower():
                current = ''
                for m in mon[1]:
                    props = m[-1] if isinstance(m[-1], dict) else {}
                    if props.get('is-current'):
                        current = f'{m[1]}x{m[2]}@{m[3]:.2f}'
                print(f'virtual monitor: connector={connector} '
                      f'{vendor}/{product} serial={serial} mode={current}',
                      flush=True)
    except Exception as e:
        print(f'(could not read monitor info: {e})', flush=True)
    return False

# --- session lifecycle -----------------------------------------------------
def on_added(node):
    print(f'PipeWire node: {node}', flush=True)
    if keep_alive:
        start_keep_alive(node)

def on_closed(*_):
    global retries
    retries += 1
    print(f'session closed externally '
          f'(recreate attempt {retries}/{MAX_RETRIES})',
          file=sys.stderr, flush=True)
    if pipe is not None:
        try:
            pipe.set_state(Gst.State.NULL)
        except Exception:
            pass
    if retries > MAX_RETRIES:
        fail('too many session closures; giving up')
    GLib.timeout_add(2000, recreate)

def recreate():
    global sess, strm
    try:
        sess, strm, path = make_session()
    except Exception as e:
        print(f'recreate failed: {e}', file=sys.stderr, flush=True)
        return True  # retry again in 2s
    print(f'recreated: {path}', flush=True)
    GLib.timeout_add(500, print_monitor_info)
    return False

def build_opts():
    opts_dict = {
        'is-platform': dbus.Boolean(True, variant_level=1),
        'cursor-mode': dbus.UInt32(cursor_mode, variant_level=1),
    }
    if use_modes:
        modes = []
        for idx, (mw, mh, mscale) in enumerate(mode_list):
            mode_dict = {
                'size': (dbus.UInt32(mw), dbus.UInt32(mh)),
                'refresh-rate': dbus.Double(float(fps)),
                'is-preferred': dbus.Boolean(idx == 0, variant_level=1),
            }
            if mscale is not None:
                mode_dict['preferred-scale'] = dbus.Double(float(mscale))
            modes.append(dbus.Dictionary(mode_dict, signature='sv'))
        opts_dict['modes'] = dbus.Array(modes, signature='a{sv}',
                                        variant_level=1)
    return dbus.Dictionary(opts_dict, signature='sv')

def make_session():
    sc = bus.get_object(sc_name, '/org/gnome/Mutter/ScreenCast')
    sess_path = sc.CreateSession(dbus.Dictionary({}, signature='sv'),
                                 dbus_interface=sc_name)
    sess = bus.get_object(sc_name, sess_path)
    opts = build_opts()
    try:
        strm_path = sess.RecordVirtual(opts, dbus_interface=sess_name)
    except dbus.exceptions.DBusException as e:
        fail(f'RecordVirtual failed: {e.get_dbus_name()}: {e}')
    strm = bus.get_object(sc_name, strm_path)
    strm.connect_to_signal('PipeWireStreamAdded', on_added,
                           dbus_interface=strm_name)
    sess.connect_to_signal('Closed', on_closed, dbus_interface=sess_name)
    sess.Start(dbus_interface=sess_name)
    return sess, strm, strm_path

# --- main ------------------------------------------------------------------
modes_desc = ', '.join(
    (f'{mw}x{mh}@{mscale:g}' if mscale is not None else f'{mw}x{mh}')
    for mw, mh, mscale in mode_list)
print(f'modes: {modes_desc} @{fps}  cursor-mode: {cursor_mode}  '
      f'keep-alive: {keep_alive}  modes-prop: {use_modes}', flush=True)
sess, strm, strm_path = make_session()
print(f'session: stream {strm_path}', flush=True)
GLib.timeout_add(500, print_monitor_info)

def stop(*_):
    if pipe is not None:
        try:
            pipe.set_state(Gst.State.NULL)
        except Exception:
            pass
    try:
        sess.Stop(dbus_interface=sess_name)
    except Exception:
        pass
    loop.quit()

signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, stop)
print('running; Ctrl-C to remove the virtual monitor', flush=True)
loop.run()
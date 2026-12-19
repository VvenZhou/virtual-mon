#!/usr/bin/env python3
"""Create a virtual monitor (for UU Remote / uuyc) via Mutter's ScreenCast API.

Fixed setup: exactly one 3840x2160@60 mode with preferred-scale 1.5
(logical 2560x1440). No mode/scale options: a single exposed mode makes
mutter reject client-side resolution switches, which are the screen-
corruption trigger on this stack (README: Troubleshooting). Fractional
scale itself remains the known risk factor — if a captured view ever
corrupts, reconnect uuyc; a mid-capture scale change is the suspect.

Usage: virtual-mon.py [--cursor-mode N] [--keep-alive] [--quiet]

  --cursor-mode N    0=hidden 1=embedded 2=metadata (default 2)
  --keep-alive       ALSO consume the stream locally (off by default —
                     harmful; see README "Performance")
  --quiet            no heartbeats

How it works (verified against mutter 50.1 source + live testing, 2026-12-19):

- With `modes`, mutter creates the virtual monitor immediately at the
  requested size and the stream is non-resizable. UU Remote captures the
  monitor through its own RecordMonitor session; UU Remote's capture stream
  keeps the monitor rendered on its own (stage repaint follow-up loop), so
  NO local consumer is required.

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
keep_alive = False
quiet = False
cursor_mode = 2
argv = sys.argv[1:]
i = 0
while i < len(argv):
    a = argv[i]
    if a == '--keep-alive':
        keep_alive = True
    elif a == '--quiet':
        quiet = True
    elif a == '--cursor-mode':
        i += 1
        if i >= len(argv): fail('--cursor-mode needs a value')
        cursor_mode = int(argv[i])
    elif a in ('-h', '--help'):
        print(__doc__)
        sys.exit(0)
    else:
        fail(f'unexpected argument: {a!r}')
    i += 1

if cursor_mode not in (0, 1, 2):
    fail(f'invalid cursor-mode {cursor_mode}')

# Fixed setup — one mode, no mode/scale options (see docstring).
FIXED_W, FIXED_H = 3840, 2160
FIXED_FPS = 60
FIXED_SCALE = 1.5
w, h = FIXED_W, FIXED_H  # keep-alive caps / messages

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

def schedule_recreate():
    global retries
    retries += 1
    if retries > MAX_RETRIES:
        fail('too many session closures; giving up')
    # Growing backoff: an external wiper (e.g. a remote client's display
    # restore) can close sessions in a loop; hammering it with fixed 2 s
    # retries feeds mutter stage churn (the corruption trigger) and burns
    # the retry budget. Back off 2->4->8->16->30 s instead.
    delay = min(2 * 2 ** (retries - 1), 30)
    print(f'session closed externally (recreate attempt {retries}/'
          f'{MAX_RETRIES} in {delay}s)', file=sys.stderr, flush=True)
    GLib.timeout_add(delay * 1000, recreate)

def on_closed(*_):
    if pipe is not None:
        try:
            pipe.set_state(Gst.State.NULL)
        except Exception:
            pass
    schedule_recreate()

def recreate():
    global sess, strm, retries
    try:
        sess, strm, path = make_session()
    except Exception as e:
        print(f'recreate failed: {e}', file=sys.stderr, flush=True)
        schedule_recreate()
        return False
    retries = 0  # session back; next closure starts a fresh backoff
    print(f'recreated: {path}', flush=True)
    GLib.timeout_add(500, print_monitor_info)
    return False

def build_opts():
    mode_dict = {
        'size': (dbus.UInt32(FIXED_W), dbus.UInt32(FIXED_H)),
        'refresh-rate': dbus.Double(float(FIXED_FPS)),
        'is-preferred': dbus.Boolean(True, variant_level=1),
        'preferred-scale': dbus.Double(FIXED_SCALE),
    }
    return dbus.Dictionary({
        'is-platform': dbus.Boolean(True, variant_level=1),
        'cursor-mode': dbus.UInt32(cursor_mode, variant_level=1),
        'modes': dbus.Array([dbus.Dictionary(mode_dict, signature='sv')],
                            signature='a{sv}', variant_level=1),
    }, signature='sv')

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
print(f'modes: {FIXED_W}x{FIXED_H}@{FIXED_SCALE:g} @{FIXED_FPS}  '
      f'cursor-mode: {cursor_mode}  keep-alive: {keep_alive}', flush=True)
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
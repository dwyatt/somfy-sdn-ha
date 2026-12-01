"""Bench tool for Somfy SDN motors through the ESPHome serial proxy (or a USB-RS485 adapter).

Disable the Home Assistant integration first: a serial proxy port has only one subscriber at a time.

    pip install "serialx[esphome]"
    URL='esphome://somfy-sdn.local:6053/?port_name=Somfy+SDN&key=<api encryption key>'
    (PowerShell: $URL = '...' with the same value; a USB-RS485 adapter is COM3 etc. on Windows)

Positions are encoder pulses counted from the up limit (0), increasing downward.

  Information
    discover                         find every motor (address, label)
    sniff [SECONDS]                  listen only: print raw bytes and decoded frames (Ctrl+C to stop)
    status ADDR                      running/stopped, position (% and pulses), current IP
    limits ADDR                      up/down limits in pulses
    ips ADDR                         IP1-IP16 stored in the motor
    label ADDR

  Moving
    up|down|stop ADDR                go to a limit / stop
    percent ADDR P                   go to P %
    pulses ADDR N                    go to absolute position N pulses
    jog ADDR up|down N               move N pulses relative (stops at the limits; N < 10 is sent as
                                     an absolute move, since the motor refuses jogs below 10)
    ip ADDR N                        go to IP N
    next-ip ADDR up|down             go to the next stored IP above/below

  Intermediate positions
    set-ip ADDR N --current          store the current position as IP N
    set-ip ADDR N --percent P        store P % as IP N
    set-ip ADDR N --pulses C         store C pulses as IP N
    delete-ip ADDR N|all

  Limits (changing the up limit moves the 0 reference, so pulse IPs shift with it)
    limit-jog ADDR up|down N         jog N pulses IGNORING the current limits, for adjusting them (N >= 10)
    set-limit ADDR up|down           set that limit at the current position (move there first; the
                                     motor refuses a limit given as a pulse count)
    delete-limits ADDR --yes         clear BOTH limits (and IPs); the motor must be re-limited

  Motor settings
    info ADDR                        firmware (app/stack) version and serial number
    wink ADDR                        short jog so you can see which motor it is
    set-label ADDR TEXT              store a label (up to 16 ASCII characters)
    speed ADDR [--speed N] [--slow S]
                                     show or change the rolling speed (both directions) and slow speed
    direction ADDR [standard|reversed --yes]
                                     show or set the motor direction (swaps limits, mirrors IPs)

  Groups (experimental: not yet confirmed on Sonesse 30 hardware)
    groups ADDR                      group addresses in slots 1-16
    set-group ADDR SLOT 01.01.xx|none
                                     put the motor in a group (or clear the slot)
    clear-groups ADDR --yes          empty all 16 group slots (keypad groups too)
    group-ip GROUP N                 send "go to IP N" to every motor in a group (no ACK; not in shell)
    group-stop GROUP                 stop every motor in a group (no ACK; not in shell)

  shell ADDR                        interactive session on one motor: type the commands above
                                     without the address, e.g. "jog down 20", "status", "q"

    python3 tools/sdn_cli.py "$URL" discover
    python3 tools/sdn_cli.py "$URL" shell 0B.11.01
    python3 tools/sdn_cli.py --simulate x shell 0B.11.01    # simulated motors, no hardware
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import shlex
import sys
import threading
import urllib.parse

from . import protocol as sdn
from .bus import SdnBus, SdnError
from .protocol import IpFunction, Limit, LimitFunction, MoveOf, MoveTo, Msg

NEEDS_ADDRESS = {
    "status", "limits", "ips", "label", "up", "down", "stop", "percent", "pulses", "jog", "ip",
    "next-ip", "set-ip", "delete-ip", "limit-jog", "set-limit", "delete-limits", "shell",
    "info", "wink", "set-label", "speed", "direction", "groups", "set-group", "clear-groups",
}  # fmt: skip


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sdn_cli.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "url",
        help="serialx URL, e.g. esphome://host:6053/?port_name=Somfy+SDN&key=..., /dev/ttyUSB0 or COM3",
    )
    p.add_argument("--simulate", action="store_true", help="talk to simulated motors instead of hardware")
    p.add_argument("-v", "--verbose", action="store_true", help="log every frame sent and received")
    add_commands(p.add_subparsers(dest="cmd", required=True), with_address=True)
    return p


def add_commands(sub, *, with_address: bool) -> None:
    def cmd(name: str, help_text: str | None = None) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_text)
        if with_address and name in NEEDS_ADDRESS:
            sp.add_argument("address")
        return sp

    cmd("discover")
    cmd("sniff").add_argument("seconds", type=float, nargs="?", default=0, help="0 = until Ctrl+C")
    for name in ("status", "limits", "ips", "label", "up", "down", "stop"):
        cmd(name)
    cmd("percent").add_argument("value", type=int)
    cmd("pulses").add_argument("value", type=int)
    sp = cmd("jog")
    sp.add_argument("direction", choices=["up", "down"])
    sp.add_argument("value", type=int)
    sp = cmd("ip")
    sp.add_argument("value", type=int, help="IP index 1-16 as shown in Somfy tools")
    cmd("next-ip").add_argument("direction", choices=["up", "down"])
    sp = cmd("set-ip")
    sp.add_argument("index", type=int)
    how = sp.add_mutually_exclusive_group(required=True)
    how.add_argument("--current", action="store_true")
    how.add_argument("--percent", type=int)
    how.add_argument("--pulses", type=int)
    cmd("delete-ip").add_argument("index", help="1-16 or 'all'")
    sp = cmd("limit-jog")
    sp.add_argument("direction", choices=["up", "down"])
    sp.add_argument("value", type=int)
    cmd("set-limit").add_argument("limit", choices=["up", "down"])
    cmd("delete-limits").add_argument("--yes", action="store_true", help="confirm")
    for name in ("info", "wink", "groups"):
        cmd(name)
    cmd("set-label").add_argument("text")
    sp = cmd("speed")
    sp.add_argument("--speed", type=int, help="rolling speed, both directions")
    sp.add_argument("--slow", type=int)
    sp = cmd("direction")
    sp.add_argument("value", nargs="?", choices=["standard", "reversed"])
    sp.add_argument("--yes", action="store_true", help="confirm")
    sp = cmd("set-group")
    sp.add_argument("slot", type=int)
    sp.add_argument("group", help="01.01.xx or 'none'")
    cmd("clear-groups").add_argument("--yes", action="store_true", help="confirm")
    if with_address:
        cmd("shell")
        sp = cmd("group-ip")
        sp.add_argument("group")
        sp.add_argument("value", type=int)
        cmd("group-stop").add_argument("group")


async def show_status(bus: SdnBus, addr: bytes) -> None:
    st = sdn.parse_status((await bus.request(addr, Msg.GET_MOTOR_STATUS, Msg.POST_MOTOR_STATUS)).data)
    pos = sdn.parse_position((await bus.request(addr, Msg.GET_MOTOR_POSITION, Msg.POST_MOTOR_POSITION)).data)
    state = sdn.MotorStatus(st.status).name if st.status <= 3 else hex(st.status)
    direction = sdn.Direction(st.direction).name if st.direction in (0, 1, 0xFF) else hex(st.direction)
    print(
        f"{sdn.format_address(addr)}  {state:<8} dir={direction:<7} last cause={st.cause_text:<17}"
        f" position={pos.percent:>3}%  pulses={pos.pulses:<5} at IP={pos.ip or '-'}"
    )


async def show_ips(bus: SdnBus, addr: bytes) -> None:
    for idx in range(1, 17):
        try:
            frame = await bus.request(addr, Msg.GET_MOTOR_IP, Msg.POST_MOTOR_IP, bytes([idx]))
            ip = sdn.parse_motor_ip(frame.data)
        except SdnError as err:
            print(f"IP{idx:<2}  error: {err}")
            continue
        if ip.is_set:
            pulses = "" if ip.pulses is None else f"  {ip.pulses} pulses"
            print(f"IP{idx:<2}  {ip.percent:>3}%{pulses}")
        else:
            print(f"IP{idx:<2}  not set")


async def wait_stopped(bus: SdnBus, addr: bytes, timeout: float = 60.0) -> None:
    """Poll until the motor stops, then print its status."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.4)
        st = sdn.parse_status((await bus.request(addr, Msg.GET_MOTOR_STATUS, Msg.POST_MOTOR_STATUS)).data)
        if not st.running:
            break
    await show_status(bus, addr)


async def sniff(bus: SdnBus, seconds: float) -> None:
    """Print everything that arrives, without sending anything.

    Raw chunks show every byte, including ones that never form a valid frame (wrong baud/parity,
    reversed polarity, noise). Frames from our own controller address are not shown.
    """
    loop = asyncio.get_running_loop()
    start = loop.time()
    counts = {"bytes": 0, "frames": 0}

    def on_raw(chunk: bytes) -> None:
        counts["bytes"] += len(chunk)
        print(f"{loop.time() - start:8.3f}  raw   {chunk.hex(' ')}")

    def on_frame(frame: sdn.Frame) -> None:
        counts["frames"] += 1
        print(f"{loop.time() - start:8.3f}  frame {frame}")

    print(f"Listening {'for %g s' % seconds if seconds > 0 else 'until Ctrl+C'}; nothing is sent.")
    bus.on_raw, bus.on_unsolicited = on_raw, on_frame
    try:
        if seconds > 0:
            await asyncio.sleep(seconds)
        else:
            await asyncio.Event().wait()
    finally:
        bus.on_raw = bus.on_unsolicited = None
        print(f"{counts['bytes']} bytes, {counts['frames']} valid frames.")
        if counts["bytes"] and not counts["frames"]:
            print("Bytes but no valid frames: check baud/parity (4800 8O1) and A/B polarity.")


async def execute(bus: SdnBus, args: argparse.Namespace, addr: bytes | None, *, wait: bool) -> None:
    async def command(msg: Msg, data: bytes, moves: bool = True) -> None:
        await bus.command(addr, msg, data)
        if moves and wait:
            await wait_stopped(bus, addr)
        else:
            print("ACK")

    match args.cmd:
        case "discover":
            replies = await bus.collect(Msg.GET_NODE_ADDR, Msg.POST_NODE_ADDR, window=2.0)
            if not replies:
                raise SdnError(
                    "No motors answered. Check A/B polarity, that the RS485 lead is on a motor port (not the"
                    " bus-power/PoE port), and that the port is 4800 8O1. Run with -v to see raw RX bytes."
                )
            for f in sorted(replies, key=lambda f: f.src):
                try:
                    label = sdn.parse_label((await bus.request(f.src, Msg.GET_NODE_LABEL, Msg.POST_NODE_LABEL)).data)
                except SdnError:
                    label = "?"
                print(f"{sdn.format_address(f.src)}  node type 0x{f.node_type:02X}  label {label!r}")
        case "sniff":
            await sniff(bus, args.seconds)
        case "status":
            await show_status(bus, addr)
        case "limits":
            lim = sdn.parse_limits((await bus.request(addr, Msg.GET_MOTOR_LIMITS, Msg.POST_MOTOR_LIMITS)).data)
            down = "not set" if lim.down == 0xFFFF else f"{lim.down} pulses"
            print(f"up limit {lim.up} pulses, down limit {down}")
        case "ips":
            await show_ips(bus, addr)
        case "label":
            print(sdn.parse_label((await bus.request(addr, Msg.GET_NODE_LABEL, Msg.POST_NODE_LABEL)).data))
        case "up" | "down":
            await command(Msg.CTRL_MOVETO, sdn.moveto_data(MoveTo.UP_LIMIT if args.cmd == "up" else MoveTo.DOWN_LIMIT))
        case "stop":
            await command(Msg.CTRL_STOP, sdn.STOP_DATA, moves=False)
        case "percent":
            await command(Msg.CTRL_MOVETO, sdn.moveto_data(MoveTo.POSITION_PERCENT, args.value))
        case "pulses":
            await command(Msg.CTRL_MOVETO, sdn.moveto_data(MoveTo.POSITION_PULSES, args.value))
        case "jog":
            if args.value >= sdn.MIN_JOG_PULSES:
                func = MoveOf.JOG_DOWN_PULSES if args.direction == "down" else MoveOf.JOG_UP_PULSES
                await command(Msg.CTRL_MOVEOF, sdn.moveof_data(func, args.value))
                return
            # The motor refuses jogs below MIN_JOG_PULSES: move to the absolute position instead.
            pos = sdn.parse_position((await bus.request(addr, Msg.GET_MOTOR_POSITION, Msg.POST_MOTOR_POSITION)).data)
            lim = sdn.parse_limits((await bus.request(addr, Msg.GET_MOTOR_LIMITS, Msg.POST_MOTOR_LIMITS)).data)
            target = pos.pulses + (args.value if args.direction == "down" else -args.value)
            target = max(0, min(target, lim.down))  # stop at the limits, like a real jog
            if target == pos.pulses:
                print("Already at the limit")
                return
            await command(Msg.CTRL_MOVETO, sdn.moveto_data(MoveTo.POSITION_PULSES, target))
        case "ip":
            await command(Msg.CTRL_MOVETO, sdn.moveto_data(MoveTo.IP, args.value))
        case "next-ip":
            func = MoveOf.NEXT_IP_DOWN if args.direction == "down" else MoveOf.NEXT_IP_UP
            await command(Msg.CTRL_MOVEOF, sdn.moveof_data(func))
        case "set-ip":
            if args.current:
                data = sdn.set_ip_data(IpFunction.CURRENT_POSITION, args.index)
            elif args.percent is not None:
                data = sdn.set_ip_data(IpFunction.PERCENT, args.index, args.percent)
            else:
                data = sdn.set_ip_data(IpFunction.PULSES, args.index, args.pulses)
            await command(Msg.SET_MOTOR_IP, data, moves=False)
        case "delete-ip":
            index = 0 if args.index == "all" else int(args.index)
            await command(Msg.SET_MOTOR_IP, sdn.set_ip_data(IpFunction.DELETE, index), moves=False)
        case "limit-jog":
            if args.value < sdn.MIN_JOG_PULSES:
                raise SdnError(f"The motor's minimum limit jog is {sdn.MIN_JOG_PULSES} pulses")
            target = Limit.DOWN if args.direction == "down" else Limit.UP
            await command(Msg.SET_MOTOR_LIMITS, sdn.set_limits_data(LimitFunction.JOG_PULSES, target, args.value))
        case "set-limit":
            target = Limit.DOWN if args.limit == "down" else Limit.UP
            data = sdn.set_limits_data(LimitFunction.CURRENT_POSITION, target)
            await command(Msg.SET_MOTOR_LIMITS, data, moves=False)
        case "delete-limits":
            if not args.yes:
                raise SdnError("This clears both limits and all IPs. Re-run with --yes to confirm.")
            await command(Msg.SET_MOTOR_LIMITS, sdn.set_limits_data(LimitFunction.DELETE, Limit.DOWN), moves=False)
        case "info":
            reads = (
                ("app version", Msg.GET_NODE_APP_VERSION, Msg.POST_NODE_APP_VERSION, sdn.parse_version),
                ("stack version", Msg.GET_NODE_STACK_VERSION, Msg.POST_NODE_STACK_VERSION, sdn.parse_version),
                ("serial number", Msg.GET_NODE_SERIAL_NUMBER, Msg.POST_NODE_SERIAL_NUMBER, sdn.parse_serial),
            )
            for name, get, post, parse in reads:
                try:
                    print(f"{name:<14} {parse((await bus.request(addr, get, post)).data)}")
                except (SdnError, ValueError) as err:
                    print(f"{name:<14} error: {err}")
        case "wink":
            await command(Msg.CTRL_WINK, b"", moves=False)
        case "set-label":
            await command(Msg.SET_NODE_LABEL, sdn.label_data(args.text), moves=False)
            print(sdn.parse_label((await bus.request(addr, Msg.GET_NODE_LABEL, Msg.POST_NODE_LABEL)).data))
        case "speed":
            async def read_speed() -> sdn.RollingSpeed:
                frame = await bus.request(addr, Msg.GET_MOTOR_ROLLING_SPEED, Msg.POST_MOTOR_ROLLING_SPEED)
                return sdn.parse_rolling_speed(frame.data)

            current = await read_speed()
            if args.speed is not None or args.slow is not None:
                # The Sonesse 30 uses the "up" byte for both directions and ignores "down", so send the
                # same value in both. Unspecified speeds keep their current value.
                speed = current.up if args.speed is None else args.speed
                slow = current.slow if args.slow is None else args.slow
                await command(Msg.SET_MOTOR_ROLLING_SPEED, sdn.rolling_speed_data(speed, speed, slow), moves=False)
                current = await read_speed()
            down = "" if current.down == current.up else f" (down reads {current.down})"
            print(f"speed {current.up}{down}  slow {current.slow}")
        case "direction":
            if args.value is not None:
                if not args.yes:
                    raise SdnError(
                        "Changing the direction swaps the up/down limits and mirrors every IP"
                        " (new = down - old). Re-run with --yes to confirm."
                    )
                value = sdn.MotorDirection.REVERSED if args.value == "reversed" else sdn.MotorDirection.STANDARD
                await command(Msg.SET_MOTOR_DIRECTION, bytes((value,)), moves=False)
            direction = sdn.parse_motor_direction(
                (await bus.request(addr, Msg.GET_MOTOR_DIRECTION, Msg.POST_MOTOR_DIRECTION)).data
            )
            print(f"direction {direction.name.lower() if isinstance(direction, sdn.MotorDirection) else hex(direction)}")
            if args.value is not None:
                lim = sdn.parse_limits((await bus.request(addr, Msg.GET_MOTOR_LIMITS, Msg.POST_MOTOR_LIMITS)).data)
                down = "not set" if lim.down == 0xFFFF else f"{lim.down} pulses"
                print(f"up limit {lim.up} pulses, down limit {down}")
                await show_ips(bus, addr)
        case "groups":
            for slot in range(1, sdn.GROUP_SLOTS + 1):
                try:
                    frame = await bus.request(
                        addr, Msg.GET_GROUP_ADDR, Msg.POST_GROUP_ADDR, sdn.get_group_addr_data(slot)
                    )
                    _, group = sdn.parse_group_addr(frame.data)
                except SdnError as err:
                    print(f"slot {slot:<2}  error: {err}")
                    continue
                print(f"slot {slot:<2}  {sdn.format_address(group) if group else '-'}")
        case "clear-groups":
            if not args.yes:
                raise SdnError(
                    "This empties all 16 group slots, including any a wall keypad uses. Re-run with --yes to confirm."
                )
            cleared = 0
            for slot in range(1, sdn.GROUP_SLOTS + 1):
                frame = await bus.request(addr, Msg.GET_GROUP_ADDR, Msg.POST_GROUP_ADDR, sdn.get_group_addr_data(slot))
                _, group = sdn.parse_group_addr(frame.data)
                if group is None:
                    continue
                await bus.command(addr, Msg.SET_GROUP_ADDR, sdn.group_addr_data(slot, None))
                print(f"slot {slot:<2}  {sdn.format_address(group)} cleared")
                cleared += 1
            print(f"{cleared} slot(s) cleared" if cleared else "no groups set")
        case "set-group":
            group = None if args.group.lower() == "none" else sdn.parse_address(args.group)
            await command(Msg.SET_GROUP_ADDR, sdn.group_addr_data(args.slot, group), moves=False)
        case "group-ip" | "group-stop":
            group = sdn.parse_address(args.group)
            if not sdn.is_group_address(group):
                raise SdnError("Group addresses have the form 01.01.xx")
            if args.cmd == "group-ip":
                await bus.send(group, Msg.CTRL_MOVETO, sdn.moveto_data(MoveTo.IP, args.value))
            else:
                await bus.send(group, Msg.CTRL_STOP, sdn.STOP_DATA)
            print("sent (multicast: no ACK)")


async def read_line(prompt: str) -> str:
    """input() on a daemon thread.

    The default executor would block interpreter exit on a pending input() after Ctrl+C (on Windows a
    console read in a worker thread is not interrupted), so the shell would hang until Enter.
    """
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[str] = loop.create_future()

    def deliver(setter, value) -> None:
        if not fut.done():
            setter(value)

    def worker() -> None:
        try:
            line = input(prompt)
        except BaseException as err:  # noqa: BLE001 - EOFError, or KeyboardInterrupt on POSIX
            loop.call_soon_threadsafe(deliver, fut.set_exception, EOFError() if isinstance(err, KeyboardInterrupt) else err)
        else:
            loop.call_soon_threadsafe(deliver, fut.set_result, line)

    threading.Thread(target=worker, daemon=True).start()
    return await fut


def normalize_url(url: str) -> str:
    """Percent-encode '+' in an ESPHome API key: serialx's query parsing turns a raw '+' into a space."""
    if not url.startswith("esphome://") or "?" not in url:
        return url
    base, query = url.split("?", 1)
    parts = []
    for part in query.split("&"):
        name, sep, value = part.partition("=")
        if name in ("key", "noise_psk"):
            value = urllib.parse.quote(urllib.parse.unquote(value), safe="")
        parts.append(f"{name}{sep}{value}")
    return f"{base}?{'&'.join(parts)}"


async def shell(bus: SdnBus, addr: bytes) -> None:
    parser = argparse.ArgumentParser(prog="", add_help=False, exit_on_error=False)
    add_commands(parser.add_subparsers(dest="cmd", required=True), with_address=False)
    print(f"Motor {sdn.format_address(addr)}. Commands as in --help without the address; 'help', 'q' to quit.")
    await show_status(bus, addr)
    while True:
        try:
            line = await read_line("sdn> ")
        except EOFError:
            break
        try:
            words = shlex.split(line.lstrip("﻿"))  # PowerShell 5.1 prefixes piped input with a BOM
        except ValueError as err:
            print(f"? {err}")
            continue
        if not words:
            continue
        if words[0] in ("q", "quit", "exit"):
            break
        if words[0] in ("help", "?"):
            print(__doc__.split("Positions are", 1)[1].split("shell ADDR", 1)[0])
            continue
        try:
            args = parser.parse_args(words)
        except (argparse.ArgumentError, SystemExit) as err:
            print(f"? {err}" if not isinstance(err, SystemExit) else "? invalid command")
            continue
        try:
            await execute(bus, args, addr, wait=True)
        except (SdnError, ValueError) as err:
            print(f"Error: {err}")


async def run(args: argparse.Namespace) -> int:
    if args.simulate:
        from .testing import SimBus, default_motors

        simbus = SimBus(default_motors())
        bus = SdnBus("sim://", opener=simbus.open)
        asyncio.get_running_loop().create_task(_animate(simbus))
    else:
        bus = SdnBus(normalize_url(args.url))
    try:
        await bus.connect()
    except Exception as err:  # noqa: BLE001 - OSError, serialx.SerialException, bad key ValueError, ...
        logging.debug("Open failed", exc_info=True)
        print(f"Cannot open {args.url.split('?', 1)[0]}: {err}")
        print("Check the host/port name (or COM port), the API key, and that Home Assistant isn't holding the port.")
        return 1
    addr =sdn.parse_address(args.address) if getattr(args, "address", None) else None
    try:
        if args.cmd == "shell":
            await shell(bus, addr)
        else:
            await execute(bus, args, addr, wait=False)
    except (SdnError, ValueError) as err:
        print(f"Error: {err}")
        return 1
    finally:
        await bus.close()
    return 0


async def _animate(simbus) -> None:
    while True:
        await asyncio.sleep(0.2)
        simbus.step_all(150)


def main() -> int:
    args = build_parser().parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING, format="%(message)s")
    for stream in (sys.stdout, sys.stderr):  # a redirected Windows console may be cp1252
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())

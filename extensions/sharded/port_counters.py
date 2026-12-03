"""Capture and replay read-only mlx5 counter snapshots for the sharded echo pair.

Pass one role's current-placement.json entry as host. Run snapshot_command(host)
through the argv-aware SSH helper for that role, then JSON-decode its stdout.
Snapshots are taken outside the timed workload. Replay is local and does no I/O.
"""

import inspect
import json
import posixpath
import re


_BOOTS = {
    "amd114.utah.cloudlab.us": "55c9e9ad-ad82-4822-b0e4-807c6e312591",
    "amd117.utah.cloudlab.us": "02ba7db3-2e78-4005-91de-e9711f73217c",
}
_INTERFACE = "enp65s0f0np0"
_BDF = "0000:41:00.0"
_DRIVER = "mlx5_core"
_MIN_SPEED_MBPS = 25_000
_NS_PER_SECOND = 1_000_000_000
# Allow octet counters to omit the four-byte FCS. On the wire, a minimum
# 64-byte frame also takes an eight-byte preamble/SFD and a 12-byte gap.
_MIN_COUNTED_FRAME_BYTES = 60
# The pinned ConnectX-5 supports 9.6 KB jumbo frames. Use a 10 KiB ceiling
# to allow for Ethernet headers, VLAN tags and FCS in the octet counters.
_MAX_COUNTED_FRAME_BYTES = 10_240
_WIRE_OVERHEAD_BYTES = 8 + 12
_MIN_WIRE_FRAME_BYTES = 64 + _WIRE_OVERHEAD_BYTES
_BYTES = ("rx_bytes_phy", "tx_bytes_phy")
_PACKETS = ("rx_packets_phy", "tx_packets_phy")
_LOSS = (
    "rx_discards_phy", "rx_crc_errors_phy", "rx_symbol_err_phy",
    "tx_discards_phy", "rx_out_of_buffer",
)
_ETHTOOL_COUNTERS = _BYTES + _PACKETS + _LOSS
_NETDEV_LOSS = (
    "rx_dropped", "tx_dropped", "rx_errors", "tx_errors", "rx_missed_errors",
)
_NETDEV_COUNTERS = ("rx_bytes", "tx_bytes", "rx_packets", "tx_packets") + _NETDEV_LOSS
_TIME_BASIS = (
    "Average between the midpoints of the two host-monotonic ethtool -S "
    "call brackets. The interval can include setup, teardown and other "
    "port traffic. Fractions use the negotiated per-direction link rate. "
    "Ethernet capacity checks use the longest interval between the brackets."
)
_CLEAN_SCOPE = (
    "Named mlx5 physical loss counters and rx_out_of_buffer, plus observed "
    "host netdev drop and error deltas. Missing netdev deltas remain unknown."
)


def _pin(host):
    ssh = host.get("ssh", "") if isinstance(host, dict) else ""
    match = None
    if isinstance(ssh, str):
        match = re.fullmatch(r"(?:[A-Za-z0-9_.-]+@)?([A-Za-z0-9.-]+)", ssh)
    ssh_host = match[1] if match else None
    boot = _BOOTS.get(ssh_host)
    if (boot is None or host.get("boot") != boot
            or host.get("lower_interface") != _INTERFACE
            or host.get("bdf") != _BDF):
        raise ValueError("host does not match an approved placement for port counters")
    return {
        "ssh_host": ssh_host, "boot": boot, "interface": _INTERFACE,
        "bdf": _BDF, "driver": _DRIVER,
    }


def _commands(interface):
    return {
        "driver": ["ethtool", "-i", interface],
        "statistics": ["ethtool", "-S", interface],
    }


def snapshot_command(host):
    """Return plain SSH argv. The command emits one JSON object on success."""
    pin = _pin(host)
    payload = json.dumps([
        pin, _commands(pin["interface"]), _MIN_SPEED_MBPS, _ETHTOOL_COUNTERS,
        _NETDEV_COUNTERS,
    ])
    program = inspect.getsource(_capture) + "\n_capture()\n"
    return ["python3", "-I", "-B", "-c", program, payload]


def _capture():
    # This function's source is the standalone remote program.
    import json
    import os
    from pathlib import Path
    import re
    import subprocess
    import sys
    import time

    pin, commands, min_speed, ethtool_names, netdev_names = json.loads(sys.argv[1])
    interface = pin["interface"]
    port = Path("/sys/class/net") / interface
    pci = Path("/sys/bus/pci/devices") / pin["bdf"]

    def uint(value, field):
        if re.fullmatch(r"[0-9]{1,20}", value):
            number = int(value)
            if number < 2**64:
                return number
        raise ValueError("invalid unsigned integer for " + field)

    def sys_uint(path):
        return uint(path.read_bytes().decode("ascii", "replace").strip(), path.name)

    def identity():
        boot = Path("/proc/sys/kernel/random/boot_id").read_bytes()
        if boot != (pin["boot"] + "\n").encode("ascii"):
            raise ValueError("boot ID differs from the approved placement")
        device = (port / "device").resolve(strict=True)
        if (device.name != pin["bdf"] or device != pci.resolve(strict=True)
                or port.resolve(strict=True) != device / "net" / interface):
            raise ValueError("interface does not resolve to the approved PCI device")
        ifindex = sys_uint(port / "ifindex")
        speed = sys_uint(port / "speed")
        if not ifindex or sys_uint(port / "carrier") != 1 or not min_speed <= speed < 0xffffffff:
            raise ValueError("data port lacks an ifindex or an active link at >=25 Gb/s")
        return {
            **pin,
            "device_link": os.readlink(port / "device"),
            "device_path": str(device),
            "ifindex": ifindex,
            "speed_mbps": speed,
            "carrier_changes": sys_uint(port / "carrier_changes"),
        }

    def ethtool(command):
        return subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env={**os.environ, "LC_ALL": "C"}, timeout=10,
        )

    def fields(result, command, names):
        if result.returncode:
            raise ValueError(command + " failed")
        found = {}
        for line in result.stdout.decode("ascii", "replace").splitlines():
            line = line.lstrip()
            name = re.match(r"[A-Za-z0-9_.-]+", line)
            if name is None or name[0] not in names:
                continue
            key, separator, value = line.partition(":")
            if key != name[0] or not separator or key in found:
                raise ValueError("malformed or duplicate " + command + " field " + name[0])
            found[key] = value.strip()
        return found

    def check_driver():
        actual = fields(ethtool(commands["driver"]), "ethtool -i", ("driver", "bus-info"))
        if actual != {"driver": pin["driver"], "bus-info": pin["bdf"]}:
            raise ValueError("ethtool driver or bus-info differs from the approved placement")

    try:
        observed = identity()
        check_driver()
        start_ns = time.monotonic_ns()
        stats = ethtool(commands["statistics"])
        end_ns = time.monotonic_ns()
        parsed = fields(stats, "ethtool -S", ethtool_names)
        counters = {
            name: uint(parsed[name], name) if name in parsed else None
            for name in ethtool_names
        }
        netdev = {}
        for name in netdev_names:
            try:
                netdev[name] = sys_uint(port / "statistics" / name)
            except FileNotFoundError:
                netdev[name] = None
        check_driver()
        if identity() != observed:
            raise ValueError("port identity or link changed during collection")
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        raise SystemExit("could not read data-port identity or statistics") from None

    print(json.dumps({
        "identity": observed, "commands": commands,
        "start_ns": start_ns, "end_ns": end_ns,
        "ethtool": counters, "netdev": netdev,
    }))


def _is_uint(value):
    return type(value) is int and 0 <= value < 2**64


def _identity(snapshot, pin, commands):
    """Decode only the known identity fields and verify PCI link consistency."""
    identity = snapshot.get("identity")
    if not isinstance(identity, dict) or snapshot.get("commands") != commands:
        return None
    if any(identity.get(field) != value for field, value in pin.items()):
        return None
    observed = {**pin}
    for field, minimum in (
        ("ifindex", 1), ("speed_mbps", _MIN_SPEED_MBPS), ("carrier_changes", 0),
    ):
        value = identity.get(field)
        if not _is_uint(value) or value < minimum:
            return None
        observed[field] = value
    if observed["speed_mbps"] >= 0xffffffff:
        return None
    device = identity.get("device_path")
    link = identity.get("device_link")
    if not isinstance(device, str) or not isinstance(link, str):
        return None
    if (not re.fullmatch(r"/sys/devices/pci[0-9a-f]{4}:[0-9a-f]{2}"
                         r"(/[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7])+", device)
            or posixpath.basename(device) != pin["bdf"]
            or not re.fullmatch(r"[A-Za-z0-9_./:-]+", link)):
        return None
    interface_path = posixpath.join(device, "net", pin["interface"])
    if posixpath.normpath(posixpath.join(interface_path, link)) != device:
        return None
    return {**observed, "device_path": device, "device_link": link}


def _counter_deltas(before, after, source, names, problems):
    first = before.get(source, {})
    last = after.get(source, {})
    deltas = dict.fromkeys(names)
    if not isinstance(first, dict) or not isinstance(last, dict):
        problems.append("malformed " + source + " counters")
        return deltas
    for name in names:
        old, new = first.get(name), last.get(name)
        if any(value is not None and not _is_uint(value) for value in (old, new)):
            problems.append("malformed " + source + " counter " + name)
        elif old is not None and new is not None:
            if new < old:
                problems.append("decreasing " + source + " counter " + name)
            else:
                deltas[name] = new - old
    return deltas


def _check_ethernet_capacity(physical, link_bps, max_ns, problems):
    wire_capacity_bytes = link_bps * max_ns // (8 * _NS_PER_SECOND)
    for byte_counter, packet_counter in zip(_BYTES, _PACKETS):
        octets, packets = physical[byte_counter], physical[packet_counter]
        if octets is not None and octets > wire_capacity_bytes:
            problems.append(f"{byte_counter} delta exceeds link capacity over interval.max_ns")
        elif packets is not None and packets * _MIN_WIRE_FRAME_BYTES > wire_capacity_bytes:
            problems.append(
                f"{packet_counter} delta exceeds Ethernet packet capacity over interval.max_ns"
            )
        elif octets is not None and packets is not None:
            if octets and packets == 0:
                problems.append("physical bytes advanced without " + packet_counter)
            elif octets < packets * _MIN_COUNTED_FRAME_BYTES:
                problems.append(
                    f"{packet_counter} delta implies less than the minimum Ethernet frame size"
                )
            elif octets > packets * _MAX_COUNTED_FRAME_BYTES:
                problems.append(
                    f"{packet_counter} delta implies more than the maximum Ethernet frame size "
                    f"of {_MAX_COUNTED_FRAME_BYTES} counted bytes"
                )
            elif octets + packets * _WIRE_OVERHEAD_BYTES > wire_capacity_bytes:
                problems.append(
                    f"{byte_counter} delta plus Ethernet overhead exceeds capacity over interval.max_ns"
                )


def check(before, after, host):
    """Compare two decoded snapshots on one approved host.

    valid indicates usable port byte rates. clean additionally requires usable,
    zero deltas for all named mlx5 loss counters and zero for every observed
    netdev drop or error delta. Completeness indicates that every counter in the
    group was well-formed and nondecreasing across both captures. Netdev deltas
    describe optional host statistics read outside the brackets.
    An unapproved host raises ValueError.
    """
    pin = _pin(host)
    commands = _commands(pin["interface"])
    before = before if isinstance(before, dict) else {}
    after = after if isinstance(after, dict) else {}
    problems = []
    identity = _identity(before, pin, commands)
    if identity is None or identity != _identity(after, pin, commands):
        identity = None
        problems.append("missing, invalid or changed port identity")

    start, end = before.get("start_ns"), before.get("end_ns")
    next_start, next_end = after.get("start_ns"), after.get("end_ns")
    interval = None
    if (all(_is_uint(tick) for tick in (start, end, next_start, next_end))
            and start < end < next_start < next_end):
        interval = {
            "min_ns": next_start - end,
            "max_ns": next_end - start,
            "midpoint_ns": ((next_start - start) + (next_end - end)) / 2,
        }
    else:
        problems.append("invalid or overlapping monotonic capture brackets")

    link_bps = identity["speed_mbps"] * 1_000_000 if identity else None
    physical = dict.fromkeys(_ETHTOOL_COUNTERS)
    netdev = dict.fromkeys(_NETDEV_COUNTERS)
    if not problems:
        physical = _counter_deltas(before, after, "ethtool", _ETHTOOL_COUNTERS, problems)
        netdev = _counter_deltas(before, after, "netdev", _NETDEV_COUNTERS, problems)
        _check_ethernet_capacity(physical, link_bps, interval["max_ns"], problems)

    bytes_complete = all(physical[name] is not None for name in _BYTES)
    packets_complete = all(physical[name] is not None for name in _PACKETS)
    loss_complete = all(physical[name] is not None for name in _LOSS)
    mlx5_losses = {name: physical[name] for name in _LOSS if physical[name]}
    netdev_losses = {name: netdev[name] for name in _NETDEV_LOSS if netdev[name]}
    if not bytes_complete or any(physical[name] == 0 for name in _BYTES):
        problems.append("physical byte counters must advance in both directions")

    valid = not problems
    rates = dict.fromkeys(("rx_bps", "tx_bps", "rx_link_fraction", "tx_link_fraction"))
    if valid:
        for direction, counter in zip(("rx", "tx"), _BYTES):
            bps = physical[counter] * (8 * _NS_PER_SECOND) / interval["midpoint_ns"]
            rates[direction + "_bps"] = bps
            rates[direction + "_link_fraction"] = bps / link_bps
    return {
        "valid": valid,
        "clean": valid and loss_complete and not mlx5_losses and not netdev_losses,
        "clean_scope": _CLEAN_SCOPE,
        "problems": problems, "identity": identity,
        "commands": commands if identity else None,
        "interval": interval if identity else None, "time_basis": _TIME_BASIS,
        **rates,
        "physical_bytes_complete": bytes_complete,
        "physical_packets_complete": packets_complete,
        "loss_counters_complete": loss_complete,
        "netdev_counters_complete": all(delta is not None for delta in netdev.values()),
        "ethtool_deltas": physical, "netdev_deltas": netdev,
        "mlx5_losses": mlx5_losses, "netdev_losses": netdev_losses,
    }

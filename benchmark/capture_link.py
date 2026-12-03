#!/usr/bin/env python3
"""Collect raw host link evidence outside timed traffic."""

import argparse
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


COMMAND_TIMEOUT_SECONDS = 15
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")


def interface_name(value):
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}", value):
        raise argparse.ArgumentTypeError("expected a Linux interface name of 1 to 15 characters")
    return value


def host_metadata():
    uname = os.uname()
    metadata = {
        "node": uname.nodename,
        "kernel": uname.release,
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    try:
        boot_id = BOOT_ID_PATH.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return metadata
    if boot_id:
        metadata["boot_id"] = boot_id
    return metadata


def capture_command(argv, env):
    record = {"argv": argv, "exit": None, "timed_out": False}
    stdout = stderr = b""
    record["start_ns"] = time.monotonic_ns()
    try:
        result = subprocess.run(
            argv, shell=False, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        record["timed_out"] = True
        stdout, stderr = error.stdout or b"", error.stderr or b""
    except OSError as error:
        record["launch_error"] = str(error)
        record["errno"] = error.errno
    else:
        record["exit"] = result.returncode
        stdout, stderr = result.stdout, result.stderr
    record["end_ns"] = time.monotonic_ns()

    # Byte capture preserves line endings, and surrogateescape keeps stray non-UTF-8 bytes reversible.
    record["stdout"] = stdout.decode("utf-8", errors="surrogateescape")
    record["stderr"] = stderr.decode("utf-8", errors="surrogateescape")
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--interface", required=True, type=interface_name, metavar="IFNAME")
    parser.add_argument("--peer-ip", required=True, type=ipaddress.IPv4Address, metavar="IPv4")
    parser.add_argument("--management-ip", required=True, type=ipaddress.IPv4Address, metavar="IPv4")
    parser.add_argument("--output", required=True, type=Path, metavar="NEW_DIRECTORY")
    args = parser.parse_args(argv)

    # An exclusive mkdir also refuses files and dangling symlinks at the destination.
    try:
        args.output.mkdir(mode=0o700)
    except OSError as error:
        parser.error(f"cannot create output directory: {error}")

    interface = args.interface
    peer_ip = str(args.peer_ip)
    management_ip = str(args.management_ip)
    commands = [
        ["ip", "-j", "-4", "route", "get", peer_ip],
        ["ip", "-j", "-4", "route", "get", management_ip],
        ["ip", "-j", "-d", "link", "show", "dev", interface],
        ["ip", "-j", "-s", "link", "show", "dev", interface],
        ["ethtool", "-i", interface],
        ["ethtool", interface],
        ["ethtool", "-S", interface],
    ]
    capture = {
        "interface": interface,
        "peer_ip": peer_ip,
        "management_ip": management_ip,
        **host_metadata(),
    }
    env = dict(os.environ, LC_ALL="C")
    records = [capture_command(command, env) for command in commands]
    complete = all(record["exit"] == 0 for record in records)
    capture["commands"] = records
    capture["complete"] = complete

    destination = args.output / "capture.json"
    temporary = args.output / ".capture.json.tmp"
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(capture, stream, indent=2)
            stream.write("\n")
        temporary.replace(destination)
    except OSError as error:
        print(f"Could not save capture to {destination}: {error}", file=sys.stderr)
        return 1

    if not complete:
        print(f"Capture incomplete. See {destination}.", file=sys.stderr)
    return 0 if complete else 1


if __name__ == "__main__":
    sys.exit(main())

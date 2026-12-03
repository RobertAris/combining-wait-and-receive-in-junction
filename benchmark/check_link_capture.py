"""Exercise the raw link-evidence collector without needing a physical port on the editing host."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

program = Path(__file__).resolve().with_name("capture_link.py")
with tempfile.TemporaryDirectory() as temporary:
    root = Path(temporary)
    binaries = root / "bin"
    binaries.mkdir()
    for name in ("ip", "ethtool"):
        tool = binaries / name
        tool.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$*\"\n"
            "if [ \"$1\" = -S ]; then printf 'rx_bytes_phy: 4053\\n'; fi\n"
            "if [ \"$1\" = -i ] && [ -n \"$FAIL_DRIVER\" ]; then echo unavailable >&2; exit 3; fi\n"
        )
        tool.chmod(0o755)
    env = dict(os.environ, PATH=os.pathsep.join([str(binaries), os.environ["PATH"]]), FAIL_DRIVER="")
    common = [sys.executable, str(program), "--interface", "lab0", "--peer-ip", "192.0.2.9",
              "--management-ip", "198.51.100.8"]
    expected = [
        ["ip", "-j", "-4", "route", "get", "192.0.2.9"],
        ["ip", "-j", "-4", "route", "get", "198.51.100.8"],
        ["ip", "-j", "-d", "link", "show", "dev", "lab0"],
        ["ip", "-j", "-s", "link", "show", "dev", "lab0"],
        ["ethtool", "-i", "lab0"], ["ethtool", "lab0"], ["ethtool", "-S", "lab0"]]
    good = root / "first"
    def invoke(path, env):
        return subprocess.run([*common, "--output", str(path)], capture_output=True, env=env)
    assert invoke(good, env).returncode == 0
    original = (good / "capture.json").read_bytes()
    capture = json.loads(original)
    assert capture["complete"] is True
    assert capture["interface"] == "lab0" and capture["peer_ip"] == "192.0.2.9"
    assert capture["management_ip"] == "198.51.100.8" and capture["node"]
    assert [r["argv"] for r in capture["commands"]] == expected
    for rec in capture["commands"]:
        assert rec["exit"] == 0 and rec["start_ns"] <= rec["end_ns"]
        assert rec["stdout"].startswith(" ".join(rec["argv"][1:])) and rec["stderr"] == ""
    assert "rx_bytes_phy: 4053" in capture["commands"][-1]["stdout"]
    assert invoke(good, env).returncode != 0 and (good / "capture.json").read_bytes() == original
    partial = root / "partial"
    assert invoke(partial, dict(env, FAIL_DRIVER="1")).returncode != 0
    failed = json.loads((partial / "capture.json").read_bytes())
    assert failed["complete"] is False and len(failed["commands"]) == len(expected)
    driver = next(r for r in failed["commands"] if r["argv"] == ["ethtool", "-i", "lab0"])
    assert driver["exit"] == 3 and "unavailable" in driver["stderr"]
    bad = root / "invalid"
    bad_command = common.copy()
    bad_command[bad_command.index("lab0")] = "../lo"
    assert subprocess.run([*bad_command, "--output", str(bad)], capture_output=True, env=env).returncode != 0
    assert not bad.exists()
print("Raw routes and port counters, command order and failure retention, no overwrite and invalid-interface rejection passed.")

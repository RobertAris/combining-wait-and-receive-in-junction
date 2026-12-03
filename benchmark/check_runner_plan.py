"""Verify launcher placement and matched workload arguments without contacting a host."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        case = dict(id="b1-native", block=1, variant="native", registered=64, active=8,
                    size=4096, rate=110, warmup=550, count=3300)
        study = dict(schema_version=1, purpose="development", backend="tap", seed=7,
                     cases=[case, dict(case, id="b1-wrapper", variant="wrapper"),
                            dict(case, id="b1-direct", variant="direct")])
        deployment = dict(study_key="dry-run", backend="tap", server_ssh="user@server.invalid",
                          client_ssh="user@client.invalid", server_root="/tmp/server-run",
                          client_root="/tmp/client-run", guest_ip="192.0.2.10",
                          server_config="/tmp/server-run/one.config", iokernel_pid=123,
                          client_cpu=3, base_port=18000, drain_seconds=3)
        (folder / "study.json").write_text(json.dumps(study))
        path = folder / "deploy.json"
        path.write_text(json.dumps(deployment))
        argv = [sys.executable, str(Path(__file__).with_name("run_study.py")), str(folder),
                "--deployment", str(path), "--dry-run"]
        plan = json.loads(subprocess.check_output(argv, text=True))
        assert len(plan) == 3
        for i, (trial, expected) in enumerate(zip(plan, study["cases"])):
            assert trial["id"] == expected["id"]
            s, c = trial["server_argv"], trial["client_argv"]
            assert "/tmp/server-run/bench/echo-server" in s
            assert s[s.index("--port")+1] == c[c.index("--port")+1] == str(18000+i)
            assert s[s.index("--mode")+1] == expected["variant"]
            for option in ["--registered","--size","--warmup","--count"]:
                assert s[s.index(option)+1] == c[c.index(option)+1] == str(case[option[2:]])
            assert c[c.index("--host")+1] == deployment["guest_ip"]
            assert c[c.index("--active")+1] == "8" and c[c.index("--rate")+1] == "110"
            tree = "native" if expected["variant"] == "native" else "baseline"
            assert f"/tmp/server-run/{tree}/build/junction/junction_run" in s
            config_index = s.index(deployment["server_config"])
            guest_separator = s.index("--", config_index + 1)
            expected_loaders = {f"--interpreter_path=/tmp/server-run/{tree}/install/bin/ld.so",
                                f"--glibc_path=/tmp/server-run/{tree}/install/lib/"}
            assert expected_loaders.issubset(s[config_index + 1:guest_separator])
            assert s[guest_separator + 1] == "/tmp/server-run/bench/echo-server"
        assert not (folder / "runs").exists()
        study.update(purpose="performance",backend="dpdk")
        deployment.update(backend="dpdk",client_ssh=deployment["server_ssh"])
        (folder / "study.json").write_text(json.dumps(study))
        path.write_text(json.dumps(deployment))
        assert subprocess.run(argv,capture_output=True).returncode != 0
    print("Variant placement, payload, counts, timing arguments and remote-free dry run passed.")

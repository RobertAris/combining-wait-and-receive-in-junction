"""Check the packing supervisor derivative without running it."""

import ast
import re
import subprocess
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path
from types import SimpleNamespace


PACKING = Path(__file__).resolve().parent
BASE = PACKING.parents[1] / "artifacts/extension-2026-12-02/burst/generated/host_policy.py"
EXPECTED_LINES = {
    b"def target_scheduling(policy, workers):\n":
        b"def target_scheduling(policy, workers, cpu):\n",
    b"    cpus = [4] if workers == 1 else [4, 5, 6, 7]\n":
        b"    cpus = [cpu]\n",
    b"    target = target_scheduling(a.foreground_policy, a.threads)\n":
        b"    target = target_scheduling(a.foreground_policy, a.threads, a.cpu)\n",
    b"            and a.cpu == 4\n":
        b"            and a.cpu in (4, 5, 6, 7) and a.threads == 1"
        b" and a.foreground_policy == 'other'\n",
}


class HostCheck(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.destination = Path(directory.name) / "derived.py"

    def generate(self, base=BASE):
        return subprocess.run(
            [sys.executable, str(PACKING / "make_host.py"), str(base), str(self.destination)],
            capture_output=True, text=True, timeout=10,
        )

    def test_exact_derivative_and_admission(self):
        base_lines = BASE.read_bytes().splitlines(keepends=True)
        for anchor in EXPECTED_LINES:
            self.assertEqual(base_lines.count(anchor), 1, anchor)
        result = self.generate()
        self.assertEqual(result.returncode, 0, result.stderr)
        source = self.destination.read_bytes()
        self.assertEqual(source, b"".join(EXPECTED_LINES.get(line, line) for line in base_lines))

        filename = str(self.destination)
        compile(source, filename, "exec")
        tree = ast.parse(source, filename)
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        admission_error = "invalid service instance, launch token, port, duration, CPU or threads"
        guard = next(
            node.test for node in functions["main"].body
            if isinstance(node, ast.If) and any(
                isinstance(part, ast.Constant) and part.value == admission_error
                for part in ast.walk(node)
            )
        )
        rejects = compile(ast.Expression(guard), filename, "eval")

        # Run only the pure guard and target function with Linux policy constants.
        scheduling = ast.Module(body=[functions["target_scheduling"]], type_ignores=[])
        scope = {"__builtins__": {"dict": dict}, "re": re,
                 "os": SimpleNamespace(SCHED_OTHER=0, SCHED_RR=2)}
        exec(compile(scheduling, filename, "exec"), scope)
        for cpu, threads, policy in product(range(3, 9), (1, 4), ("other", "rr")):
            with self.subTest(cpu=cpu, threads=threads, policy=policy):
                args = SimpleNamespace(instance="fixture", port=42000, seconds=12,
                                       launch_token="a" * 32, cpu=cpu, threads=threads,
                                       foreground_policy=policy)
                admitted = cpu in (4, 5, 6, 7) and threads == 1 and policy == "other"
                self.assertEqual(eval(rejects, scope, {"a": args}), not admitted)
                if admitted:
                    self.assertEqual(scope["target_scheduling"](policy, threads, cpu),
                                     {"policy": 0, "priority": 0, "cpus": [cpu]})

    def test_tampered_base(self):
        tampered = self.destination.with_name("tampered.py")
        tampered.write_bytes(BASE.read_bytes() + b"\n# changed\n")
        result = self.generate(tampered)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assertFalse(self.destination.exists())

    def test_existing_destination(self):
        self.destination.write_bytes(b"existing output\n")
        result = self.generate()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.destination.read_bytes(), b"existing output\n")

    def test_dangling_destination_symlink(self):
        missing = self.destination.with_name("missing.py")
        self.destination.symlink_to(missing)
        result = self.generate()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.destination.readlink(), missing)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()

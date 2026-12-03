"""Offline fixtures for the physical collector."""
import hashlib
import json
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True
import core_trace as trace


class Checks(unittest.TestCase):
    def test_commands(self):
        compile(trace.WORKLOAD, 'perf-workload', 'exec')
        for kind, event, extra, fields in (
            ('switches', 'sched:sched_switch', [], 'trace'),
            ('sample', 'cpu-clock:u', ['-F', '997', '--strict-freq', '--call-graph', 'fp'],
             'ip,sym,dso'),
        ):
            folder = Path('/trace') / kind
            cmd = trace.record_argv(kind, folder, Path('/trace/window.json'), 123)
            self.assertEqual(cmd, [
                '/usr/bin/perf', 'record', '--clockid', 'mono', '-a', '-C', '4', '-m', '256',
                '--no-buildid-cache', '-e', event, *extra, '-o', str(folder / 'perf.data'),
                '--', '/usr/bin/python3', '-c', trace.WORKLOAD, str(folder),
                '/trace/window.json', '123'])
            dec = trace.decode_argv(kind, folder)
            self.assertIn('--show-lost-events', dec)
            self.assertIn('--ns', dec)
            self.assertEqual(dec[dec.index('-F') + 1], 'comm,pid,tid,cpu,time,event,' + fields)
        with patch.object(trace.time, 'time', return_value=trace.LAUNCH):
            with self.assertRaisesRegex(ValueError, 'launch window'):
                trace.launch_guard(20)

    def test_window_counts_and_loss(self):
        window = dict(start_ns=51 * trace.NS, end_ns=71 * trace.NS)
        bounds = (50 * trace.NS, 72 * trace.NS)
        marks = {name: dict(pid=9, monotonic_ns=t) for name, t in
                 [('ready', bounds[0]), ('trace-start', window['start_ns']),
                  ('trace-end', window['end_ns'] + 1)]}
        rec = dict(spawned_ns=bounds[0], reaped_ns=bounds[1])
        trace.validate_markers(marks, rec, window)
        marks['trace-end']['monotonic_ns'] -= 2
        with self.assertRaisesRegex(ValueError, 'bracket'):
            trace.validate_markers(marks, rec, window)

        def counts(kind, rows):
            return trace.summarize(kind, rows, window, bounds, 7, float('inf'))

        switch = 'sched:sched_switch: prev_pid=7 prev_state=S ==> next_comm=bar next_pid=8'
        compact = 'sched:sched_switch: previous name:7 [120] S ==> swapper:0 [120]'
        verbose = 'sched:sched_switch: prev_pid=7 prev_state=S ==> next_comm=swapper next_pid=0'
        def switch_rows(event):
            return [f'previous name 1/7 [004] {t}.000000000: {event}' for t in (50, 51, 71)]
        self.assertEqual(counts('switches', switch_rows(compact)), counts('switches', switch_rows(verbose)))
        self.assertEqual(counts('switches', switch_rows(compact))['observed_tids'], [0, 7])
        rows = [f'task w space 1/7 [004] {t}.000000000: {switch}' for t in (50, 51, 71)]
        self.assertEqual(counts('switches', rows),
                         dict(before=1, inside=1, after=1, observed_tids=[7, 8]))
        pcs = ['task 1/7 [004] 51.000000000: cpu-clock:u: 7fe0 foo (/junction_run)',
               'task 1/7 [004] 51.000000001: cpu-clock:u: 7fe1 [unknown] ([unknown])']
        self.assertEqual(counts('sample', pcs),
                         dict(before=0, inside=2, after=0, observed_tids=[7], missing_symbol=1,
                              missing_dso=1, lc_samples=2, lc_missing_symbol=1))
        for loss in ('PERF_RECORD_LOST_SAMPLES 1', 'LOST 1 events'):
            with self.assertRaisesRegex(ValueError, 'lost'):
                counts('sample', pcs + [loss])
        with self.assertRaisesRegex(ValueError, 'CPU or clock'):
            counts('switches', [rows[0].replace('[004]', '[003]')])

    def test_two_recorders_finish_on_one_window(self):
        clock = [100 * trace.NS]

        def mark(folder, name, stamp):
            trace.save(folder / f'{name}.json', dict(pid=123, monotonic_ns=stamp))

        def spawn(argv, folder, name, record):
            record['spawned_ns'] = clock[0]
            mark(folder, 'ready', clock[0])
            return SimpleNamespace(folder=folder, wait=lambda timeout: 0)

        def exited(child):
            gate = child.folder.parent / 'window.json'
            if not gate.exists():
                return None
            window = json.loads(gate.read_text())
            if clock[0] < window['end_ns']:
                return None
            # Both markers can appear after the supervisor's previous poll.
            mark(child.folder, 'trace-start', window['start_ns'])
            mark(child.folder, 'trace-end', clock[0])
            (child.folder / 'perf.data').write_bytes(b'fixture')
            return SimpleNamespace(si_code=trace.os.CLD_EXITED, si_status=0)

        def sleep(seconds):
            clock[0] += round(seconds * trace.NS)

        with (tempfile.TemporaryDirectory() as folder,
              patch.object(trace, 'spawn', spawn), patch.object(trace, 'exited', exited),
              patch.object(trace, 'check_live'), patch.object(trace, 'group_signal') as kill,
              patch.object(trace, 'scan_cpu4', return_value={}),
              patch.object(trace.time, 'sleep', sleep),
              patch.object(trace.time, 'monotonic_ns', side_effect=lambda: clock[0]),
              patch.object(trace.time, 'time', return_value=trace.LAUNCH - 1)):
            result = dict(records={}, lc_start={}, ias_start={})
            trace.measure(Path(folder), 20, 'sample', result, lambda: False)
            window = result['window']
            self.assertEqual(window['end_ns'] - window['start_ns'], 20 * trace.NS)
            self.assertEqual(set(result['records']), {'switches', 'sample'})
            for rec in result['records'].values():
                self.assertEqual(rec['record']['exit'], 0)
                self.assertEqual(rec['markers']['trace-start']['monotonic_ns'], window['start_ns'])
            kill.assert_not_called()

    def test_host_and_process_guards(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            boot = root / 'sys/kernel/random/boot_id'
            boot.parent.mkdir(parents=True)
            boot.write_text('another-boot')
            pid = root / '9'
            pid.mkdir()
            fields = ['0'] * 37
            fields[0], fields[19] = 'S', '123'
            (pid / 'stat').write_text('9 (name with a ) sign) ' + ' '.join(fields))
            other = root / 'wrong'
            other.write_bytes(b'ELF fixture')
            (pid / 'exe').symlink_to(other)
            digest = hashlib.sha256(other.read_bytes()).hexdigest()
            with (patch.multiple(trace, PROC=root, ROOT=root),
                  patch.object(trace.os, 'geteuid', return_value=0)):
                with self.assertRaisesRegex(ValueError, 'wrong server boot'):
                    trace.guard(20)
                with self.assertRaisesRegex(ValueError, 'PID/TID drift'):
                    trace.live(pid, 122)
                with self.assertRaisesRegex(ValueError, 'wrong executable path'):
                    trace.executable(pid, root / trace.RUNTIME, digest)
                self.assertEqual(trace.executable(pid, other, digest)['inode'], other.stat().st_ino)
                with self.assertRaisesRegex(ValueError, 'wrong file hash'):
                    trace.executable(pid, other, '0' * 64)
                # A BE leader may first become visible after the window opens.
                with patch.object(trace.os, 'sched_getaffinity', return_value={4}, create=True):
                    self.assertFalse(trace.scan_cpu4({'tgid': 11})['tasks'][0]['be_argv_candidate'])
                    exe = pid / 'exe'
                    exe.unlink()
                    exe.symlink_to(root / trace.RUNTIME)
                    argv = [str(root / trace.RUNTIME), *['opt'] * 6, '--port=46', '--',
                            str(root / 'followup/verified_compress_stream'), '22', '-']
                    (pid / 'cmdline').write_bytes('\0'.join(argv).encode() + b'\0')
                    (pid / 'task').mkdir()
                    (pid / 'task/9').symlink_to(pid, target_is_directory=True)
                    scanned = trace.scan_cpu4({'tgid': 11})['tasks'][0]
                    self.assertTrue(scanned['be_argv_candidate'])
                    self.assertEqual(scanned['threads'][0]['start_ticks'], 123)
                    cursor = {}
                    entries = []
                    # Advance the same directory stream one entry at a time.
                    for _ in range(12):
                        result = trace.scan_cpu4({'tgid': 11}, cursor, limit=1)
                        entries.extend(result['tasks'])
                        if not result['truncated']:
                            break
                    self.assertNotIn('entries', cursor)
                    matches = [r for r in entries if r['be_argv_candidate']]
                    self.assertEqual(len(matches), 1)
                    self.assertEqual(matches[0]['threads'][0]['start_ticks'], 123)
                    self.assertFalse(matches[0]['threads_truncated'])
                    (pid / 'stat').unlink()
                    self.assertFalse(trace.scan_cpu4({'tgid': 11})['tasks'])
        cmd = [str(trace.ROOT / trace.IOKERNEL), *trace.IAS]
        self.assertEqual(trace.scheduler_mode(cmd), 'default')
        self.assertEqual(trace.scheduler_mode(cmd + ['noidlefastwake']), 'noidlefastwake')
        with self.assertRaisesRegex(ValueError, 'wrong IAS'):
            trace.scheduler_mode(cmd + ['noidlefastwake'] * 2)

    def test_failed_record_archives_exit(self):
        def spawn(argv, stream, name, record):
            (stream / 'perf.data').write_bytes(b'partial')
            record.update(argv=argv, pid=37)
            return SimpleNamespace(pid=37, wait=lambda timeout: 19)

        with (tempfile.TemporaryDirectory() as directory,
              patch.object(trace, 'spawn', side_effect=spawn),
              patch.object(trace, 'exited', return_value=SimpleNamespace(
                  si_code=trace.os.CLD_EXITED, si_status=19)),
              patch.object(trace, 'group_signal') as kill,
              patch.object(trace.time, 'sleep'),
              patch.object(trace.time, 'time', return_value=trace.LAUNCH - 1),
              patch.object(trace, 'foreground', return_value={}),
              patch.object(trace, 'scheduler', return_value={})):
            folder = Path(directory)
            with self.assertRaisesRegex(ValueError, 'exited early or failed'):
                trace.collect(folder, 8, 20, 20, 'switches', lambda: False)
            receipt = json.loads((folder / 'receipt.json').read_text())
            self.assertFalse(receipt['ok'])
            self.assertEqual(receipt['records']['switches']['record']['exit'], 19)
            self.assertEqual((folder / 'switches/perf.data').read_bytes(), b'partial')
            self.assertEqual([c.args[1] for c in kill.call_args_list],
                             [signal.SIGTERM, signal.SIGKILL])


if __name__ == '__main__':
    unittest.main()

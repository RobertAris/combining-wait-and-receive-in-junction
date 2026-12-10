#!/usr/bin/env python3
"""Conservative attribution of the verified fixed-period echo leaf samples."""
import argparse
from collections import Counter, defaultdict
import csv
from hashlib import sha256, file_digest
import json
from pathlib import Path
import struct
import subprocess


CATEGORIES = ('readiness', 'copy', 'tcp', 'scheduling', 'other', 'unresolved', 'non_user')
ACTIVE_ARM = {'direct': 'baseline', 'wrapper': 'baseline', 'native': 'native'}
REPLAY = 'profile-period-independent-audit/receipt.json'
USER = 'U'


def check(test, explanation):
    if not test:
        raise ValueError(explanation)


def load(path):
    return json.loads(path.read_text())


def hash_file(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def payload_without_timestamp(receipt):
    return {key: value for key, value in receipt.items() if key != 'utc'}


class Elf:
    """Read the note, executable load segments and symbol sizes of the archived ELF."""

    def __init__(self, path, selected):
        data = path.read_bytes()
        where = str(path)
        check(data[:7] == b'\x7fELF\x02\x01\x01', f'{where}: ELF64 little endian required')
        self.sha = sha256(data).hexdigest()
        poff, soff = struct.unpack_from('<QQ', data, 32)
        psize, pnum, ssize, snum, strings = struct.unpack_from('<HHHHH', data, 54)
        check((psize, ssize) == (56, 64), f'{where}: unexpected ELF header sizes')
        self.exec_segments = []
        for index in range(pnum):
            kind, flags, offset, address, _, nbytes = struct.unpack_from('<IIQQQQ', data, poff + index * psize)
            if kind == 1 and flags & 1:
                self.exec_segments.append((offset, address, nbytes))
        headers = [struct.unpack_from('<IIQQQQIIQQ', data, soff + i * ssize) for i in range(snum)]
        strings_header = headers[strings]
        name_bytes = data[strings_header[4]:strings_header[4] + strings_header[5]]
        sections = {name_bytes[h[0]:].split(b'\0', 1)[0].decode(): data[h[4]:h[4] + h[5]] for h in headers}
        note = sections['.note.gnu.build-id']
        name_size, desc_size, kind = struct.unpack_from('<III', note)
        check((name_size, desc_size, kind) == (4, 20, 3) and note[12:16] == b'GNU\0', f'{where}: invalid build-ID note')
        self.build_id = note[16:36].hex()
        self.text_sha = sha256(sections['.text']).hexdigest()
        self.exec_sha = [sha256(data[offset:offset + size]).hexdigest() for offset, _, size in self.exec_segments]
        self.range_by_name = defaultdict(set)
        self.symbol_text_sha = {}
        if selected:
            sizes = defaultdict(set)
            for _, info, _, index, address, size in struct.iter_unpack('<IBBHQQ', sections['.symtab']):
                if info & 0xf == 2 and index > 0 and size > 0:
                    sizes[address].add(size)
            names = subprocess.run(['nm', '-C', str(path)], capture_output=True, text=True, check=True).stdout
            for line in names.splitlines():
                fields = line.split(maxsplit=2)
                if len(fields) == 3 and fields[1] in 'tTwWiI' and fields[2] in selected:
                    address = int(fields[0], 16)
                    self.range_by_name[fields[2]].update((address, address + length) for length in sizes[address])
            for name, ranges in self.range_by_name.items():
                pieces = []
                for start, end in sorted(ranges):
                    for off, va, size in self.exec_segments:
                        if va <= start < end <= va + size:
                            pieces.append(sha256(data[off + start - va:off + end - va]).hexdigest())
                self.symbol_text_sha[name] = pieces

    def matches(self, symbol, file_offset):
        for offset, va, size in self.exec_segments:
            if offset <= file_offset < offset + size:
                addr = va + (file_offset - offset)
                if any(lo <= addr < hi for lo, hi in self.range_by_name.get(symbol, ())):
                    return True
        return False

    def evidence(self):
        return dict(sha256=self.sha, gnu_build_id=self.build_id, text_section_sha256=self.text_sha,
                    executable_pt_load_sha256=self.exec_sha, symbol_text_sha256=self.symbol_text_sha)


def capture_metadata(path, pid):
    """Read the GNU build-ID feature and synthetic executable MMAP2 records."""
    data = path.read_bytes()
    check(data[:8] == b'PERFILE2', f'{path}: invalid magic')
    offset, size = struct.unpack_from('<QQ', data, 40)
    end = offset + size
    features = int.from_bytes(data[72:104], 'little')
    check(features & 4 != 0, f'{path}: missing build-ID feature')
    feature_index = (features & 3).bit_count()
    begin, length = struct.unpack_from('<QQ', data, end + feature_index * 16)
    check(begin >= end and begin + length <= len(data), f'{path}: invalid build-ID feature bounds')
    build_ids = {}
    at = begin
    while at < begin + length:
        kind, misc, n = struct.unpack_from('<IHH', data, at)
        record = data[at + 8:at + n]
        check(kind == 0 and misc & 0x8000 and n > 36 and at + n <= begin + length,
              f'{path}: unsupported build-ID record')
        check(record[24] == 20, f'{path}: expected 20-byte GNU build ID')
        name = record[28:].split(b'\0', 1)[0].decode()
        build_id = record[4:24].hex()
        check(build_ids.setdefault(name, build_id) == build_id, f'{path}: conflicting build IDs for {name}')
        at += n
    mappings = defaultdict(set)
    at = offset
    while at < end:
        kind, misc, n = struct.unpack_from('<IHH', data, at)
        check(8 <= n <= end - at, f'{path}: invalid record')
        if kind == 10 and misc & 7 == 2:
            record = data[at + 8:at + n]
            tgid, _, start, width, page = struct.unpack_from('<IIQQQ', record)
            if tgid == pid:
                name = record[64:].split(b'\0', 1)[0].decode()
                protections = struct.unpack_from('<I', record, 56)[0]
                if protections & 4:
                    mappings[name].add((start, start + width, page))
        at += n
    return build_ids, mappings


def rows(path):
    with path.open() as stream:
        for line in stream:
            if not line.strip():
                continue
            p, mode, timestamp, period, ip, site = line.split(maxsplit=5)
            seconds, nanos = timestamp.rstrip(':').split('.')
            symbol, dso = site.strip()[:-1].rsplit(' (', 1)
            yield int(p.split('/')[0]), mode, int(seconds) * 10**9 + int(nanos), int(period), int(ip, 16), symbol, dso


def verified_ip(symbol, pc, mappings, dso, elf):
    offsets = {pos + pc - start for start, stop, pos in mappings[dso] if start <= pc < stop}
    return len(offsets) == 1 and elf.matches(symbol, offsets.pop())


def inspect(capture, role, pid, bounds, previous, known, mixed):
    perf = capture / f'{role}.perf.data'
    decoded = capture / f'{role}.samples.txt'
    observed_ids, mappings = capture_metadata(perf, pid)
    matched = {dso: item for dso, item in known.items() if observed_ids.get(dso) == item[0].build_id}
    for dso in (dso for dso in known if dso in observed_ids):
        check(dso in matched and mappings[dso], f'{perf}: verified DSO changed or has no executable mapping: {dso}')
    check(matched, f'{perf}: expected an archived mapped ELF')
    samples = Counter()
    periods = Counter()
    symbols = Counter()
    why = Counter()
    unknown = Counter()
    excluded = Counter()
    for tgid, mode, when, period, pc, symbol, dso in rows(decoded):
        if tgid != pid or not bounds[0] < when < bounds[1]:
            key = 'foreign' if tgid != pid else 'outside'
            excluded[key, 'samples'] += 1
            excluded[key, 'period'] += period
            continue
        if '[unknown]' in (symbol, dso):
            unknown['samples'] += 1
            unknown['period'] += period
        if role == 'iokernel':
            category, reason = ('user', 'reported separately') if mode == USER else ('non_user', 'raw privilege')
        elif mode != USER:
            category, reason = 'non_user', 'raw privilege'
        elif '[unknown]' in (symbol, dso):
            category, reason = 'unresolved', 'unknown symbol or DSO'
        elif dso not in matched:
            category, reason = 'unresolved', 'no archived ELF match for DSO'
        else:
            elf, rules = matched[dso]
            if symbol in rules:
                if verified_ip(symbol, pc, mappings, dso, elf):
                    category, reason = rules[symbol], 'exact ELF symbol/IP'
                else:
                    category, reason = 'unresolved', 'exact symbol or IP not corroborated'
            elif symbol in mixed:
                category, reason = 'unresolved', 'mixed-role or PLT leaf'
            else:
                category, reason = 'unresolved', 'outside narrow exact allowlist'
        samples[category] += 1
        periods[category] += period
        if category == 'unresolved':
            why[reason] += 1
        symbols[category, reason, dso, symbol, 'samples'] += 1
        symbols[category, reason, dso, symbol, 'period'] += period
    check(sum(samples.values()) == previous['samples'] and sum(periods.values()) == previous['period'],
          f'{perf}: interior samples/periods disagree with raw verifier')
    check(samples['non_user'] == previous['non_user_samples'] and periods['non_user'] == previous['non_user_period'],
          f'{perf}: non-user disagrees with raw verifier')
    check(unknown['samples'] == previous['unknown_samples'] and unknown['period'] == previous['unknown_period'],
          f'{perf}: unknown-location accounting disagrees with raw verifier')
    check(all(excluded[where, metric] == previous[f'{where}_{metric}'] for where in ('outside', 'foreign')
              for metric in ('samples', 'period')), f'{perf}: outside/foreign counts differ')
    categories = CATEGORIES if role == 'runtime' else ('user', 'non_user')
    return (dict(samples={cat: samples[cat] for cat in categories}, periods={cat: periods[cat] for cat in categories},
                 unknown_legacy_inclusive=dict(unknown), runtime_user_unresolved_reasons=dict(why),
                 perf_sha256=hash_file(perf), decoded_sha256=hash_file(decoded),
                 captured_build_ids=observed_ids, verified_build_ids={dso: item[0].build_id for dso, item in matched.items()}),
            symbols)


def request_bounds(profile, run, window):
    data = {v['seq']: v for v in map(json.loads, (profile/'witness/witness.jsonl').read_text().splitlines())}
    low = data[window['lo_seq']]
    high = data[window['hi_seq']]
    check((low['server_ns'], high['server_ns']) == (window['lo_ns'], window['hi_ns']), 'request-window mismatch')
    lo_before, lo_after = (low[k] for k in ('client_before_ns', 'client_after_ns'))
    hi_before, hi_after = (high[k] for k in ('client_before_ns', 'client_after_ns'))
    check(lo_before <= lo_after < hi_before <= hi_after, 'overlapping endpoint brackets')
    definite = possible = entirely = total = 0
    with (run/'client/requests.csv').open(newline='') as stream:
        for request in csv.DictReader(stream):
            if request['phase'] != 'measure':
                continue
            check(request['status'] == 'ok', f'{run}: invalid measured request')
            complete = int(request['complete_ns'])
            release = int(request['release_ns'])
            definite += lo_after < complete < hi_before
            possible += lo_before <= complete <= hi_after
            entirely += lo_after < release <= complete < hi_before
            total += 1
    check(0 < entirely <= definite <= possible <= total, f'{run}: impossible request brackets')
    return dict(definite_validated_completions=definite, possible_validated_completions=possible,
                definite_full_request_intervals=entirely, full_trial_validated=total,
                lower_endpoint_client_ns=[lo_before,lo_after], upper_endpoint_client_ns=[hi_before,hi_after],
                requests_csv_sha256=hash_file(run/'client/requests.csv'))


def write_table(path, records):
    with path.open('x', newline='') as output:
        writer = csv.DictWriter(output, fieldnames=list(dict.fromkeys(key for row in records for key in row)))
        writer.writeheader()
        writer.writerows(records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pair', type=Path)
    parser.add_argument('raw_replay', type=Path)
    parser.add_argument('rules', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    pair = args.pair.resolve()
    catalog_path = pair/'network-symbols/catalog.json'
    catalog = load(catalog_path)
    replay = load(args.raw_replay)
    replay_payload = payload_without_timestamp(replay)
    check(replay_payload == payload_without_timestamp(load(pair/REPLAY)), 'raw replay differs from frozen receipt')
    check(hash_file(catalog_path) == replay['catalog_sha256'], 'catalog hash differs from raw replay')
    kit = pair.parent/'morning/evening/runtime-portable-v2.tar.zst'
    check(hash_file(kit) == catalog['archive_sha256'], 'runtime archive hash differs from catalog')
    rules = load(args.rules)
    classify = {}
    for group in ('junction_run', 'guest_libc'):
        mapping = classify[group] = {}
        for category in CATEGORIES[:5]:
            for symbol in rules[group][category]:
                check(symbol not in mapping and symbol not in rules['mixed_examples'], f'ambiguous allowlist entry {symbol}')
                mapping[symbol] = category
    root = args.output.resolve()
    root.mkdir()
    members = {arm: {'junction_run': f'{arm}/build/junction/junction_run', 'guest_libc': f'{arm}/install/lib/libc.so.6'}
               for arm in ('baseline', 'native')}
    iokernel_part = 'baseline/lib/caladan/iokerneld'
    archive_members = [member for group in members.values() for member in group.values()] + [iokernel_part]
    binaries = root/'archive'
    binaries.mkdir()
    subprocess.run(['tar', '--zstd', '-xf', str(kit), '-C', str(binaries), *archive_members], check=True)
    images = {arm: {group: Elf(binaries/member, classify[group]) for group, member in files.items()}
              for arm, files in members.items()}
    io_elf = Elf(binaries/iokernel_part, ())
    for arm, image in images.items():
        check(image['junction_run'].sha == catalog['images'][arm]['elf_sha256'], f'{arm}: runtime archive SHA')
        check(all(image['guest_libc'].range_by_name[name] for name in ('__memmove_avx_unaligned', '__memmove_avx_unaligned_erms')),
              f'{arm}: expected libc copy symbols in ELF')
    manifest = dict(rule_sha256=hash_file(args.rules), verifier_sha256=hash_file(pair/'profile-period-independent-audit/audit_d32.py'),
                    frozen_raw_receipt_sha256=hash_file(pair/REPLAY), replay_checks={'raw_replay_payload_sha256': sha256(json.dumps(replay_payload, sort_keys=True).encode()).hexdigest(),
                    'producer_mirror_file_checks': replay['producer_mirror_files'],
                    'capture_mirror_file_checks': replay['capture_mirror_files']},
                    catalog_sha256=hash_file(catalog_path), runtime_archive_sha256=catalog['archive_sha256'],
                    archived_images={arm: {group: elf.evidence() for group, elf in group.items()} for arm, group in images.items()},
                    archived_iokernel=io_elf.evidence(), cases=[])
    wide = []
    leaves = []
    for previous in replay['cases']:
        study = previous['study']
        case = previous['case']
        case_id = case['id']
        arm = ACTIVE_ARM[case['variant']]
        check(previous['elf_sha256'] == images[arm]['junction_run'].sha, f'{case_id}: unexpected ELF by arm')
        study_path = pair/'studies'/study
        profile = study_path/'profiles'/case_id
        run = study_path/'runs'/case_id
        capture = profile/'capture'
        ctx = load(capture/'processes.json')
        window = load(profile/'window.json')
        bounds = [window['lo_ns'], window['hi_ns']]
        check(bounds == previous['bounds'] and window['elapsed_ns'] == bounds[1] - bounds[0], f'{case_id}: captured bounds')
        requests = request_bounds(profile, run, window)
        check(requests['full_trial_validated'] == case['count'], f'{case_id}: denominator completeness')
        host = load(run/'server/host.json')
        runtime_paths = catalog['images'][arm]['dso_paths']
        known_runtime = {dso: (images[arm]['junction_run'], classify['junction_run']) for dso in runtime_paths}
        known_runtime.update({dso.split('/build/', 1)[0]+'/install/lib/libc.so.6':
                              (images[arm]['guest_libc'], classify['guest_libc']) for dso in runtime_paths})
        scheduler = load(study_path/'scheduler-identity.json')
        known_iokernel = {dso: (io_elf, {}) for dso in (scheduler['exe'], host['network_exe'])}
        status = dict(study=study, case=case, bounds_server_ns=bounds, window_sha256=hash_file(profile/'window.json'),
                      witness_rows_sha256=hash_file(profile/'witness/witness.jsonl'),
                      client_reply_denominator_bounds=requests, roles={})
        for role, trusted_objects in (('runtime', known_runtime), ('iokernel', known_iokernel)):
            check(ctx[role]['pid'] == ctx[role]['tgid'] and ctx[role]['pid'] > 0, f'{case_id}: profiler PID')
            original = previous['roles'][role]
            result, found = inspect(capture, role, ctx[role]['pid'], bounds, original['interior'], trusted_objects,
                                    rules['mixed_examples'])
            check(result['perf_sha256'] == previous['capture_mirror_sha256'][f'{role}.perf.data'] and
                  result['decoded_sha256'] == previous['capture_mirror_sha256'][f'{role}.samples.txt'],
                  f'{case_id}: bytes differ from verified producer mirrors')
            if role == 'runtime':
                check(set(elf.build_id for elf in images[arm].values()) <= set(result['verified_build_ids'].values()),
                      f'{case_id}: runtime and guest libc identities must both match')
                check(all(result['periods'][key] == count * 200003 for key, count in result['samples'].items()),
                      f'{case_id}: fixed period mismatch in category')
            status['roles'][role] = dict(**result, ticks=original['ticks'], attributes=original['attributes'])
            user_period = sum(value for key, value in result['periods'].items() if key != 'non_user')
            line = dict(study=study, case_id=case_id, variant=case['variant'], size=case['size'],
                        registered=case['registered'], active=case['active'], offered_rate=case['rate'], role=role,
                        server_window_s=window['elapsed_ns']/10**9, low_client_replies=requests['definite_validated_completions'],
                        high_client_replies=requests['possible_validated_completions'], full_trial_replies=case['count'],
                        sampled_interior=sum(result['samples'].values()), sampled_period_interior=sum(result['periods'].values()),
                        sampled_user_period=user_period, non_user_period=result['periods']['non_user'],
                        non_user_samples=result['samples']['non_user'], clock_id=original['attributes']['clock_id'],
                        frequency_mode=original['attributes']['frequency_mode'],
                        configured_period_or_frequency=original['attributes']['period_or_frequency'])
            if role == 'runtime':
                for label in CATEGORIES[:-1]:
                    nperiod = result['periods'][label]
                    line.update({f'{label}_samples': result['samples'][label], f'{label}_period': nperiod,
                                 f'{label}_share_of_user_pct': 100*nperiod/user_period,
                                 f'{label}_sampled_user_period_per_client_reply_low': nperiod/requests['possible_validated_completions'],
                                 f'{label}_sampled_user_period_per_client_reply_high': nperiod/requests['definite_validated_completions']})
            wide.append(line)
            for (category, reason, dso, symbol, metric), count in sorted(found.items()):
                if metric == 'samples':
                    leaves.append(dict(study=study, case_id=case_id, role=role, category=category, reason=reason,
                                       dso=dso, symbol=symbol, samples=count,
                                       period=found[category, reason, dso, symbol, 'period']))
        manifest['cases'].append(status)
    check(len(wide) == 24 and len({c['case']['id'] for c in manifest['cases']}) == 12, 'capture count')
    write_table(root/'categories.csv', wide)
    write_table(root/'exact-leaf-counts.csv', leaves)
    with (root/'analysis.json').open('x') as output:
        json.dump(manifest, output, indent=2)
        output.write('\n')
    print(f'Validated {len(wide)//2} runtime and {len(wide)//2} iokernel profiles; partitioned {sum(v["sampled_interior"] for v in wide):,} interior samples.')


if __name__ == '__main__':
    main()

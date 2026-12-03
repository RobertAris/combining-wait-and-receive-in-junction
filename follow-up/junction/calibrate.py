"""Resume complete calibration cells and retry only the verified guest-exit observation race."""
import json
import tarfile
import time
from study import OUT, PORT, check_live, dump, measure, phase, raw, service, verified_den

MODES = ['fast10', 'slow50', 'slow100', 'slow120', 'slow150']


def exit_race(name):
    path = raw / 'ias' / 'guests' / name / 'evidence.tar.gz'
    if not path.is_file():
        return False
    with tarfile.open(path) as archive:
        receipt = json.load(archive.extractfile('./receipt.json'))
    return (receipt['reason'] == 'live_verification_failed'
            and receipt.get('error') == 'unexpected live worker argv'
            and receipt.get('returncode') == 0 and receipt.get('work')
            and not receipt.get('cleanup_error') and not receipt.get('work_error'))


def run():
    check_live()
    progress = OUT / 'cal-progress-hi2.json'
    records = json.loads((progress if progress.exists() else OUT / 'cal-progress-hi1.json').read_text())
    for block in (4, 5, 6):
        order = (block - 1) % len(MODES)
        for mode in MODES[order:] + MODES[:order]:
            closed = [r for r in records if r['block'] == block and r['mode'] == mode]
            if len(closed) == 2 and all((raw / 'ias/guests' / r['ded'] / 'exit.json').exists() for r in closed):
                continue
            for attempt in range(1, 4):
                tag = f'jf-cal-hi2-b{block}-{mode}-r{attempt}'
                if (raw / 'services' / tag).exists() or (raw / 'ias/guests' / (tag + '-ded')).exists():
                    continue
                guest_id = tag + '-ded'
                rows = []
                try:
                    with phase(mode):
                        if block % 2:
                            verified_den(guest_id, mode)
                        with service('junction', tag, PORT, seconds=600, junction_profile=mode) as epoch:
                            for co in ([False, True] if block % 2 else [True, False]):
                                name = tag + '-4000-' + ('co' if co else 'alone')
                                if co:
                                    guest_id = name
                                measure(name, mode, epoch, 4000, 77700 + block, co)
                                rows.append(dict(case=name, epoch=epoch.name, mode=mode, rate=4000, co=co,
                                                 block=block, ded=tag + '-ded', stage='calibration'))
                        if not block % 2:
                            guest_id = tag + '-ded'
                            verified_den(guest_id, mode)
                except RuntimeError as exc:
                    if not exit_race(guest_id):
                        raise
                    dump(OUT / (tag + '-excluded.json'), dict(when=time.time(), case=guest_id, infrastructure=str(exc)))
                    continue
                records += rows
                dump(progress, records)
                print(tag, flush=True)
                break
            else:
                raise RuntimeError(f'Incomplete calibration cell {block} {mode}')
    dump(OUT / 'cal-hi2.json', records)


if __name__ == '__main__':
    run()

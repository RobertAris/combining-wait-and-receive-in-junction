"""Replay the service study offline in a new directory and compare the archived outputs."""
import argparse
import ast
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parents[2]
E=Path('artifacts/extension-2026-12-02')
B=E/'burst'
CACHE=E/'memcached-waitrecv'
DIAGNOSTIC=re.compile(r'runs/(usr-diagnostic-r[0-9]+-s[0-9]+)/diagnostic\.json')
MISSING_FILE=re.compile(r"(\[Errno 2\] No such file or directory: )(['\"].*['\"])")

def digest(path):
    with path.open('rb') as src:return hashlib.file_digest(src,'sha256').hexdigest()

def clone_tree(source,target):
    # The private archive contains regular files. Refuse links in live source
    # trees too, so a producer's writes cannot follow a link out of the copy.
    no_links(source)
    for folder, dirs, files in os.walk(source, onerror=raise_error):
        for name in (*dirs, *files):
            no_links(Path(folder)/name)
    if sys.platform=='darwin':
        # APFS clone-on-write prevents replay writes from changing the archived source.
        copied=subprocess.run(['cp','-cR',str(source),str(target)])
        if copied.returncode==0:return
        if target.exists():raise RuntimeError('partial input clone '+str(target))
    shutil.copytree(source,target,symlinks=True,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))

def raise_error(error):
    raise error

def no_links(path):
    if path.is_symlink():
        raise ValueError('symlink in replay input: '+str(path))

def diagnostic_stages(step):
    # Bind the capture list to the published display, even if an entire run
    # directory or one of its derived artifacts is missing from the release.
    display=json.loads((ROOT/step['diagnostic_manifest']).read_text())
    tags=sorted(match[1] for path in display['source_sha256']
                if (match:=DIAGNOSTIC.fullmatch(path)))
    if not tags:
        raise ValueError('no published cache diagnostic captures')
    for tag in tags:
        yield dict(name=tag,argv=[*step['argv'],tag],
                   expected=[CACHE/'runs'/tag/path for path in step['expected']])

def replay_layout_probe():
    sys.path.insert(0, str(ROOT / 'follow-up/waitrecv-service'))
    from results import score

    # The frozen contract lives inside the physical layout_probe.run().
    contract = dict(
        rate=200000, mode='stock', layout_orders=[[12, 8], [8, 12]], seeds=[93721, 93722],
        criterion='Both 12-core runs must validate all operations and meet the existing 0.99 full-write '
                  'pacing gate, then a 300k pilot is eligible.',
    )
    path = ROOT / CACHE / 'layout-probe/plan.json'
    plan = json.loads(path.read_text())
    if plan != contract:
        raise ValueError('sender layout probe plan differs from the frozen contract')
    rows = []
    for block, (order, seed) in enumerate(zip(plan['layout_orders'], plan['seeds'], strict=True), 1):
        paired_schedule = None
        for shards in order:
            tag = f'pace200-b{block}-n{shards}'
            row = score(tag)
            identity = (row['tag'], row['seed'], row['shards'], row['mode'], row['rate'])
            if identity != (tag, seed, shards, plan['mode'], plan['rate']):
                raise ValueError('inconsistent sender layout probe: ' + tag)
            if not row['start'] < row['end'] or (rows and not rows[-1]['end'] < row['start']):
                raise ValueError('sender layout probe ran out of order: ' + tag)
            if paired_schedule is not None and row['schedule'] != paired_schedule:
                raise ValueError('arrival schedule changed with layout: ' + tag)
            paired_schedule = row['schedule']
            rows.append(row)
    passed = all(row['clean'] and row['achieved_fraction'] >= .98 for row in rows if row['shards'] == 12)
    return dict(plan=digest(path), rows=rows, passed=passed)

def local_error(message, root):
    # Tolerate relocation only in designated error fields that have an OS
    # missing-file message for the evidence tree. Remote paths stay literal.
    if not isinstance(message,str) or not (match:=MISSING_FILE.fullmatch(message)):
        return message
    try:
        path=Path(ast.literal_eval(match[2]))
    except (SyntaxError,ValueError,TypeError):
        return message
    if match[2] != repr(str(path)) or not path.is_absolute() or '..' in path.parts or not path.is_relative_to(root):
        return message
    rel=path.relative_to(root)
    if not (rel.is_relative_to(B) or rel.is_relative_to(CACHE)):
        return message
    return match[1]+repr(rel.as_posix())

def unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key: '+key)
        result[key] = value
    return result


DECODER = json.JSONDecoder(object_pairs_hook=unique_json)
JSON_SPACE = re.compile(r'[ \t\r\n]*')
CSV_FIELD = re.compile(r'("(?:[^"]|"")*"|[^",\r\n]*)(,|\r\n|\r|\n|$)')


def json_spans(text, position, *, object_fields):
    """Yield decoded collection values and their original token offsets."""
    closing = '}' if object_fields else ']'
    position = JSON_SPACE.match(text, position+1).end()
    while text[position] != closing:
        if object_fields:
            key, end = DECODER.raw_decode(text, position)
            colon = JSON_SPACE.match(text, end).end()
            position = JSON_SPACE.match(text, colon+1).end()
        else:
            key = None
        value, end = DECODER.raw_decode(text, position)
        yield key, value, (position, end)
        position = JSON_SPACE.match(text, end).end()
        if text[position] == ',':
            position = JSON_SPACE.match(text, position+1).end()


def csv_spans(text):
    """Yield the original field offsets, including any CSV field quotes."""
    position = 0
    while position < len(text):
        row = []
        while True:
            match = CSV_FIELD.match(text, position)
            if match is None:
                raise ValueError('invalid CSV field')
            row.append(match.span(1))
            position = match.end()
            if match[2] != ',':
                break
        yield row


def normalized_errors(path, field, root):
    # Keep every original byte except the eligible OS error's path literal.
    # Parse first to reject malformed inputs and conflicting object members.
    text = path.read_bytes().decode('utf-8')
    if path.suffix == '.csv':
        header, *rows = csv.reader(io.StringIO(text, newline=''), strict=True)
        fields = csv_spans(text)
        next(fields)
        if len(set(header)) != len(header):
            raise ValueError('duplicate CSV header')
        index = header.index(field)
        locations = []
        for row, spans in zip(rows, fields, strict=True):
            if len(row) != len(header) or len(spans) != len(row):
                raise ValueError('CSV row differs from header')
            locations.append((row[index], spans[index]))
        encode = lambda value: value.replace('"', '""')
    else:
        section, key = field.split('.')
        document = DECODER.decode(text)
        if not isinstance(document[section], list):
            raise ValueError('relocatable JSON section is not a list')
        root_start = JSON_SPACE.match(text).end()
        start, = (span[0] for k, _, span in json_spans(text, root_start, object_fields=True) if k == section)
        locations = []
        for _, value, (item_start, _) in json_spans(text, start, object_fields=False):
            if not isinstance(value, dict):
                raise ValueError('relocatable JSON entry is not an object')
            locations.extend((v, span) for k, v, span in json_spans(text, item_start, object_fields=True) if k == key)
        encode = lambda value: json.dumps(value)[1:-1]

    edits = []
    for original, (start, end) in locations:
        normalized = local_error(original, root)
        if normalized == original:
            continue
        old = MISSING_FILE.fullmatch(original)
        new = MISSING_FILE.fullmatch(normalized)
        token = text[start:end]
        # Check the whole message representation, then replace only its path.
        # Quoting, keys, field delimiters and whitespace elsewhere stay literal.
        encoded_error, encoded_path = encode(original), encode(old[2])
        if path.suffix == '.csv' and not token.startswith('"'):
            encoded_error, encoded_path = original, old[2]
            replacement = new[2]
        else:
            replacement = encode(new[2])
        if token not in (encoded_error, '"'+encoded_error+'"'):
            raise ValueError('unexpected encoding of relocatable file error')
        path_end = end - int(token.startswith('"'))
        path_start = path_end - len(encoded_path)
        if text[path_start:path_end] != encoded_path:
            raise ValueError('relocatable file error path was not preserved')
        edits.append((path_start, path_end, replacement))
    if not edits:
        return None
    for start, end, replacement in reversed(edits):
        text = text[:start]+replacement+text[end:]
    return text.encode('utf-8')


def replay_smt_smoke():
    sys.path.insert(0, str(ROOT/'follow-up/junction'))
    import smt_operator as smt

    def read(path):
        return DECODER.decode(path.read_bytes().decode('utf-8'))

    name = 'jf-smt-feasibility'
    mode, block, seed = 'smt', 1, 79790
    profile = read(smt.PROFILE)
    profile_sha = digest(smt.PROFILE)
    if (profile['stock_elf'] != smt.STOCK or profile['argv'] != smt.expected(mode)
            or profile['bitmap_sha'] != digest(smt.HERE/'smt_bitmap.py')
            or profile['shared_sha'] != digest(smt.OUT/'share-profile.json')):
        raise ValueError('SMT feasibility profile identity')
    for pins, folder in ((profile['inputs'], smt.OUT/'inputs'), (profile['pins'], smt.DEST)):
        for relative, pin in pins.items():
            if Path(relative).name != relative or digest(folder/relative) != pin:
                raise ValueError('SMT feasibility input identity: '+relative)

    identifiers = dict(mode=mode, block=block, seed=seed, plan=profile_sha)
    intent = read(smt.DEST/(name+'-intent.json'))
    closed = read(smt.DEST/(name+'-closed.json'))
    seal = read(smt.PLAN)
    start, end = intent['started_ns'], closed['finished_ns']
    if (intent != dict(started_ns=start, **identifiers) or closed != dict(finished_ns=end, plan=profile_sha)
            or seal['contract'] != smt.contract() or not 0 < start < end < seal['sealed_ns']):
        raise ValueError('SMT feasibility chronology or frozen identity')
    before, after = [smt.DEST/(name+'-'+label+'.json') for label in ('before', 'after')]
    snapshot = read(before)
    if snapshot != read(after):
        raise ValueError('SMT feasibility pre/post allocation differs')
    proof = smt.check_placement(name, mode, snapshot)
    receipt = smt.DEST/(name+'.json')
    expected = dict(**identifiers, started_ns=start, finished_ns=end, placement=proof,
                    before_sha=digest(before), after_sha=digest(after))
    if read(receipt) != json.loads(json.dumps(expected)):
        raise ValueError('SMT feasibility placement receipt differs')

    with tempfile.TemporaryDirectory() as tmp:
        planned = Path(tmp)/'schedule.tsv'
        smt.schedule(planned, 4000, smt.SECS, 0, 1, 'sync', seed)
        schedule_sha = digest(planned)
        last_client = 0
        for role in ('alone', 'co'):
            case = smt.raw/'capacity'/(name+'-'+role)
            observed = smt._check_receipts(case, seed)
            if observed['schedule_sha256'] != schedule_sha or observed['origin_ns'] <= last_client:
                raise ValueError('SMT feasibility schedule or client order')
            raw = smt._check_raw(case, observed['origin_ns'], schedule_sha)
            if raw['first_release_ns'] <= last_client:
                raise ValueError('SMT feasibility cache overlap')
            last_client = raw['max_completion_ns']
    if smt.dedicated_order(name, 'guest', block, mode) <= 0:
        raise ValueError('SMT feasibility dedicated worker order')
    rows = smt.rows_for(name, mode)
    if len(rows) != 2 or not all(row['qualifies'] for row in rows):
        raise ValueError('SMT feasibility cache gates failed')
    return dict(rows=rows, proof=proof, receipt=digest(receipt))


def replay(out,initial,original_root=None):
    original_root=ROOT if original_root is None else original_root
    # Compare the archived spelling even when that location no longer exists.
    if not original_root.is_absolute() or '..' in original_root.parts:
        raise ValueError('original release root must be an absolute path without parent traversal')
    out=out.resolve()
    copied_dirs=[Path('follow-up'),Path('report/dec03'),B]
    if not initial:
        copied_dirs.append(CACHE)
    if any(out.is_relative_to((ROOT/path).resolve()) for path in copied_dirs):
        raise ValueError('replay destination is inside a copied input tree: '+str(out))
    out.mkdir(parents=True,exist_ok=False)
    top=out/'tree';(top/E).mkdir(parents=True)
    clone_tree(ROOT/'follow-up',top/'follow-up')
    (top/'report').mkdir()
    clone_tree(ROOT/'report/dec03',top/'report/dec03')
    (top/E/'operations').mkdir()
    placement=E/'operations/current-placement.json'
    no_links(ROOT/placement)
    shutil.copy2(ROOT/placement,top/placement)
    if not initial:
        clone_tree(ROOT/CACHE,top/CACHE)
    (top/B).mkdir()
    for p in (ROOT/B).iterdir():
        if p.name in ('remote-archives','__pycache__'):continue
        no_links(p)
        target=top/B/p.name
        if p.is_dir():clone_tree(p,target)
        elif p.is_file():shutil.copy2(p,target)
    results=[]
    temp=out/'tmp';temp.mkdir()
    env={**os.environ,'TZ':'UTC','SOURCE_DATE_EPOCH':'1796256000','PYTHONDONTWRITEBYTECODE':'1',
         'TMPDIR':str(temp),'MPLCONFIGDIR':str(out/'matplotlib')}
    def command(name,args,expected,alternate=None,local_errors=None,stdout_output=False):
        paths={}
        files={}
        for path in expected:
            if path.is_absolute() or '..' in path.parts:
                raise ValueError('invalid expected replay path: '+str(path))
            replica=top/(alternate.get(path,path) if alternate else path)
            if not replica.resolve().is_relative_to(top):
                raise ValueError('replay output escapes scratch: '+str(replica))
            source=ROOT/path
            files[str(path)]=digest(source)
            paths[path]=replica
            replica.unlink(missing_ok=True)
        tic=time.monotonic()
        argv=list(map(str,args))
        log=out/(name+'.log')
        invocation=[sys.executable,*argv]
        with log.open('x') as f:
            if stdout_output:
                target,=paths.values()
                with target.open('xb') as stream:
                    subprocess.run(invocation,env=env,cwd=top,check=True,stdout=stream,stderr=f)
            else:
                subprocess.run(invocation,env=env,cwd=top,check=True,stdout=f,stderr=subprocess.STDOUT)
        relocated={}
        for path,replica in paths.items():
            if replica.is_symlink() or not replica.resolve().is_relative_to(top):
                raise ValueError('replay output escapes scratch: '+str(replica))
            h=digest(replica)
            if h==files[str(path)]:
                continue
            field=(local_errors or {}).get(path.name)
            normalized=normalized_errors(replica,field,top) if field else None
            if normalized is None or normalized!=normalized_errors(ROOT/path,field,original_root):
                raise ValueError('replay differs for '+str(path))
            # Later stages hash their inputs. After comparison, restore the
            # original spelling for those hashes and retain the replay bytes.
            regenerated=out/'relocated-errors'/path
            regenerated.parent.mkdir(parents=True,exist_ok=True)
            replica.rename(regenerated)
            shutil.copy2(ROOT/path,replica)
            if digest(replica)!=files[str(path)]:
                raise ValueError('archived comparison file changed: '+str(path))
            relocated[str(path)]=h
        result=dict(step=name,files=files,seconds=round(time.monotonic()-tic,3),argv=argv,log_sha256=digest(log))
        if relocated:
            result['relocated_error_file_sha256']=relocated
            result['original_root']=str(original_root)
        results.append(result)
        print(name,len(files),'matched' if relocated else 'identical',flush=True)
        (out/'checked.json').write_text(json.dumps(results,indent=2)+'\n')
    def paths(sub,names):return [B/sub/n for n in names]
    burst=Path('follow-up/burst')
    command('first-probe',[burst/'analyze.py',B/'manifest.json',B/'analysis'],paths('analysis',['arm_metrics.csv','block_effects.csv','effects.csv','metadata.json']))
    command('epoch',[burst/'epoch_sensitivity.py',B/'manifest.json',B/'analysis/block_effects.csv',B/'epoch-sensitivity/estimates.json'],[B/'epoch-sensitivity/estimates.json'])
    cap=paths('capacity-analysis-final',['blocks.csv','decisions.json'])
    command('ordinary',[burst/'compare_capacity.py',B,B/'replay-capacity'],cap,{k:B/'replay-capacity'/k.name for k in cap})
    command('confirmation',[burst/'confirmation.py','analyze'],paths('confirmation',['arms.csv','contrasts.csv']))
    wire=[p.relative_to(ROOT) for p in sorted((ROOT/B/'wire').glob('wire-*/coverage.json'))]+[B/'wire/positions.csv']
    command('packet',[burst/'wire_metrics.py'],wire)
    command('field',[burst/'field_campaign.py','analyze'],paths('etc-analysis',['blocks.csv','pooled.csv']))
    if not initial:
        # The release plan is produced only from closed physical studies.
        study=ROOT/'follow-up/report/replay-stages.json'
        for step in json.loads(study.read_text()):
            stages=diagnostic_stages(step) if 'diagnostic_manifest' in step else (step,)
            for stage in stages:
                command(stage['name'],stage['argv'],[Path(p) for p in stage['expected']],
                        local_errors=stage.get('local_errors'),stdout_output=stage.get('stdout_output',False))
    figs=Path('follow-up/report/figures')
    command('figures',['follow-up/report/figures.py',B,figs],[figs/n for n in ('first-probe.pdf','packet-positions.pdf','ordinary-sharing.pdf','field-model.pdf')])
    (out/'complete.json').write_text(json.dumps(dict(initial_only=initial,steps=len(results),files=sum(len(r['files']) for r in results)),indent=2)+'\n')

if __name__=='__main__':
    if sys.argv[1:]==['--replay-layout-probe']:
        sys.dont_write_bytecode=True
        print(json.dumps(replay_layout_probe(),indent=2))
    elif sys.argv[1:]==['--replay-smt-smoke']:
        sys.dont_write_bytecode=True
        print(json.dumps(replay_smt_smoke(),indent=2))
    else:
        parser=argparse.ArgumentParser(description=__doc__)
        parser.add_argument('output',type=Path)
        parser.add_argument('--initial-only',action='store_true',help='Run the first six offline tables and the available figures.')
        parser.add_argument('--original-root',type=Path,
                            help='Absolute source root recorded when the release was produced. Defaults to the current release root.')
        args=parser.parse_args();replay(args.output,args.initial_only,args.original_root)

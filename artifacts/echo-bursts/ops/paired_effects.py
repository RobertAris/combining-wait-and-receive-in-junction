"""Evaluate the two prespecified held ECHO loop CPU contrasts from locked scores."""

import argparse
from collections.abc import Mapping
from fractions import Fraction
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from itertools import groupby, product
import json
from pathlib import Path
import re
from statistics import median


# Load the adjacent generator for CLI use and for callers that import by file path.
_freeze_spec = spec_from_file_location("freeze_echo", Path(__file__).with_name("freeze_echo.py"))
freeze_echo = module_from_spec(_freeze_spec)
_freeze_spec.loader.exec_module(freeze_echo)

SIZES = (64, 4096)
LOADS = ("low", "near")
SHAPES = ("spaced", "across8", "one8", "across32")
PRIMARY_ARMS = ("direct", "native")
CORE_ARMS = (*PRIMARY_ARMS, "wrapper", "fused")
CORE_BLOCKS = range(1, 6)
EXTRA_BLOCKS = range(6, 9)
BLOCKS = (*CORE_BLOCKS, *EXTRA_BLOCKS)
LOW_RATE = freeze_echo.LOW
ORIENTATIONS = 2 ** len(BLOCKS)
SCORE_FIELDS = ("loop_ns", "verified")


def _held_cells(held):
    """Index the frozen grid by (block, size, load, shape), then by arm."""
    if not isinstance(held, list):
        raise ValueError("assignments.held must be a list")

    cells, rates, socket_seeds, stream_seeds = {}, {}, {}, {}
    score_ids = set()
    previous_block = 0
    for order, row in enumerate(held, start=1):
        if not isinstance(row, dict):
            raise ValueError(f"held row {order} must be an object")
        block, size = row.get("block"), row.get("size")
        load, shape, arm = row.get("load"), row.get("shape"), row.get("arm")
        if (type(block) is not int or block not in BLOCKS
                or type(size) is not int or size not in SIZES
                or load not in LOADS or shape not in SHAPES or arm not in CORE_ARMS):
            raise ValueError(f"invalid held configuration in row {order}")

        case = f"echo-h-b{block:02}-s{size}-{load}-{shape}-{arm}"
        if row.get("phase") != "held" or row.get("case") != case or row.get("id") != case:
            raise ValueError(f"invalid held case or ID for {case}")
        if type(row.get("order")) is not int or row["order"] != order or block < previous_block:
            raise ValueError(f"invalid held order for {case}")
        previous_block = block

        score_id = row.get("score_id")
        if not isinstance(score_id, str) or not re.fullmatch(r"[0-9a-f]{24}", score_id):
            raise ValueError(f"invalid score_id for {case}")
        if score_id in score_ids:
            raise ValueError(f"duplicate score_id for {case}")
        score_ids.add(score_id)

        cell = cells.setdefault((block, size, load, shape), {})
        if arm in cell:
            raise ValueError(f"duplicate held configuration for {case}")
        cell[arm] = row

        rate = row.get("rate")
        if (type(rate) is not int or (load == "low" and rate != LOW_RATE)
                or (load == "near" and (not LOW_RATE < rate <= 640_000 or rate % 1_000))):
            raise ValueError(f"invalid frozen rate for {case}")
        if rates.setdefault((size, load), rate) != rate:
            raise ValueError(f"inconsistent frozen rate for {case}")

        warmup = 512 * (rate // 512)
        count = 512 * (5 * rate // 512)
        timing = {"warmup": warmup, "count": count, "duration_ns": count * 10**9 // rate,
                  "warmup_first_id": 0, "measure_first_id": warmup, "drain_ns": 4 * 10**9}
        if count > 4_000_000 or warmup + count > 5_000_000:
            raise ValueError(f"frozen count exceeds the request budget for {case}")
        for field, expected in timing.items():
            if type(row.get(field)) is not int or row[field] != expected:
                raise ValueError(f"invalid frozen {field} for {case}")

        socket_seed, stream_seed = row.get("socket_seed"), row.get("stream_seed")
        if (type(socket_seed) is not int or not 0 <= socket_seed < 2**256
                or not isinstance(stream_seed, str) or not re.fullmatch(r"[0-9a-f]{64}", stream_seed)):
            raise ValueError(f"invalid frozen seeds for {case}")
        if (socket_seeds.setdefault(block, socket_seed) != socket_seed
                or stream_seeds.setdefault((block, size, load), stream_seed) != stream_seed):
            raise ValueError(f"inconsistent frozen seeds for {case}")

        plan = row.copy()
        plan_hash = plan.pop("plan_sha256", None)
        try:
            computed_hash = sha256(freeze_echo.encoding(plan)).hexdigest()
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid frozen row encoding for {case}") from exc
        if not isinstance(plan_hash, str) or plan_hash != computed_hash:
            raise ValueError(f"invalid plan_sha256 for {case}")

    near_sizes = {size for size, load in rates if load == "near"}
    panels = [(size, load, shape) for size, load, shape in product(SIZES, LOADS, SHAPES)
              if load == "low" or size in near_sizes]
    expected = {(block, *panel): set(CORE_ARMS) for block in CORE_BLOCKS for panel in panels}
    expected.update({(block, size, "near", "across32"): set(PRIMARY_ARMS)
                     for block, size in product(EXTRA_BLOCKS, near_sizes)})
    if cells.keys() != expected.keys():
        raise ValueError("held cells do not cover the frozen grid for the released rates")
    rotations = freeze_echo.ROTATIONS
    for block, keys in groupby(cells, key=lambda key: key[0]):
        for index, key in enumerate(keys):
            cell = cells[key]
            if cell.keys() != expected[key]:
                raise ValueError(f"incorrect held arms in cell {key}")
            orders = [row["order"] for row in cell.values()]
            if orders[-1] - orders[0] + 1 != len(orders):
                raise ValueError(f"nonconsecutive held arms in cell {key}")
            if block in CORE_BLOCKS:
                if index == 0:
                    labels = dict(zip(rotations[0], cell))
                rotation = rotations[index % len(rotations)]
                if tuple(cell) != tuple(labels[position] for position in rotation):
                    raise ValueError(f"invalid held arm rotation in cell {key}")
    return cells, score_ids


def _validate_scores(scores, score_ids):
    if not isinstance(scores, Mapping):
        raise ValueError("scores must be an object keyed by score_id")
    missing, unknown = score_ids - scores.keys(), scores.keys() - score_ids
    if missing or unknown:
        raise ValueError(f"score_ids must match the held population ({len(missing)} missing, "
                         f"{len(unknown)} unknown)")
    for score_id, score in scores.items():
        if not isinstance(score, Mapping) or score.keys() != set(SCORE_FIELDS):
            raise ValueError(f"score {score_id} must contain exactly loop_ns and verified")
        for field in SCORE_FIELDS:
            value = score[field]
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError(f"score {score_id} {field} must be a positive integer or null")


def _exact(value):
    if value is None:
        return None
    return {"numerator": value.numerator, "denominator": value.denominator}


def _number(value):
    if value is None:
        return None
    try:
        return float(value)
    except OverflowError:
        # Keep a JSON number even outside the float range. The exact value is separate.
        return round(value)


def _paired_block(block, cell, scores):
    detail = {"block": block, "planned_count": None, "direct": None, "native": None}
    if cell is None:
        detail["reason"] = "near rate unavailable in frozen scope"
        return detail, None

    count = cell["direct"]["count"]
    detail["planned_count"] = count
    problems = []
    for arm in PRIMARY_ARMS:
        score = scores[cell[arm]["score_id"]]
        detail[arm] = {field: score[field] for field in SCORE_FIELDS}
        if score["loop_ns"] is None:
            problems.append(f"{arm} loop_ns unavailable")
        if score["verified"] is None:
            problems.append(f"{arm} verified unavailable")
        elif score["verified"] != count:
            problems.append(f"{arm} verified differs from frozen count")

    detail["reason"] = "; ".join(problems) if problems else None
    if problems:
        return detail, None
    direct, native = detail["direct"], detail["native"]
    return detail, (Fraction(direct["loop_ns"], direct["verified"])
                    - Fraction(native["loop_ns"], native["verified"]))


def _contrast(cells, scores, size):
    blocks, differences = zip(*(
        _paired_block(block, cells.get((block, size, "near", "across32")), scores)
        for block in BLOCKS
    ))
    available = [difference for difference in differences if difference is not None]
    median_ns = median(available) if available else None
    range_ns = [min(available), max(available)] if available else None

    tested = len(available) == len(BLOCKS)
    extreme = p = reason = None
    if tested:
        # The absolute sum and absolute mean order all orientations identically.
        observed = abs(sum(available))
        extreme = sum(
            abs(sum(sign * difference for sign, difference in zip(signs, available))) >= observed
            for signs in product((-1, 1), repeat=len(BLOCKS))
        )
        p = Fraction(extreme, ORIENTATIONS)
    elif blocks[0]["planned_count"] is None:
        reason = "near rate unavailable in frozen scope"
    else:
        reason = f"complete primary coverage in {len(available)} of {len(BLOCKS)} blocks"

    return {
        "direction": "direct-minus-native",
        "block_numbers": list(BLOCKS),
        "blocks": list(blocks),
        "complete_blocks": len(available),
        "differences_ns": [_number(value) for value in differences],
        "differences_exact": [_exact(value) for value in differences],
        "median_ns": _number(median_ns),
        "median_exact": _exact(median_ns),
        "range_ns": None if range_ns is None else [_number(value) for value in range_ns],
        "range_exact": None if range_ns is None else [_exact(value) for value in range_ns],
        "tested": tested,
        "reason": reason,
        "orientations": ORIENTATIONS if tested else 0,
        "extreme": extreme,
        "p": _number(p),
        "p_exact": _exact(p),
    }, p


def evaluate(held, scores):
    """Return both primary results, keyed by payload size as a string.

    The held list follows freeze_echo.assignment's runnable schema. Invalid
    plans or score tables raise ValueError. Explicitly unavailable outcomes
    remain in the block summaries and suppress testing of the affected size.
    Positive differences mean direct used more loop CPU per verified echo.
    """
    cells, score_ids = _held_cells(held)
    _validate_scores(scores, score_ids)
    results, adjustment_ps = {}, {}
    for size in SIZES:
        label = str(size)
        results[label], p = _contrast(cells, scores, size)
        adjustment_ps[label] = Fraction(1) if p is None else p

    running_max = Fraction(0)
    for rank, label in enumerate(sorted(adjustment_ps, key=adjustment_ps.get)):
        adjusted = min(Fraction(1), (len(SIZES) - rank) * adjustment_ps[label])
        running_max = max(running_max, adjusted)
        holm_p = running_max if results[label]["tested"] else None
        results[label]["holm_p"] = _number(holm_p)
        results[label]["holm_p_exact"] = _exact(holm_p)
    return results


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def _read_json(path):
    return json.loads(path.read_bytes(), object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", type=Path, metavar="RELEASE.json")
    parser.add_argument("scores", type=Path, metavar="SCORES.json")
    parser.add_argument("output", type=Path, metavar="OUTPUT.json")
    args = parser.parse_args()
    try:
        release = _read_json(args.release)
        if (not isinstance(release, dict) or type(release.get("schema")) is not int
                or release["schema"] != 1 or release.get("runnable") is not True):
            raise ValueError("release must have schema=1 and runnable=true")
        assignments = release.get("assignments")
        if not isinstance(assignments, dict) or "held" not in assignments:
            raise ValueError("release must contain assignments.held")
        held = assignments["held"]
        if not isinstance(held, list):
            raise ValueError("assignments.held must be a list")
        if "counts" in release:
            counts = release["counts"]
            if not isinstance(counts, dict) or type(counts.get("held")) is not int:
                raise ValueError("release counts.held must be an integer")
            if counts["held"] != len(held):
                raise ValueError("release counts.held must equal the length of assignments.held")
        result = evaluate(held, _read_json(args.scores))
        output = json.dumps(result, indent=2, allow_nan=False) + "\n"
        if args.output.exists():
            for input_path in (args.release, args.scores):
                if args.output.samefile(input_path):
                    raise ValueError(f"output must be a different file from {input_path}")
        args.output.write_text(output, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()

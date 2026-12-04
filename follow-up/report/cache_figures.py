"""Render the high-rate Memcached summaries and separate native trace captures."""

import argparse
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
import statistics

from figures import BLACK, BLUE, GREEN, GREY, PAPER, plt, publish
from matplotlib.lines import Line2D
from matplotlib.patheffects import withStroke
from matplotlib.ticker import PercentFormatter


MODES = ("stock", "native")
MODE_STYLE = {"stock": (BLUE, "o"), "native": (GREEN, "s")}
PACE_GATE = 0.99
CAL_SEED = 89401
ORDINARY_SHARDS = 8
HELD_SEEDS = tuple(range(92051, 92056))
WAIT_CAP = 8
TAG = re.compile(r"usr-(cal|held|head)-r([0-9]+)-s([0-9]+)-n([0-9]+)-(stock|native)")
TRACE_TAG = re.compile(r"usr-diagnostic-r([0-9]+)-s([0-9]+)")
PLOTTED_CPU = ("service_cores", "poll_cores")
CPU = (*PLOTTED_CPU, "control_cores")
INTEGRITY_STYLE = {
    "verified": ("o", GREEN, "Integrity verified"),
    "failed": ("X", GREY, "Integrity failed"),
    "unknown": ("^", GREY, "Integrity unknown"),
}
METRICS = ("achieved", "p99_us", *CPU)
FIELDS = (
    "tag", "mode", "rate", "seed", "shards", "scheduled_ops", "achieved",
    "offered", "p99_us", "pacing", "errors", "timeouts", "external_ok",
    "qualifies", "clean", *CPU, "cpu_error",
)


def read_source(root, path, hashes):
    data = path.read_bytes()
    hashes[path.relative_to(root).as_posix()] = hashlib.sha256(data).hexdigest()
    return data.decode("utf-8")


def unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def read_object(root, path, hashes):
    try:
        value = json.loads(read_source(root, path, hashes), object_pairs_hook=unique_object)
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
        return value
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def csv_bool(value, name):
    token = value.strip().lower()
    if token in ("true", "1"):
        return True
    if token in ("false", "0"):
        return False
    raise ValueError(f"{name}: expected true, false, 1 or 0, got {value!r}")


def csv_count(value, name, *, minimum=0):
    token = value.strip()
    if not re.fullmatch(r"[0-9]+", token) or int(token) < minimum:
        raise ValueError(f"{name}: expected an integer >= {minimum}, got {value!r}")
    return int(token)


def csv_number(value, name, *, optional=False):
    if optional and not value.strip():
        return None
    try:
        number = float(value)
    except ValueError as exc:
        raise ValueError(f"{name}: invalid number {value!r}") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name}: expected a finite nonnegative number, got {value!r}")
    return number


def parse_row(raw):
    tag = raw["tag"]
    match = TAG.fullmatch(tag)
    if match is None:
        raise ValueError(f"unexpected run tag {tag!r}")
    phase, tagged_rate, tagged_seed, tagged_shards, tagged_mode = match.groups()
    row = {"tag": tag, "phase": phase, "mode": raw["mode"], "cpu_error": raw["cpu_error"].strip()}
    for name in ("rate", "seed", "shards", "scheduled_ops"):
        row[name] = csv_count(raw[name], name, minimum=1)
    identity = (tagged_rate, tagged_seed, tagged_shards, tagged_mode)
    if identity != (str(row["rate"]), str(row["seed"]), str(row["shards"]), row["mode"]):
        raise ValueError(f"tag {tag!r} disagrees with rate, seed, shards or mode columns")

    for name in ("errors", "timeouts"):
        row[name] = csv_count(raw[name], name)
    for name in ("achieved", "offered", "pacing", "p99_us", *CPU):
        row[name] = csv_number(raw[name], name, optional=name in ("p99_us", *CPU))
    row["cpu_covered_seconds"] = csv_number(
        raw.get("cpu_covered_seconds", ""), "cpu_covered_seconds", optional=True
    )
    for name in ("external_ok", "qualifies", "clean"):
        row[name] = csv_bool(raw[name], name)
    if row["pacing"] > 1:
        raise ValueError("pacing must lie between 0 and 1")
    row["pacing_ok"] = row["pacing"] >= PACE_GATE
    if row["qualifies"] and not (row["pacing_ok"] and row["clean"] and row["external_ok"]
                                and not row["errors"] and not row["timeouts"]):
        raise ValueError("qualifies conflicts with pacing or integrity")
    if row["clean"] and not row["pacing_ok"]:
        raise ValueError("clean conflicts with pacing")
    if row["cpu_error"]:
        for name in CPU:
            row[name] = None
    return row


def read_run_evidence(root, path, hashes):
    try:
        return read_object(root, path, hashes)
    except FileNotFoundError as exc:
        raise ValueError(f"missing {path.name}") from exc
    except (OSError, ValueError) as exc:
        raise ValueError(f"unreadable or invalid {path.name}") from exc


def slow_integrity(root, row, digest, hashes):
    """Check the producer's non-pacing gates from its saved group and score."""
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("missing or invalid CSV group SHA-256")
    run = root / "runs" / row["tag"]
    group_path = run / "client/group.json"
    group = read_run_evidence(root, group_path, hashes)
    if hashes[group_path.relative_to(root).as_posix()] != digest:
        raise ValueError("group.json SHA-256 disagrees with CSV evidence")
    shards = group.get("shards")
    if (not isinstance(shards, list) or len(shards) != row["shards"]
            or any(not isinstance(shard, dict) or type(shard.get("shard")) is not int
                   or type(shard.get("exit")) is not int for shard in shards)
            or {shard["shard"] for shard in shards} != set(range(row["shards"]))):
        if group.get("complete") is False:
            return "failed", "client group incomplete"
        raise ValueError("missing or invalid shard exits in group.json")
    if any(shard["exit"] != 0 for shard in shards):
        return "failed", "client shard exit failed"
    if group.get("complete") is False:
        return "failed", "client group incomplete"
    if group.get("complete") is not True:
        raise ValueError("missing or invalid completion flag in group.json")

    score = read_run_evidence(root, run / "score.json", hashes)
    if score.get("group_sha256") != digest:
        raise ValueError("score.json group SHA-256 disagrees with CSV evidence")
    # The producer replays metrics when it writes the CSV. Check that the saved
    # score agrees with the replayed observations before using its extra fields.
    for field, column in (("measured_scheduled", "scheduled_ops"), ("achieved_ops_s", "achieved"),
                          ("realized_offered_ops_s", "offered"), ("write_within_20us", "pacing"),
                          ("errors", "errors"), ("timeouts", "timeouts")):
        value = score.get(field)
        if type(value) not in (int, float) or value != row[column]:
            raise ValueError(f"score.json {field} disagrees with CSV")
    latency = score.get("latency_us")
    if (score.get("external_ok") is not row["external_ok"] or not isinstance(latency, dict)
            or latency.get("0.99") != row["p99_us"] or isinstance(latency.get("0.99"), bool)):
        raise ValueError("score.json external checks or p99 disagrees with CSV")
    for field, reason in (("ordinary_physical", "ordinary physical profile failed"),
                          ("fixed_shape", "fixed workload shape failed")):
        if type(score.get(field)) is not bool:
            raise ValueError(f"missing or invalid {field} in score.json")
        if not score[field]:
            return "failed", reason
    failures, scheduled, validated = (score.get(key) for key in
                                      ("failure_count", "total_scheduled", "total_validated"))
    if (any(type(count) is not int or count < 0 for count in (failures, scheduled, validated))
            or scheduled < row["scheduled_ops"] or validated > scheduled):
        raise ValueError("missing or invalid whole-epoch validation counts in score.json")
    if failures or scheduled != validated:
        return "failed", "whole-epoch validation failed"
    return "verified", "non-pacing checks passed in matching group.json and score.json"


def record_integrity(root, row, digest, hashes):
    evidence = {}
    if not row["external_ok"] or row["errors"] or row["timeouts"]:
        status, reason = "failed", "protocol checks failed"
    elif row["clean"]:
        status, reason = "verified", "producer clean flag"
    elif row["pacing_ok"]:
        status, reason = "failed", "unspecified producer check failed"
    else:
        try:
            status, reason = slow_integrity(root, row, digest, evidence)
        except ValueError as exc:
            status, reason = "unknown", str(exc)
    hashes.update(evidence)
    row.update(integrity_status=status, integrity_reason=reason, integrity_sources=sorted(evidence))


def read_curves(root, hashes):
    path = root / "analysis/curves.csv"
    reader = csv.DictReader(io.StringIO(read_source(root, path, hashes), newline=""), strict=True)
    fields = reader.fieldnames or []
    if len(fields) != len(set(fields)) or not set(FIELDS).issubset(fields):
        raise ValueError(f"{path}: missing or duplicate curve columns")
    rows = {}
    for raw in reader:
        try:
            if None in raw or any(value is None for value in raw.values()):
                raise ValueError("row length differs from the header")
            row = parse_row(raw)
            if row["tag"] in rows:
                raise ValueError(f"duplicate run tag {row['tag']!r}")
            record_integrity(root, row, raw.get("evidence", "").strip(), hashes)
            rows[row["tag"]] = row
        except ValueError as exc:
            raise ValueError(f"{path}:{reader.line_num}: {exc}") from exc
    return [rows[tag] for tag in sorted(rows)]


def match_pair(arms):
    stock, native = (arms[mode] for mode in MODES)
    for field in ("shards", "scheduled_ops", "offered"):
        if stock[field] != native[field]:
            raise ValueError(f"{stock['tag']} and {native['tag']}: mismatched {field}")


def pair_integrity(arms):
    statuses = {arm["integrity_status"] for arm in arms}
    if "failed" in statuses:
        return "failed"
    if "unknown" in statuses:
        return "unknown"
    return "verified"


def calibration_pairs(rows):
    grouped = {}
    for row in rows:
        if (row["phase"], row["seed"], row["shards"]) == ("cal", CAL_SEED, ORDINARY_SHARDS):
            grouped.setdefault(row["rate"], {})[row["mode"]] = row
    pairs = []
    excluded = []
    for rate, arms in sorted(grouped.items()):
        reason = "unmatched"
        if len(arms) == len(MODES):
            match_pair(arms)
            status = pair_integrity(arms.values())
            if status == "verified":
                pairs.append({"rate": rate, **arms})
                continue
            reason = f"integrity_{status}"
        excluded.append({
            "rate": rate, "reason": reason, "tags": sorted(a["tag"] for a in arms.values()), "arms": arms,
        })
    return pairs, excluded


def summary(values):
    present = [value for value in values if value is not None]
    return {
        "n": len(present),
        "total": len(values),
        "mean": statistics.mean(present) if present else None,
        "sd": statistics.stdev(present) if len(present) > 1 else None,
    }


def arm_summary(rows):
    return {
        "runs": len(rows),
        "integrity_counts": {
            status: sum(row["integrity_status"] == status for row in rows)
            for status in INTEGRITY_STYLE
        },
        "pacing_ok": sum(row["pacing_ok"] for row in rows),
        "qualified": sum(row["qualifies"] for row in rows),
        "metrics": {name: summary([row[name] for row in rows]) for name in METRICS},
    }


def held_plan(root, hashes):
    paths = [p for p in (root / "held-plan.json", root / "analysis/held-plan.json") if p.exists()]
    if not paths:
        return None
    plan = read_object(root, paths[0], hashes)
    for path in paths[1:]:
        if read_object(root, path, hashes) != plan:
            raise ValueError("conflicting held plans")
    loads, seeds = plan.get("loads"), plan.get("seeds")
    if (not isinstance(loads, list) or len(loads) != 3
            or any(type(load) is not int or load <= 0 for load in loads) or len(set(loads)) != 3):
        raise ValueError(f"{paths[0]}: expected three distinct positive integer loads")
    if (not isinstance(seeds, list) or any(type(seed) is not int for seed in seeds)
            or sorted(seeds) != list(HELD_SEEDS)):
        raise ValueError(f"{paths[0]}: expected the five fresh held seeds {HELD_SEEDS}")
    return sorted(loads)


def difference(stock, native):
    return native - stock if stock is not None and native is not None else None


def held_effects(rows, loads):
    held = [row for row in rows if row["phase"] == "held"]
    if loads is None:
        if held:
            raise ValueError("held rows require a held-plan.json")
        return []
    expected = {(rate, seed, mode) for rate in loads for seed in HELD_SEEDS for mode in MODES}
    cells = {}
    for row in held:
        if row["shards"] != ORDINARY_SHARDS:
            raise ValueError(f"held cell {row['tag']!r}: expected {ORDINARY_SHARDS} ordinary shards")
        key = (row["rate"], row["seed"], row["mode"])
        if key not in expected or key in cells:
            raise ValueError(f"unexpected or duplicate held cell {row['tag']!r}")
        cells[key] = row
    missing = expected - cells.keys()
    if missing:
        raise ValueError(f"incomplete held cells (rate, seed, mode): {sorted(missing)}")

    results = []
    for rate in loads:
        pairs = []
        for seed in HELD_SEEDS:
            stock, native = (cells[rate, seed, mode] for mode in MODES)
            match_pair({"stock": stock, "native": native})
            pairs.append({
                "seed": seed,
                "stock": stock,
                "native": native,
                "integrity_status": pair_integrity((stock, native)),
                "pacing_ok": stock["pacing_ok"] and native["pacing_ok"],
                "difference": {name: difference(stock[name], native[name]) for name in METRICS},
            })
        results.append({
            "rate": rate,
            "pairs": pairs,
            "arms": {mode: arm_summary([pair[mode] for pair in pairs]) for mode in MODES},
            "paired": {name: summary([pair["difference"][name] for pair in pairs]) for name in METRICS},
        })
    return results


def trace_count(value, name):
    if type(value) is not int or value < 0:
        raise ValueError(f"{name}: expected a nonnegative integer")
    return value


def trace_histogram(value, name, first_bucket):
    if not isinstance(value, dict):
        raise ValueError(f"{name}: expected a histogram object")
    buckets = {str(k): 0 for k in range(first_bucket, WAIT_CAP + 1)}
    for bucket, count in value.items():
        if bucket not in buckets:
            raise ValueError(f"{name}: unexpected bucket {bucket!r}")
        buckets[bucket] = trace_count(count, f"{name}[{bucket}]")
    return buckets


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def trace_summary(raw):
    sockets = trace_histogram(raw["positive_socket_hist"], "positive_socket_hist", 1)
    peers = trace_histogram(raw["complete_command_peer_hist"], "complete_command_peer_hist", 0)
    waits, at_cap, all_at_cap, commands, measured, scheduled = (
        trace_count(raw[name], name) for name in (
            "waits", "positive_waits_at_cap", "waits_at_cap", "commands",
            "measured_commands", "scheduled_measured_commands",
        )
    )
    if sum(sockets.values()) != waits or sum(peers.values()) != waits:
        raise ValueError("both histograms must sum to the positive wait count")
    for k in range(1, WAIT_CAP + 1):
        labels = [str(i) for i in range(k, WAIT_CAP + 1)]
        if sum(peers[label] for label in labels) > sum(sockets[label] for label in labels):
            raise ValueError("command-completing peers exceed positive sockets")
    if not sockets[str(WAIT_CAP)] <= at_cap <= min(waits, all_at_cap):
        raise ValueError("inconsistent positive waits at the slot cap")
    completing_peers = sum(int(k) * v for k, v in peers.items())
    if (commands < completing_peers or bool(commands) != bool(completing_peers)
            or measured > min(commands, scheduled)):
        raise ValueError("inconsistent command counts")
    coverage = raw["measured_coverage"]
    expected_coverage = ratio(measured, scheduled)
    if expected_coverage is None:
        if coverage is not None:
            raise ValueError("measured coverage requires scheduled measured commands")
    elif type(coverage) not in (int, float) or not math.isclose(
        coverage, expected_coverage, rel_tol=1e-12, abs_tol=0
    ):
        raise ValueError("measured coverage disagrees with measured/scheduled commands")

    bounds = raw["captured_command_intended_ns"]
    if not isinstance(bounds, list) or len(bounds) != 2:
        raise ValueError("expected first and last captured command intended timestamps")
    if commands:
        first, last = (trace_count(value, "captured command intended timestamp") for value in bounds)
        if first > last:
            raise ValueError("captured command intended timestamps are reversed")
    elif bounds != [None, None]:
        raise ValueError("capture with zero commands must have null intended timestamps")

    return {
        "basis": "selected late-ring capture, commands attributed by final byte in a traced receive",
        "wait_denominator": "captured waits with a positive receive on a scheduled socket",
        "cap_basis": "all visible slots, including terminal records and unrelated sockets",
        "coverage_basis": "captured command ends scheduled by intended arrival in the measured window",
        "waits": waits,
        "positive_waits_at_cap": at_cap,
        "waits_at_cap": all_at_cap,
        "fraction_at_cap": ratio(at_cap, waits),
        "positive_socket_hist": sockets,
        "complete_command_peer_hist": peers,
        "commands": commands,
        "commands_per_wait": ratio(commands, waits),
        "measured_commands": measured,
        "scheduled_measured_commands": scheduled,
        "measured_coverage": expected_coverage,
        "captured_command_intended_ns": bounds,
    }


def diagnostics(root, hashes):
    traces = {}
    for path in sorted(root.glob("runs/usr-diagnostic-*/diagnostic.json")):
        match = TRACE_TAG.fullmatch(path.parent.name)
        if match is None:
            raise ValueError(f"unexpected diagnostic directory {path.parent.name!r}")
        rate, seed = (int(value) for value in match.groups())
        if rate <= 0 or seed <= 0 or (rate, seed) in traces:
            raise ValueError(f"invalid or duplicate diagnostic rate and seed: {path}")
        raw = read_object(root, path, hashes)
        try:
            traces[rate, seed] = {"rate": rate, "seed": seed, **trace_summary(raw)}
        except (KeyError, ValueError) as exc:
            raise ValueError(f"{path}: {exc}") from exc
    return [traces[key] for key in sorted(traces)]


def panel(ax, ylabel):
    ax.set_ylabel(ylabel)
    ax.grid(axis="y", color="#dce2e7", linewidth=0.55)


def empty_figure(out, name, title, message):
    fig, ax = plt.subplots(figsize=(7, 1.45))
    ax.set_axis_off()
    ax.set_title(title)
    ax.text(0.5, 0.43, message, ha="center", va="center", transform=ax.transAxes)
    publish(fig, out, name)


def cpu_sampling_caption(rows):
    durations = [row["cpu_covered_seconds"] for row in rows]
    if not durations:
        return "No foreground or poller CPU values are available."
    known = [seconds for seconds in durations if seconds is not None]
    if not known:
        return f"CPU sampling duration unavailable for all {len(durations)} contributing runs."
    shortest, longest = f"{min(known):.3f}", f"{max(known):.3f}"
    span = shortest if shortest == longest else f"{shortest}–{longest}"
    caption = f"Foreground and poller CPU sampled for {span} s per run within the 8 s window."
    missing = len(durations) - len(known)
    if missing:
        caption += f" Duration unavailable for {missing}/{len(durations)} runs."
    return caption


def plot_curves(out, pairs):
    title = "Memcached calibration · matched ordinary runs"
    if not pairs:
        empty_figure(out, "cache-curves", title, "No matched runs passed the integrity checks.")
        return

    metrics = (("achieved", "Achieved validated\nthroughput (kops/s)", 1000),
               ("p99_us", "Intended-arrival p99 (µs)", 1),
               ("service_cores", "Foreground CPU (cores)", 1),
               ("poll_cores", "Poller CPU (cores)", 1))
    fig, axes = plt.subplots(2, 2, figsize=(7.5, 5.15), sharex=True)
    fig.suptitle(title, y=0.98)
    fig.supxlabel("Scheduled offered rate (kops/s)", y=0.13, fontsize=9)
    target = axes[0, 1].axhline(200, color=GREY, linestyle="--", linewidth=0.9,
                               label="200 µs service target")
    missing = {}
    for ax, (field, label, divisor) in zip(axes.flat, metrics):
        panel(ax, label)
        background = ax.get_facecolor()
        counts = []
        for mode in MODES:
            color, marker = MODE_STYLE[mode]
            counts.append(sum(pair[mode][field] is None for pair in pairs))
            # Separate concentric markers in print, including filled circles on filled squares.
            size, layer = (4, 4) if mode == "stock" else (17, 3)
            effects = [withStroke(linewidth=0.85, foreground=background)] if mode == "stock" else []
            for pair in pairs:
                row = pair[mode]
                if row[field] is not None:
                    ax.scatter(pair["rate"] / 1000, row[field] / divisor,
                               marker=marker, s=size, zorder=layer, edgecolors=color,
                               facecolors=color if row["pacing_ok"] else background,
                               linewidths=0.55, path_effects=effects)
        missing[field] = "/".join(str(count) for count in counts)
        if field == "poll_cores":
            ax.set_ylim(0, max(1.08, ax.get_ylim()[1]))

    mode_labels = {"stock": "Ordinary libevent", "native": "Native"}
    handles = [
        Line2D([], [], marker=marker, ls="", color=color, label=mode_labels[mode])
        for mode, (color, marker) in MODE_STYLE.items()
    ]
    handles += [
        Line2D([], [], marker="o", ls="", color=BLACK, markerfacecolor=face,
               label=f"Pacing {comparison}{PACE_GATE:.0%}")
        for face, comparison in ((BLACK, "≥"), ("none", "<"))
    ]
    fig.legend(handles=[*handles, target], loc="upper center", bbox_to_anchor=(0.5, 0.93),
               ncol=5, frameon=False, fontsize=8)
    arms = (pair[mode] for pair in pairs for mode in MODES)
    cpu_rows = (arm for arm in arms if any(arm[field] is not None for field in PLOTTED_CPU))
    # Closely spaced offered rates can coincide within a plot marker at print size.
    split_gates = []
    for pair in pairs:
        if pair["stock"]["pacing_ok"] != pair["native"]["pacing_ok"]:
            passing = "libevent" if pair["stock"]["pacing_ok"] else "native"
            split_gates.append(f"{pair['rate'] / 1000:g} kops/s ({passing} only)")
    pacing_detail = "Different pacing outcomes: " + ", ".join(split_gates) + ".\n" if split_gates else ""
    fig.text(0.5, 0.02, f"{cpu_sampling_caption(cpu_rows)}\n"
             "Both arms passed integrity checks. Pacing counts full writes within 20 µs of intended arrival.\n"
             f"{pacing_detail}Missing samples (libevent/native)   p99 {missing['p99_us']}   "
             f"foreground {missing['service_cores']}   poller {missing['poll_cores']}",
             ha="center", fontsize=8, color=GREY)
    fig.tight_layout(rect=(0, 0.13, 1, 0.91))
    publish(fig, out, "cache-curves")


def plot_calibration_slide(out, pairs):
    if not pairs:
        empty_figure(out, "cache-calibration-talk", "Cache calibration", "No matched runs passed the integrity checks.")
        return
    fig, (latency,pacing) = plt.subplots(1,2,figsize=(7.2,2.45),sharex=True)
    for mode, label in [('stock','Libevent'),('native','Native')]:
        color,marker = MODE_STYLE[mode]
        rows = [r[mode] for r in pairs]
        x = [r['achieved']/1000 for r in rows]
        for ax,key,scale in [(latency,'p99_us',1),(pacing,'pacing',100)]:
            ax.plot(x,[r[key]*scale for r in rows],marker=marker,color=color,label=label,
                    markersize=4.8,linewidth=.8,markerfacecolor='white')
    pacing.axhline(99,color=GREY,linestyle='--',linewidth=.8)
    for ax,label in [(latency,'GET/SET p99 (µs)'),(pacing,'Writes within 20 µs (%)')]:
        panel(ax,label)
        ax.set_xlabel('Achieved (thousand ops/s)')
    latency.legend(frameon=False,fontsize=8)
    fig.tight_layout(pad=.5,w_pad=1.8)
    publish(fig,out,"cache-calibration-talk")


def plot_held(out, held):
    title = "Held Memcached pairs · native minus stock"
    if not held:
        empty_figure(out, "cache-held", title, "No held loads selected.")
        return

    metrics = (("p99_us", "Intended-arrival p99 (µs)", 1),
               ("achieved", "Achieved (kops/s)", 1000),
               ("service_cores", "Foreground CPU (cores)", 1),
               ("poll_cores", "Poller CPU (cores)", 1))
    fig, axes = plt.subplots(2, 2, figsize=(8.35, 6.15))
    fig.suptitle(title, y=0.98)
    for ax, (field, label, divisor) in zip(axes.flat, metrics):
        panel(ax, label)
        ax.axhline(0, color=GREY, linewidth=0.7, zorder=1)
        ticks = []
        for x, load in enumerate(held):
            stat = load["paired"][field]
            ticks.append(f"{load['rate'] / 1000:g}\n{stat['n']}/{stat['total']}")
            for i, pair in enumerate(load["pairs"]):
                value = pair["difference"][field]
                if value is None:
                    continue
                marker, color, _ = INTEGRITY_STYLE[pair["integrity_status"]]
                ax.plot(x - 0.26 + i * 0.095, value / divisor, ls="", marker=marker,
                        markeredgecolor=color, markerfacecolor=color if pair["pacing_ok"] else "none",
                        markersize=5, zorder=3)
            if stat["mean"] is not None:
                sd = stat["sd"]
                ax.errorbar(x + 0.26, stat["mean"] / divisor, marker="D", color=BLACK,
                            markersize=4, capsize=2.5, ls="",
                            yerr=None if sd is None else sd / divisor, zorder=4)
        ax.set_xticks(range(len(held)), ticks)
        ax.set_xlim(-0.5, len(held) - 0.5)
        ax.set_xlabel("Target (kops/s) and available pairs")

    handles = [
        Line2D([], [], marker=marker, ls="", color=color, label=label)
        for marker, color, label in INTEGRITY_STYLE.values()
    ]
    handles += [
        Line2D([], [], marker="o", ls="", color=BLACK, label="Both pacing ≥99%"),
        Line2D([], [], marker="o", ls="", color=BLACK, markerfacecolor="none", label="Either pacing <99%"),
        Line2D([], [], marker="D", ls="", color=BLACK, label="Mean ± sample SD (all available pairs)"),
    ]
    fig.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, 0.93),
               ncol=3, frameon=False, fontsize=8)
    cpu_pairs = (pair for load in held for pair in load["pairs"]
                 if any(pair["difference"][field] is not None for field in PLOTTED_CPU))
    cpu_rows = (pair[mode] for pair in cpu_pairs for mode in MODES)
    fig.text(0.5, 0.02, f"{cpu_sampling_caption(cpu_rows)}\n"
             "Seed order within each load runs from 92051 to 92055, left to right.",
             ha="center", fontsize=8, color=GREY)
    fig.tight_layout(rect=(0, 0.095, 1, 0.87))
    publish(fig, out, "cache-held")


def show_ratio(value, spec):
    return "missing" if value is None else format(value, spec)


def plot_batches(out, traces):
    title = "Native wait_recv · selected late-ring captures"
    if not traces:
        empty_figure(out, "cache-batches", title, "No decoded native diagnostic captures.")
        return

    fig, axes = plt.subplots(len(traces), 2, squeeze=False, figsize=(8.4, 2.05 * len(traces) + 1.1),
                             gridspec_kw={"width_ratios": (3, 2)})
    height = fig.get_figheight()
    fig.suptitle(title, y=1 - 0.07 / height)
    for (ax, note), trace in zip(axes, traces):
        waits = trace["waits"]
        panel(ax, "Share of positive waits")
        ax.set_title(f"{trace['rate'] / 1000:g} kops/s target · seed {trace['seed']}", loc="left", fontsize=9)
        ax.set_ylim(0, 1.06)
        ax.set_xlim(-0.48, WAIT_CAP + 0.48)
        ax.set_xticks(range(WAIT_CAP + 1))
        ax.set_xlabel("Distinct sockets per wait")
        ax.yaxis.set_major_formatter(PercentFormatter(1))
        ax.set_yticks((0, 0.5, 1))
        if waits:
            sockets = trace["positive_socket_hist"]
            peers = trace["complete_command_peer_hist"]
            ax.bar([i - 0.17 for i in range(1, WAIT_CAP + 1)],
                   [sockets[str(i)] / waits for i in range(1, WAIT_CAP + 1)], width=0.32, color=BLUE)
            ax.bar([i + 0.17 for i in range(WAIT_CAP + 1)],
                   [peers[str(i)] / waits for i in range(WAIT_CAP + 1)], width=0.32, color=GREEN)
        else:
            ax.text(0.5, 0.5, "No recorded positive waits", ha="center", transform=ax.transAxes)
        note.set_axis_off()
        cap = trace["positive_waits_at_cap"]
        measured = trace["measured_commands"]
        scheduled = trace["scheduled_measured_commands"]
        multi = [ratio(sum(hist[str(k)] for k in range(2, WAIT_CAP + 1)), waits)
                 for hist in (trace["positive_socket_hist"], trace["complete_command_peer_hist"])]
        note.text(0, 0.5, "\n".join([
            f"Captured positive waits   {waits:,}",
            f"Commands per positive wait   {show_ratio(trace['commands_per_wait'], '.3f')}",
            f"Eight-slot waits   {cap:,}/{waits:,} ({show_ratio(trace['fraction_at_cap'], '.3%')})",
            f"Measured coverage   {show_ratio(trace['measured_coverage'], '.3%')} ({measured:,}/{scheduled:,})",
            f"Multi-socket waits   {show_ratio(multi[0], '.3%')} receive · {show_ratio(multi[1], '.3%')} command",
        ]), transform=note.transAxes, va="center", fontsize=8, linespacing=1.4)

    handles = [
        Line2D([], [], color=BLUE, lw=5, label="Sockets with positive receives"),
        Line2D([], [], color=GREEN, lw=5, label="Sockets completing ≥1 command"),
    ]
    fig.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, 1 - 0.23 / height),
               ncol=2, frameon=False, fontsize=8)
    fig.text(0.5, 0.06 / height,
             "Commands are attributed to the receive containing their final byte. "
             "The first and last logged waits may be partial.\n"
             "Eight-slot waits can include terminal records and unrelated sockets.",
             ha="center", fontsize=8, color=GREY)
    fig.tight_layout(rect=(0, 0.31 / height, 1, 1 - 0.48 / height))
    publish(fig, out, "cache-batches")


def generate(root, out):
    """Validate inputs and then publish a consistent set of figures and statistics."""
    hashes = {}
    rows = read_curves(root, hashes)
    calibration, excluded = calibration_pairs(rows)
    loads = held_plan(root, hashes)
    held = held_effects(rows, loads)
    traces = diagnostics(root, hashes)
    display = {
        "source_sha256": hashes,
        "pacing_threshold": PACE_GATE,
        "difference_direction": "native minus stock",
        "sd": "sample standard deviation of available observations",
        "integrity_basis": {
            "verified": (
                "Producer clean flag, or matching group and score evidence for all non-pacing checks. "
                "Per-run evidence paths are listed in integrity_sources and hashed in source_sha256."
            ),
            "failed": "At least one non-pacing check failed.",
            "unknown": (
                "A pacing miss with insufficient matching evidence to establish client completion, "
                "shard exits, physical profile, fixed workload shape, and whole-epoch validation."
            ),
        },
        "calibration": {
            "seed": CAL_SEED,
            "shards": ORDINARY_SHARDS,
            "pairs": calibration,
            "excluded": excluded,
            "arms": {mode: arm_summary([pair[mode] for pair in calibration]) for mode in MODES},
        },
        "held": {
            "loads": loads or [], "seeds": list(HELD_SEEDS) if loads else [],
            "shards": ORDINARY_SHARDS, "results": held,
        },
        "diagnostics": traces,
    }
    manifest = json.dumps(display, indent=2, sort_keys=True, allow_nan=False) + "\n"
    out.mkdir(parents=True, exist_ok=True)
    with plt.rc_context(PAPER):
        plot_curves(out, calibration)
        plot_calibration_slide(out, calibration)
        plot_held(out, held)
        plot_batches(out, traces)
    (out / "cache-display.json").write_text(manifest, encoding="utf-8")
    return display


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache_root", type=Path)
    parser.add_argument("figures", type=Path)
    args = parser.parse_args()
    try:
        generate(args.cache_root, args.figures)
    except (OSError, ValueError, csv.Error) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()

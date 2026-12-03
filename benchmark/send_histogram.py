#!/usr/bin/env python3
"""Count final writes per millisecond within the validated dispatch window."""
import argparse
from collections import Counter
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import dispatch_bins


SECOND_BINS_SCHEMA = {
    "intended": list,
    **dict.fromkeys(dispatch_bins.ACTUAL_EVENTS, list),
    "after_window": dict.fromkeys(dispatch_bins.ACTUAL_EVENTS, int),
    "sent_per_ms": dict.fromkeys(("bins", "p99", "max"), int),
    "interior_send_98pct": bool,
    "input_sha256": str,
}
JSON_WHITESPACE = re.compile(r"[ \t\r\n]*")
JSON_TOKEN = re.compile(r'(?P<atom>[^ \t\r\n{}\[\],:"]+)|[{}\[\],:]|"(?:[^"\\\x00-\x1f]|\\.)*"')
JSON_CHUNK_SIZE = 8192
# A SHA-256 string can use six characters per escaped digit, plus its quotes.
# Field names and counts of rows or bins need less space.
MAX_JSON_TOKEN_SIZE = 6 * 64 + 2


def second_bins_tokens(stream):
    chunk = ""
    offset = 0
    while True:
        offset = JSON_WHITESPACE.match(chunk, offset).end()
        if offset == len(chunk):
            chunk = stream.read(JSON_CHUNK_SIZE)
            offset = 0
            if not chunk:
                return
            continue

        token = JSON_TOKEN.match(chunk, offset)
        if token is None or (token.lastgroup == "atom" and token.end() == len(chunk)):
            # A string or unquoted scalar may extend beyond this chunk.
            tail = chunk[offset:]
            if len(tail) > MAX_JSON_TOKEN_SIZE:
                raise ValueError("second-bins JSON token is too long or malformed")
            following = stream.read(JSON_CHUNK_SIZE)
            if following:
                chunk = tail + following
                offset = 0
                continue
            if token is None:
                raise ValueError("malformed second-bins JSON token")

        if token.end() - offset > MAX_JSON_TOKEN_SIZE:
            raise ValueError("second-bins JSON token is too long")
        yield token[0]
        offset = token.end()


def expect_token(tokens, expected):
    if next(tokens, None) != expected:
        raise ValueError(f"expected {expected!r} in second-bins JSON")


def read_scalar(tokens, expected_type):
    token = next(tokens, None)
    if token is None:
        raise ValueError("unexpected end of second-bins JSON")
    value = json.loads(token)
    if type(value) is not expected_type:
        raise ValueError(f"expected {expected_type.__name__} in second-bins JSON")
    return value


def read_count_series(tokens):
    expect_token(tokens, "[")
    counts = []
    for _ in range(3600):
        counts.append(read_scalar(tokens, int))
        delimiter = next(tokens, None)
        if delimiter == "]":
            return counts
        if delimiter != ",":
            raise ValueError("expected ',' or ']' in second-bins JSON")
    raise ValueError("second-bins JSON count series exceeds 3600 seconds")


def read_bins_object(tokens, schema):
    expect_token(tokens, "{")
    fields = {}
    for index in range(len(schema)):
        if index:
            expect_token(tokens, ",")
        name = read_scalar(tokens, str)
        if name in fields:
            raise ValueError(f"duplicate second-bins field {name!r}")
        if name not in schema:
            raise ValueError(f"unexpected second-bins field {name!r}")
        expect_token(tokens, ":")
        shape = schema[name]
        if isinstance(shape, dict):
            fields[name] = read_bins_object(tokens, shape)
        elif shape is list:
            fields[name] = read_count_series(tokens)
        else:
            fields[name] = read_scalar(tokens, shape)
    expect_token(tokens, "}")
    return fields


def read_second_bins(path):
    with path.open("rb", buffering=0) as source:
        hashing = dispatch_bins.HashingReader(source)
        with io.BufferedReader(hashing) as buffered:
            encoding = json.detect_encoding(buffered.peek(4))
            with io.TextIOWrapper(buffered, encoding=encoding, errors="surrogatepass") as stream:
                tokens = second_bins_tokens(stream)
                summary = read_bins_object(tokens, SECOND_BINS_SCHEMA)
                if next(tokens, None) is not None:
                    raise ValueError("extra data after second-bins JSON object")
    return summary, hashing.sha256.hexdigest()


def read_schedule(summary):
    intended = summary.get("intended")
    if not isinstance(intended, list) or not 3 <= len(intended) <= 3600:
        raise ValueError("intended must describe a scheduled window of 3 to 3600 seconds")
    rate = intended[0]
    if type(rate) is not int or rate <= 0 or any(
        type(count) is not int or count != rate for count in intended
    ):
        raise ValueError("intended must contain identical positive integer counts")
    return rate, len(intended)


def same_summary(actual, expected):
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            same_summary(actual[name], value) for name, value in expected.items()
        )
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(
            same_summary(left, right) for left, right in zip(actual, expected)
        )
    return actual == expected


def read_write_counts(path, bins):
    counts = [0] * bins
    after_window = 0
    origin = None
    with path.open("rb", buffering=0) as source:
        before = os.fstat(source.fileno())
        hashing = dispatch_bins.HashingReader(source)
        with io.TextIOWrapper(io.BufferedReader(hashing), encoding="utf-8-sig", newline="") as stream:
            rows = csv.reader(stream, strict=True)
            header = next(rows, [])
            if len(header) != len(set(header)) or "" in header:
                raise ValueError("CSV column names must be nonempty and unique")
            phase, intended, send = (
                header.index(field) for field in ("phase", "intended_ns", "send_ns")
            )
            for row in rows:
                if len(row) != len(header):
                    raise ValueError(f"CSV line {rows.line_num} has an unexpected number of fields")
                if row[phase] != "measure":
                    continue
                if origin is None:
                    origin = int(row[intended])
                millisecond = (int(row[send]) - origin) // dispatch_bins.NS_PER_MILLISECOND
                if millisecond < 0:
                    raise ValueError(f"CSV line {rows.line_num} has a write before the window")
                if millisecond < bins:
                    counts[millisecond] += 1
                else:
                    after_window += 1
        after = os.fstat(source.fileno())
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        after.st_size, after.st_mtime_ns, after.st_ctime_ns
    ):
        raise ValueError("input CSV changed while counting writes")
    return counts, after_window, hashing.sha256.hexdigest()


def nearest_rank(counts, rank):
    for writes, frequency in sorted(counts.items()):
        rank -= frequency
        if rank <= 0:
            return writes
    raise ValueError("histogram does not cover the requested rank")


def reconcile(canonical, counts, after_window):
    step = dispatch_bins.MS_PER_SECOND
    sent_by_second = [sum(counts[start:start + step]) for start in range(0, len(counts), step)]
    if sent_by_second != canonical["sent"] or after_window != canonical["after_window"]["sent"]:
        raise ValueError("write counts do not match the canonical sent counts")

    frequencies = Counter(counts)
    in_window = sum(writes * frequency for writes, frequency in frequencies.items())
    if in_window + after_window != sum(canonical["intended"]):
        raise ValueError("histogram and spill do not account for all measured requests")

    bins = sum(frequencies.values())
    p99 = nearest_rank(frequencies, (99 * bins + 99) // 100)
    if {"bins": bins, "p99": p99, "max": max(frequencies)} != canonical["sent_per_ms"]:
        raise ValueError("histogram bin count, p99 or max does not match the canonical summary")
    return {str(writes): frequency for writes, frequency in frequencies.items()}, bins


def build_histogram(requests_path, second_bins_path):
    supplied, second_bins_sha256 = read_second_bins(second_bins_path)
    rate, seconds = read_schedule(supplied)
    canonical = dispatch_bins.read_summary(requests_path, rate, rate * seconds, seconds)
    if not same_summary(supplied, canonical):
        raise ValueError("second-bins JSON does not match the canonical summary of the input CSV")

    # The canonical checks apply to the second pass once its byte hash matches.
    bins = seconds * dispatch_bins.MS_PER_SECOND
    counts, after_window, requests_sha256 = read_write_counts(requests_path, bins)
    if requests_sha256 != canonical["input_sha256"]:
        raise ValueError("input CSV changed between canonical validation and histogram counting")
    frequencies, bins = reconcile(canonical, counts, after_window)
    return {
        "writes_per_ms_histogram": frequencies,
        "after_window_sent": after_window,
        "bins": bins,
        "requests_sha256": requests_sha256,
        "second_bins_sha256": second_bins_sha256,
    }


def publish(path, summary):
    with TemporaryDirectory(dir=path.parent) as folder:
        staged = Path(folder) / "histogram.json"
        dispatch_bins.write_summary(staged, summary)
        # Linking installs the complete file and fails if the destination exists.
        os.link(staged, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw_requests_csv", type=Path, metavar="RAW_REQUESTS_CSV")
    parser.add_argument("second_bins_json", type=Path, metavar="SECOND_BINS_JSON")
    parser.add_argument("output", type=Path, metavar="NEW_JSON")
    args = parser.parse_args()

    try:
        if os.path.lexists(args.output):
            raise FileExistsError(f"output already exists: {args.output}")
        summary = build_histogram(args.raw_requests_csv, args.second_bins_json)
        publish(args.output, summary)
    except (OSError, ValueError, csv.Error, RecursionError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()

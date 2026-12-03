#!/usr/bin/env python3
"""Compile the public wait-recv header as C and C++ for Linux x86-64."""

from pathlib import Path
import subprocess


FIXTURE = r"""
#include "junction/net/wait_recv.h"

#ifdef __cplusplus
#define CHECK(expr) static_assert((expr), #expr)
#define CHECK_TYPE(expr, type) CHECK(__is_same(decltype(expr), type))
#define ABI_ALIGNOF(type) alignof(type)
#else
#define CHECK(expr) _Static_assert((expr), #expr)
#define CHECK_TYPE(expr, type) CHECK(_Generic((expr), type: 1, default: 0))
#define ABI_ALIGNOF(type) _Alignof(type)
#endif

CHECK(JUNCTION_WAIT_RECV_CREATE == 0);
CHECK(JUNCTION_WAIT_RECV_ADD == 1);
CHECK(JUNCTION_WAIT_RECV_REMOVE == 2);
CHECK(JUNCTION_WAIT_RECV_WAIT == 3);
CHECK(JUNCTION_WAIT_RECV_BORROW == 5);
CHECK(JUNCTION_WAIT_RECV_RELEASE == 6);
CHECK(JUNCTION_WAIT_RECV_MAX_RESULTS == 8);
CHECK(JUNCTION_WAIT_RECV_GATEWAY_SLOT == 453);
CHECK(JUNCTION_WAIT_RECV_DISPATCH_SLOT == 511);

typedef struct junction_wait_recv_result result_t;
typedef struct junction_wait_recv_span span_t;

CHECK(sizeof(result_t) == 16);
CHECK(ABI_ALIGNOF(result_t) == 8);
CHECK(offsetof(result_t, user_data) == 0);
CHECK(offsetof(result_t, result) == 8);
CHECK_TYPE(((result_t *)0)->user_data, uint64_t);
CHECK_TYPE(((result_t *)0)->result, int64_t);

CHECK(sizeof(span_t) == 32);
CHECK(ABI_ALIGNOF(span_t) == 8);
CHECK(offsetof(span_t, user_data) == 0);
CHECK(offsetof(span_t, result) == 8);
CHECK(offsetof(span_t, data) == 16);
CHECK(offsetof(span_t, backing_bytes) == 24);
CHECK_TYPE(((span_t *)0)->user_data, uint64_t);
CHECK_TYPE(((span_t *)0)->result, int64_t);
CHECK_TYPE(((span_t *)0)->data, const void *);
CHECK_TYPE(((span_t *)0)->backing_bytes, uint64_t);

typedef long (*create_fn)(size_t);
typedef long (*add_fn)(int, int, void *, size_t, uint64_t);
typedef long (*remove_fn)(int, int);
typedef long (*wait_fn)(int, result_t *, size_t, int64_t);
typedef long (*borrow_fn)(int, span_t *, size_t, int64_t);
typedef long (*release_fn)(int);

CHECK_TYPE(&junction_wait_recv_create, create_fn);
CHECK_TYPE(&junction_wait_recv_add, add_fn);
CHECK_TYPE(&junction_wait_recv_remove, remove_fn);
CHECK_TYPE(&junction_wait_recv, wait_fn);
CHECK_TYPE(&junction_wait_recv_borrow, borrow_fn);
CHECK_TYPE(&junction_wait_recv_release, release_fn);

#ifdef __cplusplus
typedef int64_t (*dispatch_fn)(int64_t, int64_t, int64_t, int64_t, int64_t,
                               int64_t);
CHECK_TYPE(&junction_wait_recv_dispatch, dispatch_fn);
extern "C" int64_t junction_wait_recv_dispatch(int64_t, int64_t, int64_t,
                                               int64_t, int64_t, int64_t);
#endif
"""


def main():
    source = Path(__file__).resolve().parent / "src"
    for language, standard in (("c", "c11"), ("c++", "c++17")):
        subprocess.run(
            [
                "clang", "--target=x86_64-unknown-linux-gnu", "-ffreestanding",
                "-fsyntax-only", "-Wall", "-Wextra", "-Werror", "-pedantic-errors",
                "-std=" + standard, "-I", str(source), "-x", language, "-",
            ],
            input=FIXTURE,
            text=True,
            check=True,
        )
        print(f"{standard} public wait-recv ABI passed (Linux x86-64)")


if __name__ == "__main__":
    main()

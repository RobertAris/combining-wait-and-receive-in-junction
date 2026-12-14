"""Apply the common Caladan patch and check copied reads on offline RX queues."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


TCP_SOURCE = Path("runtime/net/tcp.c")
FUNCTIONS = (
    "tcp_wait_rx",
    "tcp_conn_shutdown_rx",
    "tcp_read_wait",
    "tcp_read_finish",
    "tcp_read2",
    "tcp_readv2",
)

# The retained trees lack the full Caladan build dependencies. Provide only the
# data structures and runtime hooks required by the verbatim production functions.
FIXTURE = r"""
#include <assert.h>
#include <errno.h>
#include <poll.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/uio.h>

#ifndef POLLRDHUP
#define POLLRDHUP 0x2000
#endif
#define TCP_FIN 0x01
#define MIN(a, b) ((a) < (b) ? (a) : (b))
#define unlikely(condition) (condition)

struct list_node {
    struct list_node *prev, *next;
};

struct list_head {
    struct list_node head;
};

static void list_head_init(struct list_head *q)
{
    q->head.prev = q->head.next = &q->head;
}

static bool list_empty(const struct list_head *q)
{
    return q->head.next == &q->head;
}

static void list_add_tail(struct list_head *q, struct list_node *node)
{
    node->next = &q->head;
    node->prev = q->head.prev;
    node->prev->next = node;
    q->head.prev = node;
}

static void list_del_from(struct list_head *q, struct list_node *node)
{
    assert(node != &q->head);
    assert(node->prev->next == node && node->next->prev == node);
    node->prev->next = node->next;
    node->next->prev = node->prev;
    node->prev = node->next = NULL;
}

#define list_top(q, type, member) \
    (list_empty(q) ? NULL : (type *)((char *)(q)->head.next - offsetof(type, member)))

#define list_pop(q, type, member) ({ \
    type *entry = list_top(q, type, member); \
    if (entry) \
        list_del_from(q, &entry->member); \
    entry; \
})

struct mbuf {
    struct list_node link;
    unsigned char *data;
    unsigned short len;
    uint8_t flags;
    uint32_t seg_seq;
    unsigned char payload[];
};

typedef struct tcpconn {
    struct {
        uint32_t rcv_nxt, rcv_wnd;
    } pcb;
    struct list_head rxq;
    bool lock, nonblocking, rx_closed, rx_exclusive;
    int err, poll_src, rx_wq;
    uint32_t winmax, tx_last_ack, tx_last_win;
} tcpconn_t;

static unsigned live_mbufs;

static void mbuf_free(struct mbuf *m)
{
    assert(live_mbufs > 0);
    live_mbufs--;
    free(m);
}

static unsigned int mbuf_length(const struct mbuf *m) { return m->len; }
static unsigned char *mbuf_data(struct mbuf *m) { return m->data; }

static unsigned char *mbuf_pull(struct mbuf *m, unsigned int len)
{
    unsigned char *data = m->data;
    assert(len <= m->len);
    m->len -= len;
    m->data += len;
    return data;
}

static void spin_lock_np(bool *lock) { assert(!*lock); *lock = true; }
static void spin_unlock_np(bool *lock) { assert(*lock); *lock = false; }
#define spin_lock_held(lock) (*(lock))
#define assert_spin_lock_held(lock) assert(spin_lock_held(lock))

static void poll_set(int *events, int mask) { *events |= mask; }
static void poll_clear(int *events, int mask) { *events &= ~mask; }

static void waitq_release(int *q, bool *lock) { assert(*lock); }
static void waitq_release_start(int *q, struct list_head *waiters, bool *lock)
{
    assert(*lock && list_empty(waiters));
}
static void waitq_release_finish(struct list_head *waiters)
{
    assert(list_empty(waiters));
}

/* These cases use nonblocking, non-peeking reads within one ACK threshold. */
static int waitq_wait(int *q, bool *lock) { abort(); }
static ssize_t tcp_read_peek(tcpconn_t *c, void *buf, size_t len, bool nb)
{
    abort();
}
static ssize_t tcp_readv_peek(tcpconn_t *c, const struct iovec *iov, int cnt, bool nb)
{
    abort();
}
static int tcp_tx_ack(tcpconn_t *c) { abort(); }

static bool wraps_gte(uint32_t a, uint32_t b) { return (int32_t)(a - b) >= 0; }

static size_t iov_len(const struct iovec *iov, int count)
{
    size_t len = 0;
    for (int i = 0; i < count; i++)
        len += iov[i].iov_len;
    return len;
}
"""

CASES = r"""
enum { START_SEQ = 1000, WINDOW = 64 };

static void init_conn(tcpconn_t *c)
{
    assert(live_mbufs == 0);
    *c = (tcpconn_t){
        .pcb = { .rcv_nxt = START_SEQ, .rcv_wnd = WINDOW },
        .winmax = WINDOW,
        .tx_last_ack = START_SEQ,
        .tx_last_win = WINDOW,
    };
    list_head_init(&c->rxq);
}

static struct mbuf *enqueue(tcpconn_t *c, const char *payload, uint8_t flags)
{
    size_t len = strlen(payload);
    uint32_t seq_len = len + ((flags & TCP_FIN) != 0);
    struct mbuf *m = malloc(sizeof(*m) + len);
    assert(m);
    *m = (struct mbuf){
        .data = m->payload,
        .len = len,
        .flags = flags,
        .seg_seq = c->pcb.rcv_nxt,
    };
    memcpy(m->payload, payload, len);
    list_add_tail(&c->rxq, &m->link);
    live_mbufs++;
    c->pcb.rcv_nxt += seq_len;
    c->pcb.rcv_wnd -= seq_len;
    poll_set(&c->poll_src, POLLIN);
    return m;
}

static ssize_t read_bytes(tcpconn_t *c, bool vectored, void *buf, size_t budget)
{
    if (!vectored)
        return tcp_read2(c, buf, budget, false, true);
    size_t first = budget < 2 ? budget : budget / 2;
    struct iovec iov[] = {
        { .iov_base = buf, .iov_len = first },
        { .iov_base = (char *)buf + first, .iov_len = budget - first },
    };
    return tcp_readv2(c, iov, budget < 2 ? 1 : 2, false, true);
}

static void expect_read(tcpconn_t *c, bool vectored, size_t budget, const char *expected)
{
    unsigned char out[16];
    size_t len = strlen(expected);
    assert(len <= budget && budget < sizeof(out));
    memset(out, 0xa5, sizeof(out));
    assert(read_bytes(c, vectored, out, budget) == (ssize_t)len);
    assert(memcmp(out, expected, len) == 0);
    for (size_t i = len; i < sizeof(out); i++)
        assert(out[i] == 0xa5);
    assert(!c->lock && !c->rx_exclusive);
}

static void expect_suffix(tcpconn_t *c, struct mbuf *m, const char *suffix, uint32_t seq)
{
    size_t len = strlen(suffix);
    assert(!c->rx_closed);
    assert(c->poll_src == POLLIN);
    assert(live_mbufs == 1 && list_top(&c->rxq, struct mbuf, link) == m);
    assert(m->link.next == &c->rxq.head && m->flags == TCP_FIN);
    assert(m->len == len && m->seg_seq == seq);
    assert(memcmp(m->data, suffix, len) == 0);
    /* A FIN takes one sequence number. Copied reads credit payload bytes. */
    assert(c->pcb.rcv_wnd == WINDOW - 1 - len);
}

static void expect_drained(tcpconn_t *c, bool vectored)
{
    assert(c->rx_closed && c->poll_src == POLLRDHUP);
    assert(list_empty(&c->rxq) && live_mbufs == 0);
    expect_read(c, vectored, 3, "");
    expect_read(c, vectored, 1, "");
    assert(c->pcb.rcv_wnd == WINDOW - 1);
}

static void check_repeated_partial_reads(bool vectored)
{
    tcpconn_t c;
    init_conn(&c);
    struct mbuf *fin = enqueue(&c, "abcdefghijk", TCP_FIN);

    expect_read(&c, vectored, 0, "");
    expect_suffix(&c, fin, "abcdefghijk", START_SEQ);
    expect_read(&c, vectored, 3, "abc");
    expect_suffix(&c, fin, "defghijk", START_SEQ + 3);
    expect_read(&c, vectored, 3, "def");
    expect_suffix(&c, fin, "ghijk", START_SEQ + 6);
    expect_read(&c, vectored, 5, "ghijk");
    expect_drained(&c, vectored);
}

static void check_two_mbufs(bool vectored)
{
    tcpconn_t c;
    init_conn(&c);
    enqueue(&c, "ab", 0);
    struct mbuf *fin = enqueue(&c, "cdefgh", TCP_FIN);

    /* Only four of six FIN bytes fit after the first mbuf uses two bytes. */
    expect_read(&c, vectored, 6, "abcdef");
    expect_suffix(&c, fin, "gh", START_SEQ + 6);
    expect_read(&c, vectored, 2, "gh");
    expect_drained(&c, vectored);
}

static void check_two_mbufs_exact_budget(bool vectored)
{
    tcpconn_t c;
    init_conn(&c);
    enqueue(&c, "ab", 0);
    enqueue(&c, "cdefgh", TCP_FIN);

    expect_read(&c, vectored, 8, "abcdefgh");
    expect_drained(&c, vectored);
}

static void check_empty_fin(bool vectored)
{
    tcpconn_t c;
    init_conn(&c);
    enqueue(&c, "ab", 0);
    struct mbuf *fin = enqueue(&c, "", TCP_FIN);

    expect_read(&c, vectored, 2, "ab");
    expect_suffix(&c, fin, "", START_SEQ + 2);
    expect_read(&c, vectored, 0, "");
    expect_suffix(&c, fin, "", START_SEQ + 2);
    expect_read(&c, vectored, 1, "");
    assert(c.rx_closed && c.poll_src == (POLLIN | POLLRDHUP));
    expect_read(&c, vectored, 1, "");
    assert(c.pcb.rcv_wnd == WINDOW - 1);
    /* Copied reads leave a standalone FIN queued for connection cleanup. */
    assert(live_mbufs == 1 && list_pop(&c.rxq, struct mbuf, link) == fin);
    mbuf_free(fin);
}

static void check_socket_status(bool vectored)
{
    tcpconn_t c;
    char out;
    init_conn(&c);
    assert(read_bytes(&c, vectored, &out, 1) == -EAGAIN);
    assert(!c.lock && c.pcb.rcv_wnd == WINDOW);

    /* Set the receive state left by an abortive close. */
    c.err = ECONNRESET;
    spin_lock_np(&c.lock);
    tcp_conn_shutdown_rx(&c);
    spin_unlock_np(&c.lock);
    assert(read_bytes(&c, vectored, &out, 1) == -ECONNRESET);
    assert(!c.lock && c.pcb.rcv_wnd == WINDOW);
}

int main(void)
{
    for (int vectored = 0; vectored <= 1; vectored++) {
        check_repeated_partial_reads(vectored);
        check_two_mbufs(vectored);
        check_two_mbufs_exact_budget(vectored);
        check_empty_fin(vectored);
        check_socket_status(vectored);
    }
    return 0;
}
"""


def production_functions(source):
    for name in FUNCTIONS:
        pattern = rf"^(?:static )?(?:int|ssize_t|void) {name}\([^;{{]*\)\n\{{.*?^\}}"
        match = re.search(pattern, source, re.MULTILINE | re.DOTALL)
        if match is None:
            raise ValueError(f"{TCP_SOURCE}: cannot locate production function {name}")
        line = 1 + source.count("\n", 0, match.start())
        yield f'#line {line} "{TCP_SOURCE}"\n{match[0]}\n'


def check_source(source, directory):
    harness = directory / "check-fin-read.c"
    executable = directory / "check-fin-read"
    harness.write_text(
        FIXTURE + "".join(production_functions(source.read_text()))
        + '\n#line 1 "fin-read-cases.c"\n' + CASES
    )
    subprocess.run(
        [
            os.environ.get("CC", "cc"), "-std=gnu11", "-g", "-O1",
            "-Wall", "-Wextra", "-Werror", "-Wno-unused-parameter",
            "-Wno-sign-compare",  # Retained tcp_readv2 compares off_t with size_t.
            "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
            "-fno-omit-frame-pointer", str(harness), "-o", str(executable),
        ],
        check=True, timeout=30,
    )
    subprocess.run([str(executable)], cwd=directory, check=True, timeout=10)


def main():
    root = Path(__file__).resolve().parents[1]
    retained = root / "extensions/borrowed"
    patch = root / "patches/caladan/0014-defer-eof-until-payload-consumed.patch"
    with tempfile.TemporaryDirectory(prefix="caladan-fin-read-") as tmp:
        directory = Path(tmp)
        diff = directory / "tcp.diff"
        with patch.open("rb") as mail:
            subprocess.run(
                ["git", "mailinfo", str(directory / "message"), str(diff)],
                stdin=mail, stdout=subprocess.DEVNULL, check=True, timeout=10,
            )
        for variant in ("baseline-source", "src"):
            tree = directory / variant
            source = tree / TCP_SOURCE
            source.parent.mkdir(parents=True)
            shutil.copyfile(retained / variant / "lib/caladan" / TCP_SOURCE, source)
            subprocess.run(
                ["git", "apply", "--whitespace=error", str(diff)],
                cwd=tree, check=True, timeout=10,
            )
            check_source(source, tree)
            print(f"{variant}: patched scalar and vectored FIN reads passed (ASan/UBSan).")


if __name__ == "__main__":
    main()

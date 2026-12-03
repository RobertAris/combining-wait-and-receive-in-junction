#!/usr/bin/env python3
"""Compile the overlay's TCP lease functions against a minimal local runtime."""

import re
import shutil
import subprocess
import tempfile
from pathlib import Path


CALADAN = Path(__file__).resolve().parent / "src" / "lib" / "caladan"
TCP_C = CALADAN / "runtime" / "net" / "tcp.c"

MOCK_RUNTIME = r"""
#include <assert.h>
#include <errno.h>
#include <poll.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <runtime/tcp.h>

#ifndef POLLRDHUP
#define POLLRDHUP 0x2000
#endif
#define TCP_FIN 0x01
#define TCP_ACK 0x10
#define MIN(a, b) ((a) < (b) ? (a) : (b))
#define unlikely(x) (x)
#define BUG_ON(x) assert(!(x))
#define WARN() assert(false)
#define store_release(ptr, val) (*(ptr) = (val))

enum {
	TCP_STATE_ESTABLISHED,
	TCP_STATE_FIN_WAIT1,
	TCP_STATE_CLOSE_WAIT,
	TCP_STATE_LAST_ACK,
	TCP_STATE_CLOSED,
};

struct list_node {
	struct list_node *next;
};

struct list_head {
	struct list_node *first, *last;
};

#define list_top(q, type, member) \
	((q)->first ? (type *)((char *)(q)->first - offsetof(type, member)) : NULL)

static void list_head_init(struct list_head *q)
{
	*q = (struct list_head){0};
}

static bool list_empty(const struct list_head *q)
{
	return q->first == NULL;
}

static void list_add_tail(struct list_head *q, struct list_node *node)
{
	node->next = NULL;
	if (q->last)
		q->last->next = node;
	else
		q->first = node;
	q->last = node;
}

static void list_del_from(struct list_head *q, struct list_node *node)
{
	/* The extracted functions only delete at the head. */
	assert(q->first == node);
	q->first = node->next;
	if (!q->first)
		q->last = NULL;
	node->next = NULL;
}

static void list_append_list(struct list_head *dst, struct list_head *src)
{
	if (list_empty(src))
		return;
	if (dst->last)
		dst->last->next = src->first;
	else
		dst->first = src->first;
	dst->last = src->last;
	list_head_init(src);
}

struct mbuf {
	struct list_node link;
	unsigned char storage[64];
	unsigned char *data;
	unsigned int len, head_len;
	unsigned int flags;
	uint32_t seg_seq;
	bool freed;
};

static unsigned char *mbuf_data(struct mbuf *m)
{
	assert(!m->freed);
	return m->data;
}

static unsigned int mbuf_length(struct mbuf *m)
{
	assert(!m->freed);
	return m->len;
}

static unsigned char *mbuf_pull(struct mbuf *m, unsigned int len)
{
	unsigned char *data = m->data;

	assert(!m->freed && len <= m->len);
	m->data += len;
	m->len -= len;
	return data;
}

static void mbuf_free(struct mbuf *m)
{
	assert(!m->freed);
	m->freed = true;
	memset(m->storage, 0, sizeof(m->storage));
}

static void mbuf_list_free(struct list_head *q)
{
	struct mbuf *m;

	while ((m = list_top(q, struct mbuf, link))) {
		list_del_from(q, &m->link);
		mbuf_free(m);
	}
}

typedef struct { bool held; } spinlock_t;
typedef struct { bool blocked; } waitq_t;
typedef struct {
	poll_notif_fn_t set_fn, clear_fn;
	unsigned int events;
} poll_source_t;

struct tcpconn {
	struct {
		int state;
		uint32_t rcv_nxt, rcv_wnd, snd_nxt;
	} pcb;
	struct {
		struct netaddr laddr, raddr;
	} e;
	spinlock_t lock;
	waitq_t rx_wq, tx_wq;
	poll_source_t poll_src;
	struct list_head rxq, rxq_ooo, txq;
	struct mbuf *tx_pending;
	bool rx_exclusive, rx_closed, tx_exclusive, tx_closed;
	unsigned int refs, acks;
	uint32_t winmax, tx_last_ack, tx_last_win;
	int err;
};

static unsigned int wakeups;
static struct list_node sleeper;

static bool spin_lock_held(const spinlock_t *lock)
{
	return lock->held;
}

#define assert_spin_lock_held(lock) assert(spin_lock_held(lock))

static void spin_lock_np(spinlock_t *lock)
{
	assert(!lock->held);
	lock->held = true;
}

static void spin_unlock_np(spinlock_t *lock)
{
	assert_spin_lock_held(lock);
	lock->held = false;
}

static int waitq_wait(waitq_t *q, spinlock_t *lock)
{
	(void)q;
	(void)lock;
	assert(false && "unexpected blocking wait");
	return -EINTR;
}

static void waitq_wait_uninterruptible(waitq_t *q, spinlock_t *lock)
{
	waitq_wait(q, lock);
}

static bool waitq_empty(waitq_t *q)
{
	return !q->blocked;
}

static void waitq_release_start(waitq_t *q, struct list_head *waiters,
				spinlock_t *lock)
{
	assert_spin_lock_held(lock);
	if (q->blocked) {
		q->blocked = false;
		list_add_tail(waiters, &sleeper);
	}
}

static void waitq_release_finish(struct list_head *waiters)
{
	if (!list_empty(waiters)) {
		list_del_from(waiters, &sleeper);
		wakeups++;
	}
}

static void waitq_release(waitq_t *q, spinlock_t *lock)
{
	struct list_head waiters = {0};

	waitq_release_start(q, &waiters, lock);
	waitq_release_finish(&waiters);
}

static void poll_set(poll_source_t *poll, unsigned int events)
{
	poll->events |= events;
}

static void poll_clear(poll_source_t *poll, unsigned int events)
{
	poll->events &= ~events;
}

static void poll_cb(unsigned long data, unsigned int events)
{
	(void)data;
	(void)events;
}

static tcpconn_t *tcp_conn_get(tcpconn_t *c)
{
	assert(c->refs > 0);
	c->refs++;
	return c;
}

static void tcp_conn_put(tcpconn_t *c)
{
	assert(c->refs > 0);
	if (--c->refs == 0) {
		assert(c->pcb.state == TCP_STATE_CLOSED && !c->rx_exclusive);
		assert(list_empty(&c->rxq) && list_empty(&c->rxq_ooo));
	}
}

static bool wraps_gte(uint32_t a, uint32_t b)
{
	return (int32_t)(a - b) >= 0;
}

static void advertised(tcpconn_t *c)
{
	c->tx_last_ack = c->pcb.rcv_nxt;
	c->tx_last_win = c->pcb.rcv_wnd;
}

static int tcp_tx_ack(tcpconn_t *c)
{
	assert_spin_lock_held(&c->lock);
	assert(c->refs && !c->err && c->pcb.state != TCP_STATE_CLOSED);
	c->acks++;
	advertised(c);
	return 0;
}

#define tcp_debug_state_change(c, old, new) ((void)0)

static void tcp_timer_update(tcpconn_t *c)
{
	assert_spin_lock_held(&c->lock);
}

static int tcp_tx_ctl(tcpconn_t *c, uint8_t flags, const void *opts)
{
	assert_spin_lock_held(&c->lock);
	assert(flags == (TCP_FIN | TCP_ACK) && !opts);
	return 0;
}

static void tcp_tx_raw_rst(struct netaddr l, struct netaddr r, uint32_t seq)
{
	(void)l;
	(void)r;
	(void)seq;
	assert(false && "unexpected outgoing reset");
}

void tcp_conn_shutdown_rx(tcpconn_t *c);
"""

CASES = r"""
static void init_conn(tcpconn_t *c)
{
	*c = (tcpconn_t){0};
	c->pcb.state = TCP_STATE_ESTABLISHED;
	c->refs = 2; /* application and TCP state machine */
	c->winmax = c->pcb.rcv_wnd = 16;
	c->pcb.rcv_nxt = UINT32_MAX - 17;
	c->poll_src.set_fn = c->poll_src.clear_fn = poll_cb;
	wakeups = 0;
}

static void init_mbuf(struct mbuf *m, const char *payload, unsigned int flags)
{
	*m = (struct mbuf){0};
	m->head_len = sizeof(m->storage);
	m->data = m->storage + 7;
	m->len = strlen(payload);
	assert(7 + m->len <= m->head_len);
	memcpy(m->data, payload, m->len);
	m->flags = flags;
}

static void enqueue_rx(tcpconn_t *c, struct mbuf *m, bool ready)
{
	unsigned int seq_len = m->len + !!(m->flags & TCP_FIN);

	spin_lock_np(&c->lock);
	assert(seq_len <= c->pcb.rcv_wnd);
	m->seg_seq = c->pcb.rcv_nxt;
	c->pcb.rcv_nxt += seq_len;
	c->pcb.rcv_wnd -= seq_len;
	list_add_tail(&c->rxq, &m->link);
	if (ready)
		poll_set(&c->poll_src, POLLIN);
	spin_unlock_np(&c->lock);
}

static void assert_empty_lease(const struct tcp_rx_lease *lease)
{
	assert(!lease->data && !lease->len && !lease->backing_bytes);
	assert(!lease->conn && !lease->mbuf);
}

static void test_partial_and_full(void)
{
	struct tcp_rx_lease lease = {0}, other = {0};
	struct mbuf first, next;
	tcpconn_t c;
	unsigned char *original;
	uint32_t seq;

	init_conn(&c);
	tcp_release_rx(&lease);
	assert_empty_lease(&lease);
	assert(tcp_borrow_rx(&c, 1, &lease) == -EAGAIN);
	init_mbuf(&first, "abcdef", 0);
	init_mbuf(&next, "ghijklmnop", 0);
	enqueue_rx(&c, &first, false);
	advertised(&c);
	original = first.data;
	seq = first.seg_seq;
	assert(tcp_borrow_rx(&c, 0, &lease) == -EINVAL);
	assert_empty_lease(&lease);
	assert(tcp_borrow_rx(&c, 2, &lease) == 2);
	assert(lease.data == original && lease.len == 2);
	assert(lease.conn == &c && lease.mbuf == &first);
	assert(lease.backing_bytes == sizeof(first.storage));
	assert(memcmp(lease.data, "ab", 2) == 0);
	assert(c.rx_exclusive && c.refs == 3 && c.pcb.rcv_wnd == 10);
	assert(!first.freed && first.data == original && first.len == 6);
	assert(tcp_borrow_rx(&c, 1, &lease) == -EINVAL);
	assert(lease.data == original && lease.len == 2);
	assert(tcp_borrow_rx(&c, 1, &other) == -EAGAIN);
	assert_empty_lease(&other);

	enqueue_rx(&c, &next, false);
	advertised(&c);
	assert(c.pcb.rcv_wnd == 0 && c.acks == 0);
	c.rx_wq.blocked = true;
	tcp_release_rx(&lease);
	assert_empty_lease(&lease);
	assert(!c.rx_exclusive && c.refs == 2 && c.pcb.rcv_wnd == 2);
	assert(first.data == original + 2 && first.len == 4);
	assert(first.seg_seq == seq + 2 && !first.freed && !next.freed);
	assert(c.acks == 0 && wakeups == 1 && (c.poll_src.events & POLLIN));
	tcp_release_rx(&lease);
	assert(c.pcb.rcv_wnd == 2 && c.refs == 2 && c.acks == 0 && wakeups == 1);

	assert(tcp_borrow_rx(&c, SIZE_MAX, &lease) == 4);
	assert(lease.data == original + 2 && lease.mbuf == &first);
	assert(lease.backing_bytes == sizeof(first.storage));
	assert(memcmp(lease.data, "cdef", 4) == 0 && c.pcb.rcv_wnd == 2);
	tcp_release_rx(&lease);
	assert(first.freed && !next.freed && c.pcb.rcv_wnd == 6 && c.acks == 1);
	assert(c.tx_last_win == 6 && (c.poll_src.events & POLLIN));

	assert(tcp_borrow_rx(&c, 10, &lease) == 10 && lease.data == next.data);
	assert(c.pcb.rcv_wnd == 6 && c.acks == 1);
	tcp_release_rx(&lease);
	assert(next.freed && list_empty(&c.rxq) && c.pcb.rcv_wnd == c.winmax);
	assert(!c.rx_exclusive && c.refs == 2 && c.acks == 2);
	assert(!(c.poll_src.events & POLLIN));
	assert(tcp_borrow_rx(&c, 1, &lease) == -EAGAIN);
	assert_empty_lease(&lease);
}

static void test_fin(void)
{
	struct tcp_rx_lease lease = {0};
	struct mbuf fin;
	tcpconn_t c;
	unsigned char *original;
	const unsigned int spans[] = {2, 2, 1};
	size_t offset = 0;

	init_conn(&c);
	c.pcb.state = TCP_STATE_CLOSE_WAIT;
	init_mbuf(&fin, "abcde", TCP_FIN);
	enqueue_rx(&c, &fin, true);
	advertised(&c);
	original = fin.data;
	for (size_t i = 0; i < sizeof(spans) / sizeof(spans[0]); i++) {
		assert(tcp_borrow_rx(&c, 2, &lease) == spans[i]);
		assert(lease.data == original + offset && !c.rx_closed);
		assert(c.pcb.rcv_wnd == 10 + offset);
		offset += spans[i];
		tcp_release_rx(&lease);
		assert(c.pcb.rcv_wnd == 10 + offset);
		assert(c.rx_closed == (offset == 5) && fin.freed == c.rx_closed);
		assert(c.poll_src.events & POLLIN);
		assert_empty_lease(&lease);
	}
	assert(c.acks == 1 && c.refs == 2 && list_empty(&c.rxq));
	assert(c.poll_src.events & POLLRDHUP);
	assert(tcp_borrow_rx(&c, 1, &lease) == 0);

	init_conn(&c);
	c.pcb.state = TCP_STATE_CLOSE_WAIT;
	init_mbuf(&fin, "", TCP_FIN);
	enqueue_rx(&c, &fin, true);
	c.rx_wq.blocked = true;
	assert(tcp_borrow_rx(&c, 1, &lease) == 0);
	assert_empty_lease(&lease);
	assert(fin.freed && list_empty(&c.rxq) && c.rx_closed);
	assert((c.poll_src.events & (POLLIN | POLLRDHUP)) == (POLLIN | POLLRDHUP));
	assert(c.pcb.rcv_wnd == 15 && c.acks == 0 && c.refs == 2 && wakeups == 1);
	assert(tcp_borrow_rx(&c, 1, &lease) == 0);
}

static void test_reset_and_removal(void)
{
	struct tcp_rx_lease lease = {0}, other = {0};
	struct mbuf first, next, ooo;
	tcpconn_t c;

	init_conn(&c);
	init_mbuf(&first, "abcdefgh", 0);
	init_mbuf(&next, "ij", 0);
	init_mbuf(&ooo, "kl", 0);
	enqueue_rx(&c, &first, true);
	enqueue_rx(&c, &next, true);
	list_add_tail(&c.rxq_ooo, &ooo.link);
	advertised(&c);
	assert(tcp_borrow_rx(&c, 4, &lease) == 4 && lease.data == first.data);
	spin_lock_np(&c.lock);
	tcp_conn_fail(&c, ECONNRESET);
	spin_unlock_np(&c.lock);
	assert(ooo.freed && !first.freed && !next.freed && c.refs == 2);
	assert(c.pcb.rcv_wnd == 6 && c.rx_exclusive && c.rx_closed);
	assert(tcp_borrow_rx(&c, 4, &other) == -ECONNRESET);
	assert_empty_lease(&other);
	tcp_close(&c);
	assert(c.refs == 1 && !c.poll_src.set_fn && !c.poll_src.clear_fn);
	assert(memcmp(lease.data, "abcd", 4) == 0);
	tcp_release_rx(&lease);
	assert_empty_lease(&lease);
	assert(first.freed && next.freed && list_empty(&c.rxq));
	assert(c.pcb.rcv_wnd == 10 && c.acks == 0 && c.refs == 0 && !c.rx_exclusive);
	tcp_release_rx(&lease);
	assert(c.pcb.rcv_wnd == 10 && c.acks == 0 && c.refs == 0);
}

static void test_read_shutdown(void)
{
	struct tcp_rx_lease lease = {0};
	struct mbuf first, next;
	tcpconn_t c;

	init_conn(&c);
	init_mbuf(&first, "abcd", 0);
	init_mbuf(&next, "ef", 0);
	enqueue_rx(&c, &first, true);
	enqueue_rx(&c, &next, true);
	advertised(&c);
	assert(tcp_borrow_rx(&c, 4, &lease) == 4);
	spin_lock_np(&c.lock);
	tcp_conn_shutdown_rx(&c);
	spin_unlock_np(&c.lock);
	assert(c.pcb.rcv_wnd == 10 && !first.freed && !next.freed);
	tcp_release_rx(&lease);
	assert(first.freed && next.freed && list_empty(&c.rxq));
	assert(c.pcb.rcv_wnd == 14 && c.acks == 0 && c.refs == 2);
	assert((c.poll_src.events & (POLLIN | POLLRDHUP)) == (POLLIN | POLLRDHUP));
	assert(tcp_borrow_rx(&c, 1, &lease) == 0);
	assert_empty_lease(&lease);
}

static void test_protocol_close_with_pending_fin(void)
{
	struct tcp_rx_lease lease = {0};
	struct mbuf fin;
	tcpconn_t c;

	init_conn(&c);
	c.pcb.state = TCP_STATE_LAST_ACK;
	c.tx_closed = true;
	init_mbuf(&fin, "abcd", TCP_FIN);
	enqueue_rx(&c, &fin, true);
	advertised(&c);
	assert(tcp_borrow_rx(&c, 4, &lease) == 4);
	/* LAST_ACK can become CLOSED before the application consumes the FIN. */
	spin_lock_np(&c.lock);
	tcp_conn_set_state(&c, TCP_STATE_CLOSED);
	spin_unlock_np(&c.lock);
	tcp_conn_put(&c);
	assert(!c.rx_closed && c.refs == 2 && memcmp(lease.data, "abcd", 4) == 0);
	tcp_release_rx(&lease);
	assert_empty_lease(&lease);
	assert(fin.freed && c.rx_closed && c.refs == 1 && c.acks == 0);
	assert(c.pcb.rcv_wnd == 15 && tcp_borrow_rx(&c, 1, &lease) == 0);
	tcp_close(&c);
	assert(c.refs == 0);
}

int main(void)
{
	test_partial_and_full();
	test_fin();
	test_reset_and_removal();
	test_read_shutdown();
	test_protocol_close_with_pending_fin();
	puts("Caladan TCP lease fixture passed");
	return 0;
}
"""


def production_functions():
    source = TCP_C.read_text()
    names = (
        "tcp_wait_rx",
        "tcp_borrow_rx",
        "tcp_release_rx",
        "tcp_conn_set_state",
        "tcp_conn_fail",
        "tcp_conn_shutdown_rx",
        "tcp_conn_shutdown_tx",
        "tcp_close",
    )
    for name in names:
        # These definitions use an unindented opening and closing brace.
        pattern = rf"^(?:static )?(?:int|ssize_t|void) {name}\([^;]*?\)\n\{{\n.*?^\}}"
        matches = list(re.finditer(pattern, source, re.MULTILINE | re.DOTALL))
        if len(matches) != 1:
            raise ValueError(f"Expected one definition of {name} in {TCP_C}")
        match = matches[0]
        line = source.count("\n", 0, match.start()) + 1
        yield f'#line {line} "runtime/net/tcp.c"\n{match.group()}\n'


def main():
    compiler = shutil.which("clang") or shutil.which("cc")
    if compiler is None:
        raise SystemExit("The Caladan TCP lease fixture requires clang or cc")

    with tempfile.TemporaryDirectory(prefix="caladan-lease-") as directory:
        temp = Path(directory)
        includes = temp / "runtime"
        includes.mkdir()
        (includes / "net.h").write_text(
            "#include <stdbool.h>\n#include <stdint.h>\n"
            "struct netaddr { uint32_t ip; uint16_t port; };\n"
            "typedef struct bind_token bind_token_t;\n"
        )
        (includes / "poll.h").write_text(
            "typedef void (*poll_notif_fn_t)(unsigned long, unsigned int);\n"
        )
        fixture = temp / "fixture.c"
        fixture.write_text(
            MOCK_RUNTIME + "\n".join(production_functions())
            + '\n#line 1 "lease_cases.c"\n' + CASES
        )
        binary = temp / "fixture"
        subprocess.run(
            [
                compiler, "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                "-I", str(temp), "-I", str(CALADAN / "inc"),
                str(fixture), "-o", str(binary),
            ],
            check=True,
        )
        subprocess.run([str(binary)], check=True)


if __name__ == "__main__":
    main()

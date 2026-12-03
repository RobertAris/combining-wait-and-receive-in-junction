/* Run under the matching Junction runtime. Exercise interruption of an empty wait. */
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <time.h>
#include <unistd.h>

#include "junction/net/wait_recv.h"

static volatile sig_atomic_t delivered;
static pthread_t owner;
static int send_status;

static void handle_signal(int sig)
{
    delivered = sig;
}

static void *notify(void *unused)
{
    (void)unused;
    struct timespec pause = {.tv_nsec = 50000000};
    while (nanosleep(&pause, &pause) && errno == EINTR) {}
    send_status = pthread_kill(owner, SIGUSR1);
    return NULL;
}

int main(void)
{
    struct sigaction action = {.sa_handler = handle_signal};
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGUSR1, &action, NULL)) return 2;
    owner = pthread_self();
    long set = junction_wait_recv_create(64);
    if (set < 0) return 2;
    pthread_t sender;
    if (pthread_create(&sender, NULL, notify, NULL)) return 2;
    struct junction_wait_recv_result record;
    long waited = junction_wait_recv((int)set, &record, 1, 750000);
    if (pthread_join(sender, NULL)) return 2;
    long poll_result = junction_wait_recv((int)set, &record, 1, 0);
    int close_status = close((int)set);
    printf("{\"wait\":%ld,\"poll_after\":%ld,\"signal\":%d,\"send_status\":%d,\"close\":%d}\n",
           waited, poll_result, (int)delivered, send_status, close_status);
    return !(waited == -EINTR && poll_result == 0 && delivered == SIGUSR1 &&
             send_status == 0 && close_status == 0);
}

/* Run inside patched Junction. A Linux peer sends D, waits for A, then resets. */
#include <arpa/inet.h>
#include <errno.h>
#include <inttypes.h>
#include <netinet/in.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#include "junction/net/wait_recv.h"

int main(int argc, char **argv)
{
    struct sockaddr_in addr = {.sin_family = AF_INET};
    if (argc != 3 || inet_pton(AF_INET, argv[1], &addr.sin_addr) != 1)
        return 2;
    char *end = NULL;
    long port = strtol(argv[2], &end, 10);
    if (end == argv[2] || *end || port < 1 || port > 65535)
        return 2;
    addr.sin_port = htons((unsigned short)port);

    unsigned char buffer[64] = {0};
    const uint64_t cookie = 995;
    struct junction_wait_recv_result result = {0};
    int listen_fd = socket(AF_INET, SOCK_STREAM, 0), peer = -1;
    long set = -1, count = -1, terminal = 0, repeat = -1;
    int registered = 0, success = 0;
    if (listen_fd < 0 || bind(listen_fd, (struct sockaddr *)&addr, sizeof(addr)) ||
        listen(listen_fd, 1)) {
        perror("listen or bind");
        goto done;
    }
    fprintf(stderr, "LISTENING %ld\n", port);
    fflush(stderr);
    peer = accept(listen_fd, NULL, NULL);
    if (peer < 0 || recv(peer, buffer, 1, 0) != 1 || buffer[0] != 'H')
        goto done;
    set = junction_wait_recv_create(sizeof(buffer));
    if (set < 0 || junction_wait_recv_add((int)set, peer, buffer, sizeof(buffer), cookie) != 0)
        goto done;
    registered = 1;
    if (send(peer, "R", 1, MSG_NOSIGNAL) != 1)
        goto done;
    count = junction_wait_recv((int)set, &result, 1, 2000000);
    if (count != 1 || result.user_data != cookie || result.result != 1 || buffer[0] != 'D')
        goto done;
    if (send(peer, "A", 1, MSG_NOSIGNAL) != 1)
        goto done;
    count = junction_wait_recv((int)set, &result, 1, 2000000);
    terminal = result.result;
    if (count != 1 || result.user_data != cookie || terminal != -ECONNRESET)
        goto done;
    repeat = junction_wait_recv((int)set, &result, 1, 10000);
    success = repeat == 0;
done:
    if (registered && junction_wait_recv_remove((int)set, peer) != 0)
        success = 0;
    if (set >= 0 && close((int)set) != 0) success = 0;
    if (peer >= 0 && close(peer) != 0) success = 0;
    if (listen_fd >= 0 && close(listen_fd) != 0) success = 0;
    printf("{\"success\":%s,\"last_count\":%ld,\"terminal\":%ld,\"repeat_count\":%ld}\n",
           success ? "true" : "false", count, terminal, repeat);
    return success ? 0 : 1;
}

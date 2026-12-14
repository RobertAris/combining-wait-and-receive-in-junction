#ifndef ECHO_WAIT_OCCUPANCY_H
#define ECHO_WAIT_OCCUPANCY_H

#include <stddef.h>
#include <stdint.h>

#define ECHO_WAIT_OCCUPANCY_MAX_RECORDS 8

struct echo_wait_occupancy {
    uint64_t hist[ECHO_WAIT_OCCUPANCY_MAX_RECORDS + 1];
    uint64_t positive_records;
    uint64_t bytes;
    uint64_t nonpositive_records;
};

// Observe one successful wait with at most ECHO_WAIT_OCCUPANCY_MAX_RECORDS
// records. An empty result still contributes to hist[0].
// Bins count distinct positive cookies, while record and byte totals include
// every positive length, even for repeated cookies.
static inline void echo_wait_observe(struct echo_wait_occupancy *occupancy,
                                     const uint64_t *cookies, const int64_t *lengths,
                                     size_t count)
{
    size_t distinct = 0;
    for (size_t i = 0; i < count; ++i) {
        if (lengths[i] <= 0) {
            ++occupancy->nonpositive_records;
            continue;
        }

        ++occupancy->positive_records;
        occupancy->bytes += (uint64_t)lengths[i];
        size_t prior;
        for (prior = 0; prior < i; ++prior) {
            if (lengths[prior] > 0 && cookies[prior] == cookies[i])
                break;
        }
        if (prior == i)
            ++distinct;
    }
    ++occupancy->hist[distinct];
}

#endif

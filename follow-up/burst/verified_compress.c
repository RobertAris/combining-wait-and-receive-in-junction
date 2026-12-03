#define _POSIX_C_SOURCE 200809L

#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include <zlib.h>

enum {
    RECORD_COUNT = 64,
    TILE_BYTES = 4 * 1024,
    RECORD_BYTES = 16 * TILE_BYTES,
    MAX_SECONDS = 300,
};

#define NS_PER_SECOND UINT64_C(1000000000)
#define SAMPLE_INTERVAL_NS UINT64_C(10000000)
#define PROGRAM_VERSION "1"

struct workspace {
    unsigned char records[RECORD_COUNT][RECORD_BYTES];
    unsigned char restored[RECORD_BYTES];
    uLong compressed_capacity;
    unsigned char compressed[];
};

struct sample {
    uint64_t monotonic_ns;
    uint64_t thread_cpu_ns;
    uint64_t units;
    uint64_t verified_bytes;
    uint64_t compressed_bytes;
};

static unsigned int parse_seconds(const char *text)
{
    unsigned int seconds = 0;
    for (; *text != '\0'; ++text) {
        if (*text < '0' || *text > '9')
            return 0;
        seconds = 10 * seconds + (unsigned int)(*text - '0');
        if (seconds > MAX_SECONDS)
            return 0;
    }
    return seconds;
}

static void pretouch(void *buffer, size_t size)
{
    /* Volatile stores force page touches even for buffers overwritten later. */
    volatile unsigned char *bytes = buffer;
    for (size_t i = 0; i < size; ++i)
        bytes[i] = 0;
}

static void fill_corpus(struct workspace *work)
{
    for (size_t i = 0; i < RECORD_COUNT; ++i) {
        unsigned char *record = work->records[i];
        /* xorshift32 with a distinct fixed nonzero seed and one byte per step. */
        uint32_t state = UINT32_C(0x9e3779b9) + (uint32_t)i;
        for (size_t j = 0; j < TILE_BYTES; ++j) {
            state ^= state << 13;
            state ^= state >> 17;
            state ^= state << 5;
            record[j] = (unsigned char)(state & UINT32_C(0xff));
        }
        for (size_t offset = TILE_BYTES; offset < RECORD_BYTES; offset += TILE_BYTES)
            memcpy(record + offset, record, TILE_BYTES);
    }
}

static bool verify_record(struct workspace *work, size_t index, uLongf *compressed_size)
{
    const unsigned char *record = work->records[index];
    *compressed_size = work->compressed_capacity;
    int ret = compress2(work->compressed, compressed_size, record, RECORD_BYTES, 1);
    if (ret != Z_OK) {
        fprintf(stderr, "verified_compress: compress2 failed on record %zu (zlib %d)\n",
                index, ret);
        return false;
    }

    uLongf restored_size = RECORD_BYTES;
    ret = uncompress(work->restored, &restored_size, work->compressed, *compressed_size);
    if (ret != Z_OK) {
        fprintf(stderr, "verified_compress: uncompress failed on record %zu (zlib %d)\n",
                index, ret);
        return false;
    }
    if (restored_size != RECORD_BYTES || memcmp(work->restored, record, RECORD_BYTES) != 0) {
        fprintf(stderr, "verified_compress: verification failed on record %zu\n", index);
        return false;
    }
    return true;
}

static bool read_clock(clockid_t clock, const char *name, uint64_t *ns)
{
    struct timespec now;
    if (clock_gettime(clock, &now) != 0) {
        perror(name);
        return false;
    }
    *ns = (uint64_t)now.tv_sec * NS_PER_SECOND + (uint64_t)now.tv_nsec;
    return true;
}

static bool measure(struct workspace *work, uint64_t duration_ns,
                    struct sample *samples, size_t *sample_count)
{
    size_t index = 0;
    struct sample current = {0};
    if (!read_clock(CLOCK_MONOTONIC, "CLOCK_MONOTONIC", &current.monotonic_ns) ||
        !read_clock(CLOCK_THREAD_CPUTIME_ID, "CLOCK_THREAD_CPUTIME_ID", &current.thread_cpu_ns))
        return false;

    samples[0] = current;
    *sample_count = 1;
    const uint64_t start_ns = current.monotonic_ns;
    uint64_t previous_ns = start_ns;

    for (;;) {
        uLongf compressed_size;
        if (!verify_record(work, index, &compressed_size))
            return false;
        index = (index + 1) % RECORD_COUNT;
        ++current.units;
        current.verified_bytes += RECORD_BYTES;
        current.compressed_bytes += compressed_size;

        if (!read_clock(CLOCK_MONOTONIC, "CLOCK_MONOTONIC", &current.monotonic_ns))
            return false;
        if (current.monotonic_ns < previous_ns) {
            fputs("verified_compress: CLOCK_MONOTONIC moved backwards\n", stderr);
            return false;
        }
        previous_ns = current.monotonic_ns;

        const bool done = current.monotonic_ns - start_ns >= duration_ns;
        const struct sample *last = &samples[*sample_count - 1];
        if (done || current.monotonic_ns - last->monotonic_ns >= SAMPLE_INTERVAL_NS) {
            if (!read_clock(CLOCK_THREAD_CPUTIME_ID, "CLOCK_THREAD_CPUTIME_ID",
                            &current.thread_cpu_ns))
                return false;
            if (current.thread_cpu_ns < last->thread_cpu_ns) {
                fputs("verified_compress: CLOCK_THREAD_CPUTIME_ID moved backwards\n", stderr);
                return false;
            }
            samples[(*sample_count)++] = current;
        }
        if (done)
            return true;
    }
}

static bool write_csv(FILE *output, const struct sample *samples, size_t count)
{
    if (fputs("monotonic_ns,thread_cpu_ns,units,verified_bytes,compressed_bytes\n", output) == EOF)
        return false;
    for (size_t i = 0; i < count; ++i) {
        const struct sample *row = &samples[i];
        if (fprintf(output, "%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 "\n",
                    row->monotonic_ns, row->thread_cpu_ns, row->units,
                    row->verified_bytes, row->compressed_bytes) < 0)
            return false;
    }
    return true;
}

int main(int argc, char **argv)
{
    const unsigned int seconds = argc == 3 ? parse_seconds(argv[1]) : 0;
    if (seconds == 0) {
        fputs("usage: verified_compress SECONDS OUTPUT.csv (SECONDS is an integer in 1..300)\n",
              stderr);
        return EXIT_FAILURE;
    }

    FILE *output = fopen(argv[2], "wx");
    if (output == NULL) {
        perror(argv[2]);
        return EXIT_FAILURE;
    }

    const uLong capacity = compressBound(RECORD_BYTES);
    struct workspace *work = malloc(sizeof(*work) + capacity);
    const uint64_t duration_ns = seconds * NS_PER_SECOND;
    /* Record at most one intermediate row per interval, plus baseline and stop. */
    const size_t sample_bytes = (duration_ns / SAMPLE_INTERVAL_NS + 2) * sizeof(struct sample);
    struct sample *samples = malloc(sample_bytes);
    size_t sample_count = 0;
    int status = EXIT_FAILURE;
    if (work == NULL || samples == NULL) {
        fputs("verified_compress: buffer allocation failed\n", stderr);
        goto cleanup;
    }

    work->compressed_capacity = capacity;
    fill_corpus(work);
    pretouch(work->restored, sizeof(work->restored));
    pretouch(work->compressed, capacity);
    pretouch(samples, sample_bytes);

    for (size_t i = 0; i < RECORD_COUNT; ++i) {
        uLongf compressed_size;
        if (!verify_record(work, i, &compressed_size))
            goto cleanup;
    }

    if (!measure(work, duration_ns, samples, &sample_count))
        goto cleanup;
    if (!write_csv(output, samples, sample_count)) {
        perror("verified_compress: write CSV");
        goto cleanup;
    }
    status = EXIT_SUCCESS;

cleanup:
    if (fclose(output) == EOF) {
        perror("verified_compress: close CSV");
        status = EXIT_FAILURE;
    }
    if (status == EXIT_SUCCESS &&
        (fprintf(stderr, "verified_compress version=%s zlibVersion=%s completed_units=%" PRIu64 "\n",
                 PROGRAM_VERSION, zlibVersion(), samples[sample_count - 1].units) < 0 ||
         fflush(stderr) == EOF)) {
        perror("verified_compress: write summary");
        status = EXIT_FAILURE;
    }
    free(samples);
    free(work);
    return status;
}

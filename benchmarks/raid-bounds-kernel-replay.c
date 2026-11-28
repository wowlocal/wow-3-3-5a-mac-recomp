#include <arm_neon.h>
#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

typedef struct {
    uint64_t ordinal, begin, end;
    uint32_t stack, caller, mxcsr;
    uint32_t pointers[5];
    uint32_t axes[3][3];
    uint32_t input[6], before[6], after[6];
    uint32_t reserved;
} BoundsRecord;
_Static_assert(sizeof(BoundsRecord) == 168, "Unexpected capture layout");

typedef struct {
    float axes[3][3];
    float input[6], before[6];
} Arguments;

static __attribute__((noinline)) void original_order(const Arguments *args, float out[6])
{
    memcpy(out, args->before, 6 * sizeof(float));
    for (unsigned component = 0; component < 3; component++) {
        for (unsigned axis = 0; axis < 3; axis++) {
            float a = args->axes[axis][component] * args->input[axis];
            float b = args->axes[axis][component] * args->input[axis + 3];
            if (b > a) {
                out[component] = a + out[component];
                out[component + 3] = b + out[component + 3];
            } else {
                out[component] = b + out[component];
                out[component + 3] = a + out[component + 3];
            }
        }
    }
}

static inline float32x4_t load_three(const float *words)
{
    return vcombine_f32(vld1_f32(words), vdup_n_f32(words[2]));
}

static inline void store_three(float *dst, float32x4_t v)
{
    vst1_f32(dst, vget_low_f32(v));
    dst[2] = vgetq_lane_f32(v, 2);
}

static __attribute__((noinline)) void vector_order(const Arguments *args, float out[6])
{
    float32x4_t lo = load_three(args->before);
    float32x4_t hi = load_three(args->before + 3);
    for (unsigned axis = 0; axis < 3; axis++) {
        float32x4_t coefficients = load_three(args->axes[axis]);
        float32x4_t a = vmulq_n_f32(coefficients, args->input[axis]);
        float32x4_t b = vmulq_n_f32(coefficients, args->input[axis + 3]);
        uint32x4_t ordered = vcgtq_f32(b, a);
        lo = vaddq_f32(vbslq_f32(ordered, a, b), lo);
        hi = vaddq_f32(vbslq_f32(ordered, b, a), hi);
    }
    store_three(out, lo);
    store_three(out + 3, hi);
}

static int overlaps(uint32_t a, unsigned asz, uint32_t b, unsigned bsz)
{
    return (uint64_t)a < (uint64_t)b + bsz && (uint64_t)b < (uint64_t)a + asz;
}

static int finite_words(const uint32_t *words, unsigned count)
{
    for (unsigned n = 0; n < count; n++)
        if ((words[n] & UINT32_C(0x7f800000)) == UINT32_C(0x7f800000))
            return 0;
    return 1;
}

static int disjoint_output(const BoundsRecord *row)
{
    for (unsigned axis = 0; axis < 3; axis++) {
        if (overlaps(row->pointers[4], 24, row->pointers[axis], 12))
            return 0;
    }
    return !overlaps(row->pointers[4], 24, row->pointers[3], 24);
}

static double run_kernel(void (*kernel)(const Arguments *, float *),
                         const Arguments *records, size_t count, uint32_t *checksum)
{
    const unsigned passes = 128;
    uint32_t sum = 0;
    uint64_t start = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID);
    for (unsigned repeat = 0; repeat < passes; repeat++) {
        for (size_t i = 0; i < count; i++) {
            float result[6];
            uint32_t words[6];
            kernel(&records[i], result);
            memcpy(words, result, sizeof words);
            for (unsigned n = 0; n < 6; n++)
                sum += words[n];
        }
    }
    uint64_t stop = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID);
    *checksum = sum;
    return (double)(stop - start) / (count * passes);
}

static uint64_t positive_tick(const char *text)
{
    char *end;
    errno = 0;
    unsigned long long n = strtoull(text, &end, 10);
    return errno || *end || !*text ? 0 : (uint64_t)n;
}

int main(int argc, char **argv)
{
    if (argc != 5) {
        fprintf(stderr, "usage: %s BOUNDS_BIN START_UPTIME_NS END_UPTIME_NS SAMPLE_STRIDE\n", argv[0]);
        return 1;
    }
    uint64_t first = positive_tick(argv[2]), last = positive_tick(argv[3]);
    uint64_t stride = positive_tick(argv[4]);
    if (!first || first >= last || !stride || pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0))
        return 1;
    FILE *file = fopen(argv[1], "rb");
    if (!file)
        return 1;
    const size_t capacity = 32768;
    Arguments *arguments = malloc(capacity * sizeof(*arguments));
    if (!arguments) {
        fclose(file);
        return 1;
    }
    BoundsRecord row;
    size_t selected = 0, used = 0, alias = 0, unusual = 0;
    uint64_t previous = 0, previous_end = 0;
    int error = 0;
    size_t bytes;
    while ((bytes = fread(&row, 1, sizeof row, file)) == sizeof row) {
        if (row.ordinal <= previous || row.ordinal % stride || row.begin < previous_end ||
            row.end < row.begin || !row.stack || !row.caller || row.reserved) {
            error = 1;
            break;
        }
        previous = row.ordinal;
        previous_end = row.end;
        if (row.begin < first || row.end > last)
            continue;

        selected++;
        if (!disjoint_output(&row)) {
            alias++;
            continue;
        }
        if ((row.mxcsr & UINT32_C(0xffc0)) != UINT32_C(0x1f80) ||
            !finite_words(row.axes[0], 3) || !finite_words(row.axes[1], 3) || !finite_words(row.axes[2], 3) ||
            !finite_words(row.input, 6) || !finite_words(row.before, 6) || !finite_words(row.after, 6)) {
            unusual++;
            continue;
        }
        if (used == capacity) {
            error = 1;
            break;
        }
        Arguments *input = &arguments[used++];
        memcpy(input->axes, row.axes, sizeof row.axes);
        memcpy(input->input, row.input, sizeof row.input);
        memcpy(input->before, row.before, sizeof row.before);
        float scalar[6], vector[6];
        original_order(input, scalar);
        vector_order(input, vector);
        if (memcmp(scalar, row.after, sizeof scalar) || memcmp(vector, row.after, sizeof vector)) {
            fprintf(stderr, "Replay mismatch at ordinal %" PRIu64 " from %#x\n", row.ordinal, row.caller);
            error = 1;
            break;
        }
    }
    if (ferror(file) || bytes != 0)
        error = 1;
    fclose(file);
    if (error || used == 0) {
        free(arguments);
        return 1;
    }
    uint32_t checksum[4];
    double timing[4];
    timing[0] = run_kernel(original_order, arguments, used, &checksum[0]);
    timing[1] = run_kernel(vector_order, arguments, used, &checksum[1]);
    timing[2] = run_kernel(vector_order, arguments, used, &checksum[2]);
    timing[3] = run_kernel(original_order, arguments, used, &checksum[3]);
    free(arguments);
    if (checksum[0] != checksum[1] || checksum[0] != checksum[2] || checksum[0] != checksum[3])
        return 1;
    printf("{\"selected\": %zu, \"matches\": %zu, \"alias\": %zu, \"other_float_controls_or_nonfinite\": %zu, "
           "\"output_words\": %zu, \"order\": [\"scalar\", \"vector\", \"vector\", \"scalar\"], "
           "\"thread_cpu_nanoseconds_per_call\": [%.4f, %.4f, %.4f, %.4f], \"checksum\": %u}\n",
           selected, used, alias, unusual, 6 * used, timing[0], timing[1], timing[2], timing[3], checksum[0]);
    return 0;
}

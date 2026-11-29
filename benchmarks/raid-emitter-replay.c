/* Run complete original i386 emitter calls from owned snapshots on an isolated worker. */
#include "m32_particle_replay_capture.h"
#include "ocerz/cpu.h"
#include "ocerz/flags.h"
#include "ocerz/interp.h"
#include "ocerz/jit.h"
#include "ocerz/m32.h"
#include "ocerz/mem.h"
#include "ocerz/syscall.h"
#include "ocerz/vm.h"

#include <inttypes.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

enum {
    CALL = 0x8831a9, RETURN = 0x8831ae, CS32 = 0x0f,
    STACK_SIZE = 8192, MAX_JOB_PAGES = 512, MAX_ACTIVE_SPANS = 65536,
};

typedef struct {
    char magic[4];
    uint32_t text, text_size, cases;
} ReplayHeader;

typedef struct {
    uint32_t address, size;
} Span;

typedef struct {
    FILE *input;
    OcerzVM vm;
    uint64_t page_size;
    uint64_t code_first, code_end;
    uint32_t text, text_size;
    uint32_t pages[MAX_JOB_PAGES];
    size_t page_count;
} Replay;

_Noreturn static void fail(const char *problem)
{
    fprintf(stderr, "Emitter replay: %s\n", problem);
    exit(1);
}

static void exact_read(FILE *file, void *dst, size_t bytes)
{
    if (fread(dst, 1, bytes, file) != bytes) fail("truncated snapshot");
}

static void restore_cpu(OcerzCPU *cpu, const EmitterCPUState *saved)
{
    ocerz_cpu_reset(cpu);
    memcpy(cpu->gpr, saved->gpr, sizeof saved->gpr);
    cpu->rip = CALL;
    cpu->mode32 = 1;
    cpu->cs_sel = CS32;
    cpu->seg_sel[OCERZ_SREG_CS] = CS32;
    cpu->rflags = saved->rflags;
    cpu->cc_src = saved->cc_src;
    cpu->cc_dst = saved->cc_dst;
    cpu->cc_op = saved->cc_op;
    cpu->mxcsr = saved->mxcsr;
    cpu->fcw = saved->fcw;
    cpu->fsw = saved->fsw;
    cpu->ftw = saved->ftw;
    cpu->ftop = saved->ftop;
    cpu->fpr_x_ok = saved->fpr_x_ok;
    memcpy(cpu->xmm, saved->xmm, sizeof saved->xmm);
    memcpy(cpu->fpr, saved->fpr, sizeof saved->fpr);
    memcpy(cpu->fpr_xm, saved->fpr_xm, sizeof saved->fpr_xm);
    memcpy(cpu->fpr_xe, saved->fpr_xe, sizeof saved->fpr_xe);
}

static void map_span(Replay *replay, uint32_t address, uint32_t size, int writable)
{
    if (!size) return;
    uint64_t end = (uint64_t)address + size;
    if (address < 4096 || end > (1ull << 32)) fail("invalid guest span");
    for (uint64_t page = address & ~(replay->page_size - 1); page < end; page += replay->page_size) {
        if (page >= replay->code_first && page < replay->code_end) {
            if (writable) fail("emitter result aliases its instructions");
            continue;
        }
        if (ocerz_addr_readable(page))
            continue;
        if (replay->page_count == MAX_JOB_PAGES ||
            ocerz_map_fixed(page, replay->page_size, PROT_READ | PROT_WRITE) != OCERZ_OK)
            fail("out of isolated snapshot memory");
        replay->pages[replay->page_count++] = (uint32_t)page;
    }
}

static void stage_inputs(Replay *replay)
{
    FILE *file = replay->input;
    unsigned char payload[65536];
    uint32_t nspans;
    exact_read(file, &nspans, sizeof nspans);
    if (!nspans || nspans > MAX_ACTIVE_SPANS) fail("invalid span count");
    uint64_t previous = 0;
    for (uint32_t i = 0; i < nspans; i++) {
        Span span;
        exact_read(file, &span, sizeof span);
        uint64_t end = (uint64_t)span.address + span.size;
        if (span.size == 0 || span.size > sizeof payload || span.address <= previous)
            fail("invalid input layout");
        previous = end;
        exact_read(file, payload, span.size);
        map_span(replay, span.address, span.size, 0);
        if (span.address < replay->code_end && replay->code_first < end) {
            if (span.address < replay->text || end > (uint64_t)replay->text + replay->text_size ||
                memcmp(m32_h(span.address), payload, span.size))
                fail("snapshot disagrees with original guest text");
        } else {
            memcpy(m32_h(span.address), payload, span.size);
        }
    }
}

static int run_emitter(OcerzVM *vm)
{
    OcerzCPU *cpu = &vm->cpu;
    uint64_t fpcr = ocerz_afp_guest();
    for (unsigned step = 0; step < 200000 && cpu->rip != RETURN; step++) {
        int status = ocerz_jit_step(vm, cpu);
        if (status == OCERZ_EUNSUP)
            status = ocerz_interp_step(vm, cpu);
        if (status != OCERZ_STEP_OK) {
            fprintf(stderr, "i386 execution stopped at %#" PRIx64 " status %d\n", cpu->rip, status);
            ocerz_afp_restore(fpcr);
            return 0;
        }
    }
    ocerz_afp_restore(fpcr);
    return cpu->rip == RETURN;
}

static unsigned compare_cpu(OcerzCPU *cpu, const EmitterCPUState *expected, OcerzCPU *state)
{
    restore_cpu(state, expected);
    ocerz_flags_materialize(cpu);
    ocerz_flags_materialize(state);
    unsigned mismatch = 0;
    if (memcmp(cpu->gpr, state->gpr, sizeof expected->gpr)) mismatch |= 1u;
    if (cpu->rflags != state->rflags) mismatch |= 2u;
    if (memcmp(cpu->xmm, state->xmm, sizeof expected->xmm)) mismatch |= 4u;
    if (cpu->mxcsr != state->mxcsr) mismatch |= 8u;
    if (cpu->fcw != state->fcw || cpu->fsw != state->fsw ||
        cpu->ftw != state->ftw || cpu->ftop != state->ftop)
        mismatch |= 16u;
    for (unsigned slot = 0; slot < 8; slot++) {
        unsigned bit = 1u << slot;
        if (!(cpu->ftw & bit)) continue;
        if (memcmp(&cpu->fpr[slot], &state->fpr[slot], sizeof(double))
                || ((cpu->fpr_x_ok ^ state->fpr_x_ok) & bit)
                || ((cpu->fpr_x_ok & bit) && (cpu->fpr_xm[slot] != state->fpr_xm[slot]
                                             || cpu->fpr_xe[slot] != state->fpr_xe[slot])))
            mismatch |= 32u;
    }
    return mismatch;
}

static void *replay_calls(void *opaque)
{
    Replay *replay = opaque;
    FILE *file = replay->input;
    ReplayHeader header;
    exact_read(file, &header, sizeof header);
    if (memcmp(header.magic, "WER2", 4) || header.text < 4096 || !header.text_size ||
        header.text_size > 32 * 1024 * 1024 || !header.cases || header.cases > EMITTER_REPLAY_CAPACITY * 2 ||
        header.text > CALL || (uint64_t)header.text + header.text_size <= RETURN + 1)
        fail("invalid snapshot header");
    replay->page_size = (uint64_t)sysconf(_SC_PAGESIZE);
    if (!replay->page_size || (replay->page_size & (replay->page_size - 1)))
        fail("invalid host page size");
    replay->text = header.text;
    replay->text_size = header.text_size;
    replay->code_first = header.text & ~(replay->page_size - 1);
    replay->code_end = ((uint64_t)header.text + header.text_size + replay->page_size - 1)
                       & ~(replay->page_size - 1);
    if (ocerz_mem_init(0, 0x100000000ull) != OCERZ_OK || ocerz_vm_init(&replay->vm) != OCERZ_OK ||
        ocerz_map_fixed(replay->code_first, replay->code_end - replay->code_first,
                        PROT_READ | PROT_WRITE) != OCERZ_OK)
        fail("unable to initialize private i386 VM");
    exact_read(file, m32_h(header.text), header.text_size);
    if (ocerz_protect(replay->code_first, replay->code_end - replay->code_first, PROT_READ | PROT_EXEC) != OCERZ_OK)
        fail("unable to protect original guest text");
    ocerz_ldt_install(CS32, 0, 0xfffff, 0xfb, 1, 0, 1);
    ocerz_afp_enable();
    ocerz_vm_install_handlers(&replay->vm);
    if (!replay->vm.jit) fail("unable to initialize AArchX code generation");

    OcerzCPU expected_cpu;
    uint64_t total_bytes = 0, total_particles = 0;
    unsigned register_mismatches[6] = {0}, mismatched_state = 0, mismatched_outputs = 0;
    for (uint32_t job = 0; job < header.cases; job++) {
        EmitterReplayRow sample;
        exact_read(file, &sample, sizeof sample);
        uint32_t stack = (uint32_t)sample.before.gpr[OCERZ_RSP];
        if (sample.bytes > EMITTER_REPLAY_PAYLOAD || sample.emitter > UINT32_MAX - 0x230 ||
            (sample.stride != 24 && sample.stride != 36) ||
            !sample.selected || sample.selected > EMITTER_REPLAY_LIMIT || sample.count > sample.selected ||
            sample.bytes != sample.count * 4 * sample.stride ||
            stack < STACK_SIZE + 4096 || stack > UINT32_MAX - 32)
            fail("invalid complete emitter call");
        map_span(replay, stack - STACK_SIZE, STACK_SIZE + 32, 1);
        map_span(replay, sample.emitter, 0x230, 1);
        map_span(replay, sample.layout, sizeof sample.cursor, 1);
        if (sample.stride == 24) map_span(replay, sample.normal, sizeof sample.normal_words, 1);
        map_span(replay, sample.destination, sample.bytes, 1);
        if (sample.bytes)
            memset(m32_h(sample.destination), 0xa5, sample.bytes);
        stage_inputs(replay);
        restore_cpu(&replay->vm.cpu, &sample.before);
        if (!run_emitter(&replay->vm)) fail("the captured emitter did not return");
        unsigned registers = compare_cpu(&replay->vm.cpu, &sample.after, &expected_cpu);
        if (registers) {
            for (unsigned bit = 0; bit < 6; bit++)
                register_mismatches[bit] += (registers >> bit) & 1;
            if (mismatched_state++ < 6)
                fprintf(stderr, "Output CPU state differs in call %u (mask %#x)\n", job + 1, registers);
        }
        const uint32_t count = m32_rd(sample.emitter + 0x1c);
        const int vertices_differ = sample.bytes && memcmp(m32_h(sample.destination), sample.payload, sample.bytes);
        const int bounds_differ = memcmp(m32_h(sample.emitter + 0x218), sample.bounds, sizeof sample.bounds);
        const int layout_differs = memcmp(m32_h(sample.layout), sample.cursor, sizeof sample.cursor);
        const int normal_differs = sample.stride == 24 &&
                                   memcmp(m32_h(sample.normal), sample.normal_words, sizeof sample.normal_words);
        if (count != sample.count || vertices_differ || bounds_differ || layout_differs || normal_differs) {
            mismatched_outputs++;
            fprintf(stderr, "Original output varies in call %u (count %u/%u, vertices %d, bounds %d, layout %d, normal %d)\n",
                    job + 1, count, sample.count, vertices_differ != 0, bounds_differ != 0,
                    layout_differs != 0, normal_differs != 0);
        }
        total_bytes += sample.bytes;
        total_particles += sample.count;
        while (replay->page_count) {
            uint32_t page = replay->pages[--replay->page_count];
            if (ocerz_unmap(page, replay->page_size) != OCERZ_OK) fail("unable to release captured input pages");
        }
    }
    if (fgetc(file) != EOF || ferror(file)) fail("unexpected trailing snapshot data");
    printf("{\"emitter_calls\":%u,\"particles\":%" PRIu64 ",\"vertex_bytes\":%" PRIu64
           ",\"output_mismatches\":%u,\"cpu_state_mismatches\":%u,\"state_fields\":[%u,%u,%u,%u,%u,%u]}\n",
           header.cases, total_particles, total_bytes, mismatched_outputs, mismatched_state,
           register_mismatches[0], register_mismatches[1], register_mismatches[2],
           register_mismatches[3], register_mismatches[4], register_mismatches[5]);
    return (void *)(uintptr_t)(mismatched_outputs || mismatched_state);
}

int main(int argc, char **argv)
{
    if (argc != 2) fail("usage: test_emitter_replay CAPTURE_FILE");
    if (setenv("OCERZ_NO_CHAIN", "1", 1) || setenv("OCERZ_NO_RAS", "1", 1) ||
        setenv("OCERZ_TCACHE", "off", 1))
        fail("unable to configure bounded execution");
    static Replay replay;
    replay.input = fopen(argv[1], "rb");
    if (!replay.input) fail("cannot open snapshot file");
    pthread_t worker;
    void *result;
    if (pthread_create(&worker, NULL, replay_calls, &replay) || pthread_join(worker, &result))
        fail("unable to run the private VM on its worker");
    fclose(replay.input);
    return (int)(uintptr_t)result;
}

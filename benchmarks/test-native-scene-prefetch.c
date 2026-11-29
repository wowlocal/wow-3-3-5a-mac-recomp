/* Check the address form used by the JIT on this host without reading a page. */
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/mman.h>
#include <unistd.h>

int main(void)
{
    int page = getpagesize();
    void *base = mmap(NULL, (size_t)page, PROT_NONE, MAP_PRIVATE | MAP_ANON, -1, 0);
    assert(base != MAP_FAILED);
    uint32_t guest = UINT32_MAX - 15;
    uint32_t offset, before, after;
    __asm__ volatile(
        "cmp %w[guest], %w[guest]\n"
        "mrs %x[before], nzcv\n"
        "add %w[offset], %w[guest], #32\n"
        "prfm pldl1keep, [%[base], %w[offset], uxtw]\n"
        "mrs %x[after], nzcv"
        : [offset] "=&r"(offset), [before] "=&r"(before), [after] "=&r"(after)
        : [base] "r"(base), [guest] "r"(guest)
        : "cc", "memory");
    assert(offset == 16 && before == after);
    assert(munmap(base, (size_t)page) == 0);
    puts("{\"protected_page_hint_faulted\":false,\"guest_wrap_address\":16,\"nzcv_changed\":false}");
    return 0;
}

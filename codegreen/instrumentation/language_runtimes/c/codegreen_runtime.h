#ifndef CODEGREEN_RUNTIME_H
#define CODEGREEN_RUNTIME_H

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

/*
 * CodeGreen Runtime API for C
 * Links against libcodegreen-nemb.so
 *
 * Invocation tracking is handled automatically by the NEMB C++ backend.
 */

/**
 * Initialize the energy measurement backend.
 * Returns 1 on success, 0 on failure.
 */
int nemb_initialize();

/**
 * Check energy measurement without starting it: loads the config and detects, initializes and
 * self-tests providers (honoring CODEGREEN_PROVIDERS) exactly as nemb_initialize does, then
 * releases them. Starts no sampler thread, records no markers, writes no exit report.
 * Returns the number of usable providers; 0 when none or on error (reason on stderr).
 */
int nemb_probe();

/**
 * Mark a checkpoint in the energy measurement stream.
 * @param name The name of the checkpoint (e.g. "function_entry:main")
 */
void nemb_mark_checkpoint(const char* name);

#if defined(_MSC_VER)
#define CODEGREEN_NOINLINE __declspec(noinline)
#else
#define CODEGREEN_NOINLINE __attribute__((noinline, unused))
#endif

/**
 * Format "type:name:id" and hand it to the NEMB backend. Kept out of line so the formatting buffer lives in this
 * helper's frame, not in every instrumented function's (a recursive function pays nothing per level). The buffer is
 * sized from its inputs, so no name is ever truncated; an allocation failure aborts loudly.
 */
static CODEGREEN_NOINLINE void codegreen__mark(const char *type, const char *name, const char *id) {
    char local[256];
    size_t size = strlen(type) + strlen(name) + strlen(id) + 3;
    char *buffer = size <= sizeof(local) ? local : (char *)malloc(size);
    if (!buffer) {
        fputs("codegreen: out of memory formatting a checkpoint name\n", stderr);
        abort();
    }
    snprintf(buffer, size, "%s:%s:%s", type, name, id);
    nemb_mark_checkpoint(buffer);
    if (buffer != local) free(buffer);
}

/** Checkpoint macro. The invocation counter (#inv_N) is added by the backend. */
#define codegreen_checkpoint(id, name, type) codegreen__mark(type, name, id)

#ifdef __cplusplus
}
#endif

#endif // CODEGREEN_RUNTIME_H


#ifndef SHUFU_DUPLEX_H
#define SHUFU_DUPLEX_H

#include <stdbool.h>
#include <stddef.h>

#include "shufu_tools.h"

#ifdef __cplusplus
extern "C" {
#endif

#ifndef SHUFU_DUPLEX_LINE_CAPACITY
#define SHUFU_DUPLEX_LINE_CAPACITY 1024
#endif

#define SHUFU_DUPLEX_ID_CAPACITY 32
#define SHUFU_DUPLEX_TOKEN_CAPACITY 40
#define SHUFU_DUPLEX_CODE_CAPACITY 8

enum {
    SHUFU_DUPLEX_OK = 0,
    SHUFU_DUPLEX_INVALID = -1,
    SHUFU_DUPLEX_OVERFLOW = -2,
    SHUFU_DUPLEX_SEND_FAILED = -3,
    SHUFU_DUPLEX_NOT_READY = -4
};

typedef enum {
    SHUFU_DUPLEX_STATE_IDLE = 0,
    SHUFU_DUPLEX_STATE_WAIT_OK = 1,
    SHUFU_DUPLEX_STATE_READY = 2
} shufu_duplex_state_t;

typedef int (*shufu_duplex_send_fn)(const char *frame, size_t length, void *user_ctx);
typedef void (*shufu_duplex_persist_fn)(
    unsigned long last_seq,
    const char *token,
    void *user_ctx
);

typedef struct {
    char line[SHUFU_DUPLEX_LINE_CAPACITY];
    size_t length;
    unsigned long last_seq;
    shufu_duplex_state_t state;
    int dropping;
    const shufu_tool_registry_t *registry;
    shufu_duplex_send_fn send;
    void *send_ctx;
    shufu_duplex_persist_fn persist;
    void *persist_ctx;
    char node_id[SHUFU_DUPLEX_ID_CAPACITY];
    char token[SHUFU_DUPLEX_TOKEN_CAPACITY];
} shufu_duplex_ctx_t;

void shufu_duplex_init(
    shufu_duplex_ctx_t *ctx,
    const shufu_tool_registry_t *registry,
    shufu_duplex_send_fn send,
    void *send_ctx
);

void shufu_duplex_set_persist(
    shufu_duplex_ctx_t *ctx,
    shufu_duplex_persist_fn persist,
    void *persist_ctx
);

int shufu_duplex_restore(
    shufu_duplex_ctx_t *ctx,
    const char *node_id,
    const char *token,
    unsigned long last_seq
);

int shufu_duplex_feed(
    shufu_duplex_ctx_t *ctx,
    const char *data,
    size_t length
);

int shufu_duplex_send_pair(
    shufu_duplex_ctx_t *ctx,
    const char *node_id,
    const char *code
);

int shufu_duplex_send_hello(shufu_duplex_ctx_t *ctx);

int shufu_duplex_report_sensor(
    shufu_duplex_ctx_t *ctx,
    const char *name,
    const char *value_json
);

#ifdef __cplusplus
}
#endif

#endif

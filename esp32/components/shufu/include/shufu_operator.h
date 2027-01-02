#ifndef SHUFU_OPERATOR_H
#define SHUFU_OPERATOR_H

#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
    SHUFU_OPERATOR_OK = 0,
    SHUFU_OPERATOR_INVALID = -1,
    SHUFU_OPERATOR_UNKNOWN = -2
};

typedef struct {
    bool lamp_on;
} shufu_operator_t;

void shufu_operator_init(shufu_operator_t *operator_state);

int shufu_operator_observe(
    const shufu_operator_t *operator_state,
    char *json,
    size_t json_capacity
);

int shufu_operator_execute(
    shufu_operator_t *operator_state,
    const char *name,
    const char *arguments_json
);

#ifdef __cplusplus
}
#endif

#endif

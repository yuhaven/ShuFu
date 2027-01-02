#include "shufu_operator.h"

#include <stdio.h>
#include <string.h>

void shufu_operator_init(shufu_operator_t *operator_state) {
    if (operator_state != NULL) {
        operator_state->lamp_on = false;
    }
}

int shufu_operator_observe(
    const shufu_operator_t *operator_state,
    char *json,
    size_t json_capacity
) {
    int written;
    if (operator_state == NULL || json == NULL || json_capacity == 0) {
        return SHUFU_OPERATOR_INVALID;
    }
    written = snprintf(
        json,
        json_capacity,
        "{\"lamp\":%s}",
        operator_state->lamp_on ? "true" : "false"
    );
    if (written < 0 || (size_t)written >= json_capacity) {
        return SHUFU_OPERATOR_INVALID;
    }
    return SHUFU_OPERATOR_OK;
}

int shufu_operator_execute(
    shufu_operator_t *operator_state,
    const char *name,
    const char *arguments_json
) {
    if (operator_state == NULL || name == NULL || arguments_json == NULL) {
        return SHUFU_OPERATOR_INVALID;
    }
    if (strcmp(name, "set_output") != 0) {
        return SHUFU_OPERATOR_UNKNOWN;
    }
    if (strstr(arguments_json, "\"name\":\"lamp\"") == NULL &&
        strstr(arguments_json, "\"name\": \"lamp\"") == NULL) {
        return SHUFU_OPERATOR_INVALID;
    }
    if (strstr(arguments_json, "\"on\":true") != NULL ||
        strstr(arguments_json, "\"on\": true") != NULL) {
        operator_state->lamp_on = true;
        return SHUFU_OPERATOR_OK;
    }
    if (strstr(arguments_json, "\"on\":false") != NULL ||
        strstr(arguments_json, "\"on\": false") != NULL) {
        operator_state->lamp_on = false;
        return SHUFU_OPERATOR_OK;
    }
    return SHUFU_OPERATOR_INVALID;
}

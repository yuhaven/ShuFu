#include <stdio.h>
#include <string.h>

#include "shufu_operator.h"

static int has_true(const char *line, const char *key) {
    char pattern[64];
    snprintf(pattern, sizeof(pattern), "\"%s\":true", key);
    if (strstr(line, pattern) != NULL) {
        return 1;
    }
    snprintf(pattern, sizeof(pattern), "\"%s\": true", key);
    return strstr(line, pattern) != NULL;
}

int main(void) {
    shufu_operator_t operator_state;
    char line[512];
    char facts[128];

    shufu_operator_init(&operator_state);
    while (fgets(line, sizeof(line), stdin) != NULL) {
        if (strstr(line, "\"op\":\"quit\"") != NULL || strstr(line, "\"op\": \"quit\"") != NULL) {
            break;
        }
        if (strstr(line, "\"op\":\"observe\"") != NULL || strstr(line, "\"op\": \"observe\"") != NULL) {
            if (shufu_operator_observe(&operator_state, facts, sizeof(facts)) != SHUFU_OPERATOR_OK) {
                fputs("{\"ok\":false,\"error\":\"observe\"}\n", stdout);
            } else {
                printf("{\"ok\":true,\"facts\":%s}\n", facts);
            }
            fflush(stdout);
            continue;
        }
        if (strstr(line, "\"op\":\"set_output\"") != NULL || strstr(line, "\"op\": \"set_output\"") != NULL) {
            char arguments[128];
            int on = has_true(line, "on");
            snprintf(arguments, sizeof(arguments), "{\"name\":\"lamp\",\"on\":%s}", on ? "true" : "false");
            if (shufu_operator_execute(&operator_state, "set_output", arguments) != SHUFU_OPERATOR_OK) {
                fputs("{\"ok\":false,\"error\":\"set_output\"}\n", stdout);
            } else if (shufu_operator_observe(&operator_state, facts, sizeof(facts)) != SHUFU_OPERATOR_OK) {
                fputs("{\"ok\":false,\"error\":\"observe_after\"}\n", stdout);
            } else {
                printf("{\"ok\":true,\"facts\":%s}\n", facts);
            }
            fflush(stdout);
            continue;
        }
        fputs("{\"ok\":false,\"error\":\"unknown\"}\n", stdout);
        fflush(stdout);
    }
    return 0;
}

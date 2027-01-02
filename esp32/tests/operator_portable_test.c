#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "shufu_operator.h"

int main(void) {
    shufu_operator_t operator_state;
    char before[64];
    char after[64];

    shufu_operator_init(&operator_state);
    assert(shufu_operator_observe(&operator_state, before, sizeof(before)) == SHUFU_OPERATOR_OK);
    assert(strcmp(before, "{\"lamp\":false}") == 0);

    assert(shufu_operator_execute(
               &operator_state,
               "set_output",
               "{\"name\":\"lamp\",\"on\":true}"
           ) == SHUFU_OPERATOR_OK);
    assert(shufu_operator_observe(&operator_state, after, sizeof(after)) == SHUFU_OPERATOR_OK);
    assert(strcmp(after, "{\"lamp\":true}") == 0);
    assert(strcmp(before, after) != 0);

    assert(shufu_operator_execute(
               &operator_state,
               "set_output",
               "{\"name\":\"lamp\",\"on\":false}"
           ) == SHUFU_OPERATOR_OK);
    assert(shufu_operator_observe(&operator_state, after, sizeof(after)) == SHUFU_OPERATOR_OK);
    assert(strcmp(after, "{\"lamp\":false}") == 0);
    return 0;
}

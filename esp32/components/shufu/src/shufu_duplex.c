#include "shufu_duplex.h"

#include <stdio.h>
#include <string.h>

_Static_assert(sizeof(shufu_duplex_ctx_t) <= 2048, "shufu_duplex_ctx_t exceeds 2048 bytes");
_Static_assert(SHUFU_DUPLEX_LINE_CAPACITY == 1024, "duplex line buffer must stay 1024 bytes");

static int copy_bounded(char *dest, size_t dest_capacity, const char *src) {
    size_t length;
    if (dest == NULL || dest_capacity == 0 || src == NULL) {
        return SHUFU_DUPLEX_INVALID;
    }
    length = strlen(src);
    if (length == 0 || length >= dest_capacity) {
        return SHUFU_DUPLEX_INVALID;
    }
    memcpy(dest, src, length + 1);
    return SHUFU_DUPLEX_OK;
}

static const char *skip_ws(const char *cursor, const char *end) {
    while (cursor < end && (*cursor == ' ' || *cursor == '\t')) {
        cursor++;
    }
    return cursor;
}

static int json_find_key(const char *json, const char *key, const char **value_out) {
    const char *cursor;
    const char *end;
    const char *after_key;
    size_t key_length;
    int in_string = 0;
    int escape = 0;
    int depth = 0;

    if (json == NULL || key == NULL || value_out == NULL) {
        return SHUFU_DUPLEX_INVALID;
    }
    key_length = strlen(key);
    end = json + strlen(json);
    cursor = json;
    while (cursor < end) {
        char value = *cursor;
        if (in_string) {
            if (escape) {
                escape = 0;
            } else if (value == '\\') {
                escape = 1;
            } else if (value == '"') {
                in_string = 0;
            }
            cursor++;
            continue;
        }
        if (value == '"') {
            if (depth == 1 && (size_t)(end - cursor) > key_length + 1 &&
                strncmp(cursor + 1, key, key_length) == 0 && cursor[1 + key_length] == '"') {
                after_key = skip_ws(cursor + key_length + 2, end);
                if (after_key < end && *after_key == ':') {
                    *value_out = skip_ws(after_key + 1, end);
                    return SHUFU_DUPLEX_OK;
                }
            }
            in_string = 1;
            cursor++;
            continue;
        }
        if (value == '{' || value == '[') {
            depth++;
        } else if (value == '}' || value == ']') {
            if (depth > 0) {
                depth--;
            }
        }
        cursor++;
    }
    return SHUFU_DUPLEX_INVALID;
}

static int json_copy_string(const char *value, char *dest, size_t dest_capacity) {
    size_t length = 0;
    if (value == NULL || dest == NULL || dest_capacity == 0 || *value != '"') {
        return SHUFU_DUPLEX_INVALID;
    }
    value++;
    while (*value != '\0' && *value != '"') {
        if (*value == '\\' && value[1] != '\0') {
            value++;
        }
        if (length + 1 >= dest_capacity) {
            return SHUFU_DUPLEX_INVALID;
        }
        dest[length++] = *value++;
    }
    if (*value != '"') {
        return SHUFU_DUPLEX_INVALID;
    }
    dest[length] = '\0';
    return length == 0 ? SHUFU_DUPLEX_INVALID : SHUFU_DUPLEX_OK;
}

static int json_get_string(const char *json, const char *key, char *dest, size_t dest_capacity) {
    const char *value = NULL;
    if (json_find_key(json, key, &value) != SHUFU_DUPLEX_OK) {
        return SHUFU_DUPLEX_INVALID;
    }
    return json_copy_string(value, dest, dest_capacity);
}

static int json_get_ulong(const char *json, const char *key, unsigned long *out) {
    const char *value = NULL;
    unsigned long parsed = 0;
    int digits = 0;
    if (out == NULL || json_find_key(json, key, &value) != SHUFU_DUPLEX_OK) {
        return SHUFU_DUPLEX_INVALID;
    }
    if (*value < '0' || *value > '9') {
        return SHUFU_DUPLEX_INVALID;
    }
    while (*value >= '0' && *value <= '9') {
        parsed = parsed * 10UL + (unsigned long)(*value - '0');
        digits++;
        value++;
    }
    if (digits == 0) {
        return SHUFU_DUPLEX_INVALID;
    }
    *out = parsed;
    return SHUFU_DUPLEX_OK;
}

static int json_is_true(const char *json, const char *key) {
    const char *value = NULL;
    if (json_find_key(json, key, &value) != SHUFU_DUPLEX_OK) {
        return 0;
    }
    return strncmp(value, "true", 4) == 0 &&
           (value[4] == '\0' || value[4] == ',' || value[4] == '}' || value[4] == ' ' ||
            value[4] == '\t' || value[4] == '\n');
}

static int json_copy_object(const char *value, char *dest, size_t dest_capacity) {
    const char *cursor;
    int depth = 0;
    int in_string = 0;
    int escape = 0;
    size_t length = 0;

    if (value == NULL || dest == NULL || dest_capacity < 3 || *value != '{') {
        return SHUFU_DUPLEX_INVALID;
    }
    cursor = value;
    while (*cursor != '\0') {
        char item = *cursor;
        if (length + 1 >= dest_capacity) {
            return SHUFU_DUPLEX_INVALID;
        }
        dest[length++] = item;
        if (in_string) {
            if (escape) {
                escape = 0;
            } else if (item == '\\') {
                escape = 1;
            } else if (item == '"') {
                in_string = 0;
            }
        } else if (item == '"') {
            in_string = 1;
        } else if (item == '{') {
            depth++;
        } else if (item == '}') {
            depth--;
            if (depth == 0) {
                dest[length] = '\0';
                return SHUFU_DUPLEX_OK;
            }
        }
        cursor++;
    }
    return SHUFU_DUPLEX_INVALID;
}

static int json_get_object(const char *json, const char *key, char *dest, size_t dest_capacity) {
    const char *value = NULL;
    if (json_find_key(json, key, &value) != SHUFU_DUPLEX_OK) {
        return SHUFU_DUPLEX_INVALID;
    }
    return json_copy_object(value, dest, dest_capacity);
}

static int send_bytes(shufu_duplex_ctx_t *ctx, const char *frame, size_t length) {
    if (ctx == NULL || ctx->send == NULL || frame == NULL || length == 0) {
        return SHUFU_DUPLEX_INVALID;
    }
    if (length > SHUFU_DUPLEX_LINE_CAPACITY) {
        return SHUFU_DUPLEX_OVERFLOW;
    }
    if (ctx->send(frame, length, ctx->send_ctx) != 0) {
        return SHUFU_DUPLEX_SEND_FAILED;
    }
    return SHUFU_DUPLEX_OK;
}

static int send_json(shufu_duplex_ctx_t *ctx, const char *json) {
    char frame[SHUFU_DUPLEX_LINE_CAPACITY];
    int written;
    if (json == NULL) {
        return SHUFU_DUPLEX_INVALID;
    }
    written = snprintf(frame, sizeof(frame), "%s\n", json);
    if (written < 0 || written >= (int)sizeof(frame)) {
        return SHUFU_DUPLEX_OVERFLOW;
    }
    return send_bytes(ctx, frame, (size_t)written);
}

static int append_caps(const shufu_tool_registry_t *registry, char *dest, size_t dest_capacity) {
    size_t index;
    size_t used = 0;
    int written;
    if (dest == NULL || dest_capacity < 3) {
        return SHUFU_DUPLEX_INVALID;
    }
    dest[used++] = '[';
    if (registry != NULL) {
        for (index = 0; index < registry->count; ++index) {
            written = snprintf(
                dest + used,
                dest_capacity - used,
                "%s\"%s\"",
                index == 0 ? "" : ",",
                registry->tools[index].name
            );
            if (written < 0 || (size_t)written >= dest_capacity - used) {
                return SHUFU_DUPLEX_OVERFLOW;
            }
            used += (size_t)written;
        }
    }
    if (used + 2 > dest_capacity) {
        return SHUFU_DUPLEX_OVERFLOW;
    }
    dest[used++] = ']';
    dest[used] = '\0';
    return SHUFU_DUPLEX_OK;
}

static void persist_state(shufu_duplex_ctx_t *ctx) {
    if (ctx->persist != NULL) {
        ctx->persist(ctx->last_seq, ctx->token, ctx->persist_ctx);
    }
}

static int send_ack(shufu_duplex_ctx_t *ctx, unsigned long seq, int ok, const char *error) {
    char json[160];
    int written;
    if (ok) {
        written = snprintf(json, sizeof(json), "{\"t\":\"ack\",\"seq\":%lu,\"ok\":true}", seq);
    } else {
        written = snprintf(
            json,
            sizeof(json),
            "{\"t\":\"ack\",\"seq\":%lu,\"ok\":false,\"e\":\"%s\"}",
            seq,
            error != NULL ? error : "rejected"
        );
    }
    if (written < 0 || written >= (int)sizeof(json)) {
        return SHUFU_DUPLEX_OVERFLOW;
    }
    return send_json(ctx, json);
}

static int build_arguments(const char *line, char *dest, size_t dest_capacity) {
    unsigned long pin = 0;
    unsigned long level = 0;
    int written;
    if (json_get_object(line, "args", dest, dest_capacity) == SHUFU_DUPLEX_OK) {
        return SHUFU_DUPLEX_OK;
    }
    if (json_get_ulong(line, "pin", &pin) == SHUFU_DUPLEX_OK) {
        if (json_get_ulong(line, "v", &level) != SHUFU_DUPLEX_OK) {
            (void)json_get_ulong(line, "value", &level);
        }
        written = snprintf(dest, dest_capacity, "{\"pin\":%lu,\"v\":%lu}", pin, level);
        if (written < 0 || (size_t)written >= dest_capacity) {
            return SHUFU_DUPLEX_OVERFLOW;
        }
        return SHUFU_DUPLEX_OK;
    }
    if (dest_capacity < 3) {
        return SHUFU_DUPLEX_INVALID;
    }
    dest[0] = '{';
    dest[1] = '}';
    dest[2] = '\0';
    return SHUFU_DUPLEX_OK;
}

static int command_allows_side_effect(const char *line, const char *arguments) {
    if (json_is_true(line, "allow_side_effect")) {
        return 1;
    }
    return json_is_true(arguments, "allow_side_effect");
}

static int handle_command(shufu_duplex_ctx_t *ctx, const char *line) {
    unsigned long seq = 0;
    char op[SHUFU_TOOL_NAME_CAPACITY];
    char arguments[SHUFU_DUPLEX_LINE_CAPACITY];
    char result[192];
    int allow_side_effect;
    int tool_result;
    const char *error = "rejected";

    if (ctx->state != SHUFU_DUPLEX_STATE_READY) {
        return SHUFU_DUPLEX_NOT_READY;
    }
    if (json_get_ulong(line, "seq", &seq) != SHUFU_DUPLEX_OK || seq == 0) {
        return SHUFU_DUPLEX_INVALID;
    }
    if (seq <= ctx->last_seq) {
        return send_ack(ctx, seq, 1, NULL);
    }
    if (json_get_string(line, "op", op, sizeof(op)) != SHUFU_DUPLEX_OK) {
        ctx->last_seq = seq;
        persist_state(ctx);
        return send_ack(ctx, seq, 0, "op");
    }
    if (build_arguments(line, arguments, sizeof(arguments)) != SHUFU_DUPLEX_OK) {
        ctx->last_seq = seq;
        persist_state(ctx);
        return send_ack(ctx, seq, 0, "args");
    }
    allow_side_effect = command_allows_side_effect(line, arguments);
    result[0] = '\0';
    tool_result = shufu_tool_execute(
        ctx->registry,
        op,
        arguments,
        allow_side_effect ? true : false,
        result,
        sizeof(result)
    );
    ctx->last_seq = seq;
    persist_state(ctx);
    if (tool_result == SHUFU_TOOL_OK) {
        if (strncmp(op, "sensor.", 7) == 0) {
            (void)shufu_duplex_report_sensor(ctx, op, result[0] != '\0' ? result : "{}");
        }
        return send_ack(ctx, seq, 1, NULL);
    }
    if (tool_result == SHUFU_TOOL_NOT_FOUND) {
        error = "not_found";
    } else if (tool_result == SHUFU_TOOL_PERMISSION_DENIED) {
        error = "permission";
    } else {
        error = "tool";
    }
    return send_ack(ctx, seq, 0, error);
}

static int handle_line(shufu_duplex_ctx_t *ctx, const char *line) {
    char kind[16];
    char token[SHUFU_DUPLEX_TOKEN_CAPACITY];
    unsigned long nonce = 0;
    char json[96];
    int written;

    if (json_get_string(line, "t", kind, sizeof(kind)) != SHUFU_DUPLEX_OK) {
        return SHUFU_DUPLEX_INVALID;
    }
    if (strcmp(kind, "ok") == 0) {
        if (json_get_string(line, "token", token, sizeof(token)) == SHUFU_DUPLEX_OK) {
            memcpy(ctx->token, token, strlen(token) + 1);
            persist_state(ctx);
        }
        ctx->state = SHUFU_DUPLEX_STATE_READY;
        return SHUFU_DUPLEX_OK;
    }
    if (strcmp(kind, "ping") == 0) {
        if (json_get_ulong(line, "n", &nonce) != SHUFU_DUPLEX_OK) {
            nonce = 0;
        }
        written = snprintf(json, sizeof(json), "{\"t\":\"pong\",\"n\":%lu}", nonce);
        if (written < 0 || written >= (int)sizeof(json)) {
            return SHUFU_DUPLEX_OVERFLOW;
        }
        return send_json(ctx, json);
    }
    if (strcmp(kind, "cmd") == 0) {
        return handle_command(ctx, line);
    }
    return SHUFU_DUPLEX_OK;
}

void shufu_duplex_init(
    shufu_duplex_ctx_t *ctx,
    const shufu_tool_registry_t *registry,
    shufu_duplex_send_fn send,
    void *send_ctx
) {
    if (ctx == NULL) {
        return;
    }
    memset(ctx, 0, sizeof(*ctx));
    ctx->registry = registry;
    ctx->send = send;
    ctx->send_ctx = send_ctx;
    ctx->state = SHUFU_DUPLEX_STATE_IDLE;
}

void shufu_duplex_set_persist(
    shufu_duplex_ctx_t *ctx,
    shufu_duplex_persist_fn persist,
    void *persist_ctx
) {
    if (ctx == NULL) {
        return;
    }
    ctx->persist = persist;
    ctx->persist_ctx = persist_ctx;
}

int shufu_duplex_restore(
    shufu_duplex_ctx_t *ctx,
    const char *node_id,
    const char *token,
    unsigned long last_seq
) {
    if (ctx == NULL) {
        return SHUFU_DUPLEX_INVALID;
    }
    if (copy_bounded(ctx->node_id, sizeof(ctx->node_id), node_id) != SHUFU_DUPLEX_OK) {
        return SHUFU_DUPLEX_INVALID;
    }
    ctx->token[0] = '\0';
    if (token != NULL && token[0] != '\0') {
        if (copy_bounded(ctx->token, sizeof(ctx->token), token) != SHUFU_DUPLEX_OK) {
            return SHUFU_DUPLEX_INVALID;
        }
    }
    ctx->last_seq = last_seq;
    ctx->state = SHUFU_DUPLEX_STATE_IDLE;
    ctx->length = 0;
    ctx->dropping = 0;
    return SHUFU_DUPLEX_OK;
}

int shufu_duplex_feed(
    shufu_duplex_ctx_t *ctx,
    const char *data,
    size_t length
) {
    size_t index;
    int status = SHUFU_DUPLEX_OK;
    if (ctx == NULL || (data == NULL && length != 0)) {
        return SHUFU_DUPLEX_INVALID;
    }
    for (index = 0; index < length; ++index) {
        const char value = data[index];
        if (ctx->dropping) {
            if (value == '\n') {
                ctx->dropping = 0;
                ctx->length = 0;
            }
            continue;
        }
        if (value == '\n') {
            int line_status;
            if (ctx->length != 0) {
                ctx->line[ctx->length] = '\0';
                line_status = handle_line(ctx, ctx->line);
                if (line_status != SHUFU_DUPLEX_OK && status == SHUFU_DUPLEX_OK) {
                    status = line_status;
                }
            }
            ctx->length = 0;
            continue;
        }
        if (value == '\r') {
            continue;
        }
        if (ctx->length >= SHUFU_DUPLEX_LINE_CAPACITY - 1) {
            ctx->length = 0;
            ctx->dropping = 1;
            status = SHUFU_DUPLEX_OVERFLOW;
            continue;
        }
        ctx->line[ctx->length++] = value;
    }
    return status;
}

int shufu_duplex_send_pair(
    shufu_duplex_ctx_t *ctx,
    const char *node_id,
    const char *code
) {
    char caps[384];
    char json[SHUFU_DUPLEX_LINE_CAPACITY];
    int written;
    if (ctx == NULL || code == NULL || strlen(code) != 6) {
        return SHUFU_DUPLEX_INVALID;
    }
    if (copy_bounded(ctx->node_id, sizeof(ctx->node_id), node_id) != SHUFU_DUPLEX_OK) {
        return SHUFU_DUPLEX_INVALID;
    }
    if (append_caps(ctx->registry, caps, sizeof(caps)) != SHUFU_DUPLEX_OK) {
        return SHUFU_DUPLEX_OVERFLOW;
    }
    written = snprintf(
        json,
        sizeof(json),
        "{\"t\":\"pair\",\"id\":\"%s\",\"code\":\"%s\",\"caps\":%s}",
        ctx->node_id,
        code,
        caps
    );
    if (written < 0 || written >= (int)sizeof(json)) {
        return SHUFU_DUPLEX_OVERFLOW;
    }
    ctx->state = SHUFU_DUPLEX_STATE_WAIT_OK;
    return send_json(ctx, json);
}

int shufu_duplex_send_hello(shufu_duplex_ctx_t *ctx) {
    char caps[384];
    char json[SHUFU_DUPLEX_LINE_CAPACITY];
    int written;
    if (ctx == NULL || ctx->node_id[0] == '\0' || ctx->token[0] == '\0') {
        return SHUFU_DUPLEX_INVALID;
    }
    if (append_caps(ctx->registry, caps, sizeof(caps)) != SHUFU_DUPLEX_OK) {
        return SHUFU_DUPLEX_OVERFLOW;
    }
    written = snprintf(
        json,
        sizeof(json),
        "{\"t\":\"hello\",\"id\":\"%s\",\"token\":\"%s\",\"last_seq\":%lu,\"caps\":%s}",
        ctx->node_id,
        ctx->token,
        ctx->last_seq,
        caps
    );
    if (written < 0 || written >= (int)sizeof(json)) {
        return SHUFU_DUPLEX_OVERFLOW;
    }
    ctx->state = SHUFU_DUPLEX_STATE_WAIT_OK;
    return send_json(ctx, json);
}

int shufu_duplex_report_sensor(
    shufu_duplex_ctx_t *ctx,
    const char *name,
    const char *value_json
) {
    char json[SHUFU_DUPLEX_LINE_CAPACITY];
    int written;
    if (ctx == NULL || name == NULL || value_json == NULL) {
        return SHUFU_DUPLEX_INVALID;
    }
    if (ctx->state != SHUFU_DUPLEX_STATE_READY) {
        return SHUFU_DUPLEX_NOT_READY;
    }
    written = snprintf(
        json,
        sizeof(json),
        "{\"t\":\"event\",\"name\":\"%s\",\"value\":%s}",
        name,
        value_json
    );
    if (written < 0 || written >= (int)sizeof(json)) {
        return SHUFU_DUPLEX_OVERFLOW;
    }
    return send_json(ctx, json);
}

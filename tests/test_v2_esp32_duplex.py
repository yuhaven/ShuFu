from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "esp32" / "components" / "shufu"
INCLUDE = COMPONENT / "include"
DUPLEX_C = COMPONENT / "src" / "shufu_duplex.c"
TOOLS_C = COMPONENT / "src" / "shufu_tools.c"
NODE_ID = "esp32-c-node"
HOST = "127.0.0.1"


UNIT_HARNESS = textwrap.dedent(
    r"""
    #include <stdio.h>
    #include <string.h>
    #include "shufu_duplex.h"

    static char sent[16384];
    static size_t sent_len;
    static int gpio_count;
    static int sensor_count;

    static int capture(const char *frame, size_t length, void *user_ctx) {
        (void)user_ctx;
        if (sent_len + length >= sizeof(sent)) {
            return -1;
        }
        memcpy(sent + sent_len, frame, length);
        sent_len += length;
        sent[sent_len] = '\0';
        return 0;
    }

    static int gpio_handler(
        const char *arguments,
        char *result,
        size_t result_capacity,
        void *handler_ctx
    ) {
        (void)arguments;
        (void)handler_ctx;
        gpio_count++;
        return snprintf(result, result_capacity, "{\"ok\":true}") < (int)result_capacity
                   ? SHUFU_TOOL_OK
                   : SHUFU_TOOL_INVALID_ARGUMENT;
    }

    static int sensor_handler(
        const char *arguments,
        char *result,
        size_t result_capacity,
        void *handler_ctx
    ) {
        (void)arguments;
        (void)handler_ctx;
        sensor_count++;
        return snprintf(result, result_capacity, "{\"c\":23.5}") < (int)result_capacity
                   ? SHUFU_TOOL_OK
                   : SHUFU_TOOL_INVALID_ARGUMENT;
    }

    static void reset_io(void) {
        sent_len = 0;
        sent[0] = '\0';
    }

    int main(void) {
        shufu_tool_registry_t registry;
        shufu_duplex_ctx_t ctx;
        char huge[1200];
        const char *deny;
        const char *missing;
        const char *allow;
        const char *again;
        const char *temp;

        shufu_tool_registry_init(&registry);
        if (shufu_tool_register(&registry, "gpio.desk_lamp", true, gpio_handler, NULL) != SHUFU_TOOL_OK) {
            return 10;
        }
        if (shufu_tool_register(&registry, "sensor.temp", false, sensor_handler, NULL) != SHUFU_TOOL_OK) {
            return 11;
        }
        shufu_duplex_init(&ctx, &registry, capture, NULL);
        if (shufu_duplex_restore(&ctx, "esp32-c-node", "token", 0) != SHUFU_DUPLEX_OK) {
            return 12;
        }
        ctx.state = SHUFU_DUPLEX_STATE_READY;

        memset(huge, 'x', sizeof(huge));
        huge[1100] = '\n';
        if (shufu_duplex_feed(&ctx, huge, 1101) != SHUFU_DUPLEX_OVERFLOW) {
            fprintf(stderr, "oversized frame was not dropped\n");
            return 20;
        }
        if (gpio_count != 0) {
            return 21;
        }

        reset_io();
        deny = "{\"t\":\"cmd\",\"seq\":1,\"op\":\"gpio.desk_lamp\",\"args\":{\"on\":1,\"allow_side_effect\":false}}\n";
        if (shufu_duplex_feed(&ctx, deny, strlen(deny)) != SHUFU_DUPLEX_OK) {
            return 30;
        }
        if (gpio_count != 0 || strstr(sent, "\"e\":\"permission\"") == NULL) {
            fprintf(stderr, "allow_side_effect=false was not intercepted\n");
            return 31;
        }

        reset_io();
        missing = "{\"t\":\"cmd\",\"seq\":2,\"op\":\"shell.exec\",\"args\":{}}\n";
        if (shufu_duplex_feed(&ctx, missing, strlen(missing)) != SHUFU_DUPLEX_OK) {
            return 40;
        }
        if (strstr(sent, "\"e\":\"not_found\"") == NULL) {
            fprintf(stderr, "unregistered tool was not rejected\n");
            return 41;
        }

        reset_io();
        allow = "{\"t\":\"cmd\",\"seq\":3,\"op\":\"gpio.desk_lamp\",\"args\":{\"on\":1,\"allow_side_effect\":true}}\n";
        if (shufu_duplex_feed(&ctx, allow, strlen(allow)) != SHUFU_DUPLEX_OK) {
            return 50;
        }
        again = allow;
        if (shufu_duplex_feed(&ctx, again, strlen(again)) != SHUFU_DUPLEX_OK) {
            return 51;
        }
        if (gpio_count != 1 || ctx.last_seq != 3) {
            fprintf(stderr, "seq dedup failed gpio_count=%d last_seq=%lu\n", gpio_count, ctx.last_seq);
            return 52;
        }

        reset_io();
        temp = "{\"t\":\"cmd\",\"seq\":4,\"op\":\"sensor.temp\",\"args\":{}}\n";
        if (shufu_duplex_feed(&ctx, temp, strlen(temp)) != SHUFU_DUPLEX_OK) {
            return 60;
        }
        if (sensor_count != 1 || strstr(sent, "\"t\":\"event\"") == NULL) {
            fprintf(stderr, "sensor report missing\n");
            return 61;
        }
        puts("UNIT_OK");
        return 0;
    }
    """
).lstrip()


POSIX_NODE = textwrap.dedent(
    r"""
    #include <arpa/inet.h>
    #include <errno.h>
    #include <netinet/in.h>
    #include <stdio.h>
    #include <stdlib.h>
    #include <string.h>
    #include <sys/select.h>
    #include <sys/socket.h>
    #include <unistd.h>

    #include "shufu_duplex.h"

    typedef struct {
        int fd;
        const char *state_dir;
        int gpio_count;
        int sensor_count;
        int reject_count;
    } node_io_t;

    static int write_file(const char *dir, const char *name, const char *value) {
        char path[512];
        FILE *fp;
        if (snprintf(path, sizeof(path), "%s/%s", dir, name) >= (int)sizeof(path)) {
            return -1;
        }
        fp = fopen(path, "w");
        if (fp == NULL) {
            return -1;
        }
        fputs(value, fp);
        fclose(fp);
        return 0;
    }

    static int read_file(const char *dir, const char *name, char *dest, size_t dest_capacity) {
        char path[512];
        FILE *fp;
        size_t n;
        if (snprintf(path, sizeof(path), "%s/%s", dir, name) >= (int)sizeof(path)) {
            return -1;
        }
        fp = fopen(path, "r");
        if (fp == NULL) {
            dest[0] = '\0';
            return -1;
        }
        n = fread(dest, 1, dest_capacity - 1, fp);
        dest[n] = '\0';
        fclose(fp);
        while (n > 0 && (dest[n - 1] == '\n' || dest[n - 1] == '\r')) {
            dest[--n] = '\0';
        }
        return 0;
    }

    static void persist_cursor(unsigned long last_seq, const char *token, void *user_ctx) {
        node_io_t *io = (node_io_t *)user_ctx;
        char seq_text[32];
        snprintf(seq_text, sizeof(seq_text), "%lu", last_seq);
        write_file(io->state_dir, "last_seq", seq_text);
        if (token != NULL && token[0] != '\0') {
            write_file(io->state_dir, "token", token);
        }
        snprintf(seq_text, sizeof(seq_text), "%d", io->gpio_count);
        write_file(io->state_dir, "gpio_count", seq_text);
    }

    static int send_frame(const char *frame, size_t length, void *user_ctx) {
        node_io_t *io = (node_io_t *)user_ctx;
        size_t sent = 0;
        if (io->fd < 0) {
            return -1;
        }
        while (sent < length) {
            ssize_t n = send(io->fd, frame + sent, length - sent, 0);
            if (n <= 0) {
                return -1;
            }
            sent += (size_t)n;
        }
        if (strstr(frame, "\"e\":\"permission\"") != NULL) {
            io->reject_count++;
            printf("REJECT permission gpio_count=%d\n", io->gpio_count);
            fflush(stdout);
        }
        if (strstr(frame, "\"t\":\"event\"") != NULL) {
            printf("EVENT %s", frame);
            fflush(stdout);
        }
        if (strstr(frame, "\"t\":\"ack\"") != NULL) {
            printf("ACK %s", frame);
            fflush(stdout);
        }
        return 0;
    }

    static int gpio_handler(
        const char *arguments,
        char *result,
        size_t result_capacity,
        void *handler_ctx
    ) {
        node_io_t *io = (node_io_t *)handler_ctx;
        (void)arguments;
        io->gpio_count++;
        printf("EXEC gpio.desk_lamp count=%d\n", io->gpio_count);
        fflush(stdout);
        return snprintf(result, result_capacity, "{\"on\":true,\"count\":%d}", io->gpio_count) <
                       (int)result_capacity
                   ? SHUFU_TOOL_OK
                   : SHUFU_TOOL_INVALID_ARGUMENT;
    }

    static int sensor_handler(
        const char *arguments,
        char *result,
        size_t result_capacity,
        void *handler_ctx
    ) {
        node_io_t *io = (node_io_t *)handler_ctx;
        (void)arguments;
        io->sensor_count++;
        printf("EXEC sensor.temp count=%d\n", io->sensor_count);
        fflush(stdout);
        return snprintf(result, result_capacity, "{\"c\":23.5}") < (int)result_capacity
                   ? SHUFU_TOOL_OK
                   : SHUFU_TOOL_INVALID_ARGUMENT;
    }

    static int connect_tcp(const char *host, int port) {
        int fd = socket(AF_INET, SOCK_STREAM, 0);
        struct sockaddr_in addr;
        if (fd < 0) {
            return -1;
        }
        memset(&addr, 0, sizeof(addr));
        addr.sin_family = AF_INET;
        addr.sin_port = htons((unsigned short)port);
        if (inet_pton(AF_INET, host, &addr.sin_addr) != 1) {
            close(fd);
            return -1;
        }
        if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
            close(fd);
            return -1;
        }
        return fd;
    }

    static void close_fd(node_io_t *io) {
        if (io->fd >= 0) {
            close(io->fd);
            io->fd = -1;
        }
    }

    int main(int argc, char **argv) {
        const char *host;
        int port;
        const char *code;
        const char *state_dir;
        shufu_tool_registry_t registry;
        shufu_duplex_ctx_t ctx;
        node_io_t io;
        char token[SHUFU_DUPLEX_TOKEN_CAPACITY];
        char seq_text[32];
        unsigned long last_seq = 0;
        char buf[256];
        int running = 1;

        if (argc != 6) {
            fprintf(stderr, "usage: node host port code state_dir id\n");
            return 2;
        }
        host = argv[1];
        port = atoi(argv[2]);
        code = argv[3];
        state_dir = argv[4];

        io.fd = -1;
        io.state_dir = state_dir;
        io.gpio_count = 0;
        io.sensor_count = 0;
        io.reject_count = 0;
        token[0] = '\0';
        if (read_file(state_dir, "token", token, sizeof(token)) == 0 && token[0] != '\0') {
            if (read_file(state_dir, "last_seq", seq_text, sizeof(seq_text)) == 0) {
                last_seq = strtoul(seq_text, NULL, 10);
            }
            if (read_file(state_dir, "gpio_count", seq_text, sizeof(seq_text)) == 0) {
                io.gpio_count = atoi(seq_text);
            }
        }

        shufu_tool_registry_init(&registry);
        shufu_tool_register(&registry, "gpio.desk_lamp", true, gpio_handler, &io);
        shufu_tool_register(&registry, "sensor.temp", false, sensor_handler, &io);
        shufu_duplex_init(&ctx, &registry, send_frame, &io);
        shufu_duplex_set_persist(&ctx, persist_cursor, &io);
        shufu_duplex_restore(&ctx, argv[5], token, last_seq);

        io.fd = connect_tcp(host, port);
        if (io.fd < 0) {
            perror("connect");
            return 3;
        }
        if (token[0] == '\0') {
            if (shufu_duplex_send_pair(&ctx, argv[5], code) != SHUFU_DUPLEX_OK) {
                return 4;
            }
            printf("PAIRING\n");
        } else {
            if (shufu_duplex_send_hello(&ctx) != SHUFU_DUPLEX_OK) {
                return 5;
            }
            printf("HELLO last_seq=%lu\n", ctx.last_seq);
        }
        fflush(stdout);

        while (running) {
            fd_set rfds;
            int maxfd = io.fd > STDIN_FILENO ? io.fd : STDIN_FILENO;
            struct timeval tv;
            FD_ZERO(&rfds);
            FD_SET(STDIN_FILENO, &rfds);
            if (io.fd >= 0) {
                FD_SET(io.fd, &rfds);
            }
            tv.tv_sec = 0;
            tv.tv_usec = 200000;
            if (select(maxfd + 1, &rfds, NULL, NULL, &tv) < 0) {
                if (errno == EINTR) {
                    continue;
                }
                break;
            }
            if (FD_ISSET(STDIN_FILENO, &rfds)) {
                if (fgets(buf, sizeof(buf), stdin) == NULL) {
                    break;
                }
                if (strncmp(buf, "drop", 4) == 0) {
                    close_fd(&io);
                    printf("DROPPED last_seq=%lu gpio_count=%d\n", ctx.last_seq, io.gpio_count);
                    fflush(stdout);
                } else if (strncmp(buf, "reconnect", 9) == 0) {
                    close_fd(&io);
                    io.fd = connect_tcp(host, port);
                    if (io.fd < 0) {
                        return 6;
                    }
                    ctx.state = SHUFU_DUPLEX_STATE_IDLE;
                    ctx.length = 0;
                    ctx.dropping = 0;
                    if (shufu_duplex_send_hello(&ctx) != SHUFU_DUPLEX_OK) {
                        return 7;
                    }
                    printf("RECONNECT last_seq=%lu gpio_count=%d\n", ctx.last_seq, io.gpio_count);
                    fflush(stdout);
                } else if (strncmp(buf, "quit", 4) == 0) {
                    running = 0;
                }
            }
            if (io.fd >= 0 && FD_ISSET(io.fd, &rfds)) {
                ssize_t n = recv(io.fd, buf, sizeof(buf), 0);
                if (n <= 0) {
                    close_fd(&io);
                    printf("CLOSED\n");
                    fflush(stdout);
                    continue;
                }
                {
                    shufu_duplex_state_t before = ctx.state;
                    shufu_duplex_feed(&ctx, buf, (size_t)n);
                    if (before != SHUFU_DUPLEX_STATE_READY &&
                        ctx.state == SHUFU_DUPLEX_STATE_READY) {
                        printf("READY last_seq=%lu gpio_count=%d\n", ctx.last_seq, io.gpio_count);
                        fflush(stdout);
                    }
                }
            }
        }
        persist_cursor(ctx.last_seq, ctx.token, &io);
        {
            char count_text[32];
            snprintf(count_text, sizeof(count_text), "%d", io.gpio_count);
            write_file(state_dir, "gpio_count", count_text);
        }
        close_fd(&io);
        printf("DONE gpio_count=%d sensor_count=%d reject_count=%d last_seq=%lu\n",
               io.gpio_count, io.sensor_count, io.reject_count, ctx.last_seq);
        return 0;
    }
    """
).lstrip()


PERF_HARNESS = textwrap.dedent(
    r"""
    #define _POSIX_C_SOURCE 200809L
    #include <stdio.h>
    #include <string.h>
    #include <time.h>
    #include "shufu_duplex.h"

    static int frames_seen;

    static int ignore_send(const char *frame, size_t length, void *user_ctx) {
        (void)frame;
        (void)length;
        (void)user_ctx;
        frames_seen++;
        return 0;
    }

    static int gpio_handler(
        const char *arguments,
        char *result,
        size_t result_capacity,
        void *handler_ctx
    ) {
        (void)arguments;
        (void)handler_ctx;
        return snprintf(result, result_capacity, "{\"ok\":true}") < (int)result_capacity
                   ? SHUFU_TOOL_OK
                   : SHUFU_TOOL_INVALID_ARGUMENT;
    }

    int main(void) {
        shufu_tool_registry_t registry;
        shufu_duplex_ctx_t ctx;
        char frames[10000][96];
        int index;
        struct timespec start;
        struct timespec end;
        double elapsed_ms;
        size_t ctx_size = sizeof(shufu_duplex_ctx_t);

        printf("sizeof=%zu\n", ctx_size);
        if (ctx_size > 2048) {
            return 2;
        }
        shufu_tool_registry_init(&registry);
        shufu_tool_register(&registry, "gpio.desk_lamp", true, gpio_handler, NULL);
        shufu_duplex_init(&ctx, &registry, ignore_send, NULL);
        shufu_duplex_restore(&ctx, "esp32-c-node", "token", 0);
        ctx.state = SHUFU_DUPLEX_STATE_READY;
        for (index = 0; index < 10000; ++index) {
            int written = snprintf(
                frames[index],
                sizeof(frames[index]),
                "{\"t\":\"cmd\",\"seq\":%d,\"op\":\"gpio.desk_lamp\",\"args\":{\"on\":%d,\"allow_side_effect\":true}}\n",
                index + 1,
                index % 2
            );
            if (written < 75 || written > 95) {
                fprintf(stderr, "frame size %d is not about 81 bytes\n", written);
                return 3;
            }
        }
        clock_gettime(CLOCK_MONOTONIC, &start);
        for (index = 0; index < 10000; ++index) {
            if (shufu_duplex_feed(&ctx, frames[index], strlen(frames[index])) != SHUFU_DUPLEX_OK) {
                return 4;
            }
        }
        clock_gettime(CLOCK_MONOTONIC, &end);
        elapsed_ms = (double)(end.tv_sec - start.tv_sec) * 1000.0 +
                     (double)(end.tv_nsec - start.tv_nsec) / 1000000.0;
        printf("elapsed_ms=%.3f last_seq=%lu frames_seen=%d\n", elapsed_ms, ctx.last_seq, frames_seen);
        if (ctx.last_seq != 10000) {
            return 5;
        }
        if (elapsed_ms > 15.0) {
            return 6;
        }
        return 0;
    }
    """
).lstrip()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return int(sock.getsockname()[1])


def _http_json(method: str, url: str, payload: dict | None = None, timeout: float = 5.0) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _compile(source: str, output: Path, extra: list[str] | None = None) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "harness.c"
        src.write_text(source, encoding="utf-8")
        command = [
            "cc",
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-I",
            str(INCLUDE),
            str(src),
            str(DUPLEX_C),
            str(TOOLS_C),
            "-o",
            str(output),
        ]
        if extra:
            command[1:1] = extra
        completed = subprocess.run(command, check=False, capture_output=True, text=True)
        if completed.returncode != 0:
            raise AssertionError(completed.stderr or completed.stdout or "cc failed")


class Esp32DuplexContractTests(unittest.TestCase):
    def test_duplex_sources_keep_fixed_buffer_and_whitelist(self) -> None:
        header = (INCLUDE / "shufu_duplex.h").read_text(encoding="utf-8")
        source = DUPLEX_C.read_text(encoding="utf-8")
        tools = (COMPONENT / "src" / "shufu_tools.c").read_text(encoding="utf-8")
        combined = (header + source + tools).lower()
        self.assertIn("shufu_duplex_line_capacity 1024", header.lower())
        self.assertNotIn("malloc(", source)
        self.assertNotIn("realloc(", source)
        self.assertNotIn("calloc(", source)
        for forbidden in ["system(", "popen(", "dlopen(", "exec(", "eval("]:
            self.assertNotIn(forbidden, combined)
        self.assertIn("allow_side_effect", source)
        self.assertIn("last_seq", header)

    def test_c11_syntax_is_clean(self) -> None:
        completed = subprocess.run(
            [
                "cc",
                "-std=c11",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-fsyntax-only",
                "-I",
                str(INCLUDE),
                str(DUPLEX_C),
                str(TOOLS_C),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stderr, "")


class Esp32DuplexUnitTests(unittest.TestCase):
    def test_overflow_unregistered_permission_and_seq_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "unit"
            _compile(UNIT_HARNESS, binary)
            completed = subprocess.run([str(binary)], check=False, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            self.assertIn("UNIT_OK", completed.stdout)


class Esp32DuplexPerfTests(unittest.TestCase):
    def test_ctx_size_and_ten_thousand_frames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "perf"
            _compile(PERF_HARNESS, binary, extra=["-O2"])
            completed = subprocess.run([str(binary)], check=False, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            values = dict(
                item.split("=", 1) for item in completed.stdout.split() if "=" in item
            )
            self.assertLessEqual(int(values["sizeof"]), 2048)
            self.assertLessEqual(float(values["elapsed_ms"]), 15.0)
            self.assertEqual(values["last_seq"], "10000")


class LiveEsp32DuplexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        (self.home / "skills").mkdir()
        self.state = self.home / "node-state"
        self.state.mkdir()
        self.http_port = _free_port()
        self.node_port = _free_port()
        env = os.environ.copy()
        env["SHUFU_HOME"] = str(self.home)
        env["SHUFU_NODE_PORT"] = str(self.node_port)
        env["SHUFU_NODE_HOST"] = HOST
        self.daemon = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "shufu.v2.daemon",
                "--home",
                str(self.home),
                "--host",
                HOST,
                "--port",
                str(self.http_port),
                "--idle-seconds",
                "0",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.base = f"http://{HOST}:{self.http_port}"
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                health = _http_json("GET", self.base + "/v2/health")
                if health.get("status") == "ok":
                    break
            except Exception:
                time.sleep(0.05)
        else:
            self.fail("shufud did not become ready")
        self.binary = self.home / "shufu_duplex_node"
        _compile(POSIX_NODE, self.binary)

    def tearDown(self) -> None:
        node = getattr(self, "node", None)
        if node is not None:
            if node.poll() is None:
                try:
                    if node.stdin is not None:
                        node.stdin.write("quit\n")
                        node.stdin.flush()
                    node.wait(timeout=2)
                except Exception:
                    node.kill()
                    node.wait(timeout=2)
            for stream in (node.stdin, node.stdout, node.stderr):
                if stream is not None:
                    stream.close()
        if self.daemon.poll() is None:
            self.daemon.terminate()
            try:
                self.daemon.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
                self.daemon.wait(timeout=2)
        self.temp.cleanup()

    def _read_until(self, needle: str, timeout: float = 5.0) -> str:
        deadline = time.time() + timeout
        chunks: list[str] = []
        assert self.node.stdout is not None
        while time.time() < deadline:
            line = self.node.stdout.readline()
            if not line:
                time.sleep(0.02)
                continue
            chunks.append(line)
            if needle in line:
                return "".join(chunks)
        self.fail(f"did not see {needle!r} in C node output: {''.join(chunks)!r}")

    def _push(self, op: str, args: dict) -> dict:
        return _http_json(
            "POST",
            self.base + f"/v2/nodes/{NODE_ID}/commands",
            {"op": op, "args": args},
        )

    def test_live_c_node_pair_gpio_reconnect_and_reject(self) -> None:
        pairing = _http_json("GET", self.base + "/v2/pairing")
        self.node = subprocess.Popen(
            [
                str(self.binary),
                HOST,
                str(self.node_port),
                pairing["code"],
                str(self.state),
                NODE_ID,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._read_until("READY")
        nodes = _http_json("GET", self.base + "/v2/nodes")["nodes"]
        remote = next(item for item in nodes if item["id"] == NODE_ID)
        self.assertEqual(remote["status"], "online")

        self._push("sensor.temp", {})
        self._read_until("EXEC sensor.temp")
        self._push("gpio.desk_lamp", {"on": 1, "allow_side_effect": True})
        gpio_line = self._read_until("EXEC gpio.desk_lamp")
        self.assertIn("count=1", gpio_line)

        assert self.node.stdin is not None
        self.node.stdin.write("drop\n")
        self.node.stdin.flush()
        self._read_until("DROPPED")

        self._push("gpio.desk_lamp", {"on": 0, "allow_side_effect": True})
        time.sleep(0.1)
        self.node.stdin.write("reconnect\n")
        self.node.stdin.flush()
        reconnect = self._read_until("EXEC gpio.desk_lamp", timeout=6)
        self.assertIn("count=2", reconnect)
        self.assertNotIn("count=3", reconnect)

        self._push("gpio.desk_lamp", {"on": 1, "allow_side_effect": False})
        rejected = self._read_until("REJECT permission")
        self.assertIn("gpio_count=2", rejected)

        self.node.stdin.write("quit\n")
        self.node.stdin.flush()
        done = self._read_until("DONE")
        self.assertIn("gpio_count=2", done)
        self.assertIn("sensor_count=1", done)
        self.assertGreaterEqual(int((self.state / "last_seq").read_text(encoding="utf-8")), 4)
        self.assertEqual((self.state / "gpio_count").read_text(encoding="utf-8").strip(), "2")


if __name__ == "__main__":
    unittest.main()

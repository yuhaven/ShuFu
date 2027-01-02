# ShuFu ESP32 SDK

该目录提供 ESP-IDF 组件。ESP32 只调用 Windows/Linux 上的 ShuFu Node，**不下载模型、不加载 GGUF，也不在本地运行 LLM**。

## 能力

- `shufu_invoke_stream()`：消费 `/shufu/v3/invoke/stream` NDJSON 事件；
- `shufu_stream_parser_t`：固定 1024 字节行缓冲、无堆分配的流分帧器；
- `shufu_duplex_ctx_t`：v2 TCP NDJSON 节点协议，覆盖 `pair`、`hello(last_seq)`、`cmd`、`ack(seq)`、ping/pong 与传感器 `event` 上报；
- `shufu_tool_registry_t`：最多 16 个由固件预注册的函数；
- GPIO 写入等副作用工具，每次执行都要求 JSON 字面量 `allow_side_effect=true`；
- 不存在 Shell、动态库、脚本解释器或模型生成代码执行入口。

## 双向硬件控制

PC 端星期五核心可以反向调用已配对节点。固件先注册 `gpio.desk_lamp`、`sensor.temp` 这类白名单工具，再把 TCP 字节喂给 `shufu_duplex_feed()`。该模块自己不创建套接字。Wi-Fi、TCP 连接、以及 `last_seq` 与节点 token 的持久化由应用负责。

重连步骤：

1. 每条已处理命令结束后立刻保存 `last_seq`。
2. 重新连接后发送带该 `last_seq` 的 `hello`。
3. 若收到 `seq <= last_seq` 的重放命令，不再执行，只再次 `ack`。

未注册工具会被拒绝。缺少 `allow_side_effect=true` 的 GPIO 写入也会在设备侧拒绝。这两种情况仍推进游标，避免重连后反复重试已被拒绝的命令。超过 1024 字节的帧会丢弃到下一个换行。`sizeof(shufu_duplex_ctx_t)` 不超过 2048 字节。

```c
shufu_tool_registry_t tools;
shufu_duplex_ctx_t duplex;

shufu_tool_registry_init(&tools);
shufu_tool_register(&tools, "gpio.desk_lamp", true, set_desk_lamp, NULL);
shufu_tool_register(&tools, "sensor.temp", false, read_temp, NULL);
shufu_duplex_init(&duplex, &tools, send_frame, socket_ctx);
shufu_duplex_set_persist(&duplex, save_cursor, nvs_ctx);
shufu_duplex_restore(&duplex, "esp32-desk", token, last_seq);
shufu_duplex_send_hello(&duplex);
```

## 集成

将 `components/shufu` 复制到 ESP-IDF 项目的 `components/`，或在项目的 `idf_component.yml` 中使用本地 `path` 依赖。应用仍负责 Wi-Fi 生命周期、Node URL 或配对 token 的安全存储、JSON 参数校验和用户确认界面。

```c
shufu_client_config_t config = {
    .node_url = "http://192.168.1.20:7878",
    .bearer_token = "replace-me",
    .timeout_ms = 120000,
};
shufu_invoke_stream(&config, "assistant", "device-1", "当前状态？", on_event, NULL);
```

示例工程位于 `examples/node_client`。本仓库当前 CI 与云端环境没有 ESP-IDF 工具链与真实开发板，因此该示例不是硬件验证证明。双向 SDK 的验收证据是主机 C 编译，以及 POSIX 测试进程与 Python `shufud` 的互操作测试。

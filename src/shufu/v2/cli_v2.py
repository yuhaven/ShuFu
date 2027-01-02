"""Human-facing Friday CLI.

The default path lazy-starts ``shufud``, streams chat over SSE, and prints
Chinese guidance. Internal UUIDs stay off the screen. Failures become a short
explanation plus a next step, never a traceback.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7878
DEFAULT_SESSION = "default"
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_HEALTH_TIMEOUT = 0.2
_CHAT_TIMEOUT = 180.0
_JSON_TIMEOUT = 5.0
GROK_BOT_PASTE = """请接入 ShuFu。
1. 检查本机是否已有 shufu。没有就从 https://github.com/yuhaven/ShuFu 安装。
2. 运行 shufu init 和 shufu doctor。
3. 查找已在线的 ShuFu 节点，列出硬件和手机。
4. 需要配对时，显示 6 位配对码，等我确认后再配对。
5. 完成后告诉我已接上哪些设备，以及还缺哪一步。
6. 之后我说 /shufu 或 shufu 开头的话，都交给本机 ShuFu，用来调用所有已连接设备的能力。
"""


class CliError(Exception):
    """A user-facing failure with a Chinese next step."""

    def __init__(self, message: str, next_step: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.message = message
        self.next_step = next_step
        self.exit_code = exit_code


@dataclass(frozen=True)
class Endpoint:
    host: str
    port: int

    @property
    def base(self) -> str:
        return f"http://{self.host}:{self.port}"


@dataclass(frozen=True)
class MemoryItem:
    index: int
    memory_id: str
    role: str
    content: str
    layer: str


@dataclass(frozen=True)
class ApprovalItem:
    label: str
    ticket_id: str
    tool_name: str
    description: str
    status: str
    risk_level: str


def default_home() -> Path:
    override = os.getenv("SHUFU_HOME")
    return Path(override) if override else Path.home() / ".shufu"


def configured_host() -> str:
    return os.getenv("SHUFU_HOST") or DEFAULT_HOST


def configured_port() -> int:
    raw = os.getenv("SHUFU_PORT")
    if not raw:
        return DEFAULT_PORT
    try:
        return int(raw)
    except ValueError as exc:
        raise CliError(
            "SHUFU_PORT 不是有效端口号。",
            "把它改成 1 到 65535 之间的整数，或取消这个环境变量。",
            exit_code=2,
        ) from exc


def parse_home_and_args(argv: list[str]) -> tuple[Path, list[str]]:
    home: str | None = None
    rest: list[str] = []
    index = 0
    while index < len(argv):
        item = argv[index]
        if item == "--home":
            if index + 1 >= len(argv):
                raise CliError(
                    "缺少 --home 后面的目录。",
                    "写成 shufu --home 目录名，或直接省略 --home 使用默认数据目录。",
                    exit_code=2,
                )
            home = argv[index + 1]
            index += 2
            continue
        if item.startswith("--home="):
            home = item.split("=", 1)[1]
            index += 1
            continue
        rest.append(item)
        index += 1
    path = Path(home).expanduser() if home else default_home()
    return path, rest


def hide_uuids(text: str) -> str:
    return _UUID_RE.sub("内部编号", text)


def print_error(message: str, next_step: str) -> None:
    print(hide_uuids(message), file=sys.stderr)
    print(f"下一步：{hide_uuids(next_step)}", file=sys.stderr)


def translate_exception(exc: BaseException) -> CliError:
    if isinstance(exc, CliError):
        return exc
    if isinstance(exc, FileNotFoundError):
        return CliError("找不到需要的文件或目录。", "先运行 shufu init，再重试刚才的命令。")
    if isinstance(exc, PermissionError):
        return CliError("没有权限访问数据目录。", "检查目录权限，或换一个可写的 SHUFU_HOME。")
    if isinstance(exc, ConnectionError):
        return CliError(
            "连不上星期五后台服务。",
            "重新运行刚才的命令。若仍然失败，先执行 shufu doctor 查看本机是否就绪。",
        )
    if isinstance(exc, TimeoutError):
        return CliError("等待星期五后台超时。", "稍后再试一次。若反复超时，运行 shufu doctor。")
    if isinstance(exc, OSError):
        return CliError(
            "本地文件或网络连接失败。",
            "确认数据目录可写，并重新运行刚才的命令。",
        )
    if isinstance(exc, (ValueError, KeyError, TypeError, json.JSONDecodeError)):
        detail = hide_uuids(str(exc).strip()) or "输入无法识别"
        return CliError(f"这次请求没有完成：{detail}。", "检查命令写法后重试。需要帮助时运行 shufu --help。", exit_code=2)
    return CliError("星期五刚才没能完成这次操作。", "重新运行刚才的命令。若仍然失败，执行 shufu doctor。")


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            text = stat_path.read_text(encoding="utf-8")
        except OSError:
            return False
        rparen = text.rfind(")")
        state = text[rparen + 2 :].split()[0] if rparen >= 0 else ""
        return state not in {"Z", "X"}
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _read_pid_record(home: Path) -> dict[str, Any] | None:
    path = home / "shufud.pid"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _health_ok(host: str, port: int, timeout: float = _HEALTH_TIMEOUT) -> bool:
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("GET", "/v2/health")
            response = conn.getresponse()
            body = response.read()
        finally:
            conn.close()
    except OSError:
        return False
    if response.status != 200:
        return False
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("status") == "ok"


def peek_daemon(home: Path, host: str, port: int) -> Endpoint | None:
    """Return a warm daemon endpoint without importing the daemon module."""

    record = _read_pid_record(home)
    if record is None:
        if _health_ok(host, port):
            return Endpoint(host, port)
        return None
    pid = int(record.get("pid") or 0)
    recorded_host = str(record.get("host") or host)
    recorded_port = int(record.get("port") or port)
    if _process_alive(pid) and _health_ok(recorded_host, recorded_port):
        return Endpoint(recorded_host, recorded_port)
    return None


def ensure_ready(home: Path) -> Endpoint:
    host = configured_host()
    port = configured_port()
    current = peek_daemon(home, host, port)
    if current is not None:
        return current
    try:
        home.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise translate_exception(exc) from exc
    from shufu.v2.daemon import ensure_daemon_running

    try:
        started = ensure_daemon_running(home=home, host=host, port=port)
    except Exception as exc:
        raise CliError(
            "星期五后台没能启动。",
            "确认本机端口空闲后重试。仍失败时运行 shufu doctor。",
        ) from exc
    return Endpoint(started.host, started.port)


def _headers() -> dict[str, str]:
    headers = {"Accept": "application/json"}
    token = os.getenv("SHUFU_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def request_json(endpoint: Endpoint, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = _headers()
    if body is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    try:
        conn = http.client.HTTPConnection(endpoint.host, endpoint.port, timeout=_JSON_TIMEOUT)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        finally:
            conn.close()
    except OSError as exc:
        raise translate_exception(exc) from exc
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CliError("后台返回了无法识别的内容。", "重新运行刚才的命令。") from exc
    if response.status >= 400:
        detail = ""
        if isinstance(data, dict):
            detail = str(data.get("detail") or data.get("error") or "")
        raise CliError(
            hide_uuids(detail) or f"后台拒绝了这次请求（HTTP {response.status}）。",
            "检查编号是否还有效，然后重试。待批准事项可先运行相关对话查看 APR 编号。",
        )
    if not isinstance(data, dict):
        raise CliError("后台返回了无法识别的内容。", "重新运行刚才的命令。")
    return data


def iter_sse(endpoint: Endpoint, path: str, payload: dict[str, Any]):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = _headers()
    headers["Content-Type"] = "application/json; charset=utf-8"
    headers["Accept"] = "text/event-stream"
    try:
        conn = http.client.HTTPConnection(endpoint.host, endpoint.port, timeout=_CHAT_TIMEOUT)
        conn.request("POST", path, body=body, headers=headers)
        response = conn.getresponse()
    except OSError as exc:
        raise translate_exception(exc) from exc
    if response.status >= 400:
        raw = response.read()
        conn.close()
        detail = raw.decode("utf-8", errors="replace")
        raise CliError(
            hide_uuids(detail) or f"对话请求失败（HTTP {response.status}）。",
            "重新说一遍你的问题。若后台未启动，先运行 shufu init。",
        )
    event_name = "message"
    data_lines: list[str] = []
    try:
        while True:
            line = response.fp.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip("\r\n")
            if text.startswith("event:"):
                event_name = text[6:].strip() or "message"
                continue
            if text.startswith("data:"):
                data_lines.append(text[5:].lstrip())
                continue
            if text == "":
                if data_lines:
                    raw = "\n".join(data_lines)
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        data = {"text": raw}
                    if not isinstance(data, dict):
                        data = {"value": data}
                    yield event_name, data
                event_name = "message"
                data_lines = []
        if data_lines:
            raw = "\n".join(data_lines)
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = {"text": raw}
            if isinstance(data, dict):
                yield event_name, data
    finally:
        conn.close()


def store_path(home: Path) -> Path:
    return home / "v2" / "state.sqlite"


def open_store(home: Path):
    from shufu.v2.store import StateStore

    home.mkdir(parents=True, exist_ok=True)
    return StateStore(store_path(home))


def list_memory_items(home: Path) -> list[MemoryItem]:
    store = open_store(home)
    try:
        items: list[MemoryItem] = []
        sessions = store.list_sessions()
        session_ids = [session.id for session in sessions] or [DEFAULT_SESSION]
        if DEFAULT_SESSION not in session_ids:
            session_ids.insert(0, DEFAULT_SESSION)
        seen: set[str] = set()
        for session_id in session_ids:
            if session_id in seen:
                continue
            seen.add(session_id)
            if store.get_session(session_id) is None:
                continue
            for record in store.list_memory(session_id, limit=1000):
                items.append(
                    MemoryItem(
                        index=len(items) + 1,
                        memory_id=record.id,
                        role=record.role or record.layer,
                        content=record.content,
                        layer=str(record.layer),
                    )
                )
        return items
    finally:
        store.close()


def list_approval_items(home: Path) -> list[ApprovalItem]:
    store = open_store(home)
    try:
        items: list[ApprovalItem] = []
        for index, ticket in enumerate(store.list_tickets(), start=1):
            items.append(
                ApprovalItem(
                    label=f"APR-{index}",
                    ticket_id=ticket.id,
                    tool_name=ticket.tool_name,
                    description=ticket.description,
                    status=ticket.status.value,
                    risk_level=ticket.risk_level.value,
                )
            )
        return items
    finally:
        store.close()


def resolve_approval(home: Path, raw: str) -> ApprovalItem:
    text = str(raw or "").strip()
    if not text:
        raise CliError("缺少审批编号。", "先查看对话里给出的 APR 编号，再运行 shufu approve APR-1。", exit_code=2)
    items = list_approval_items(home)
    upper = text.upper()
    if upper.startswith("APR-"):
        for item in items:
            if item.label == upper:
                return item
    if text.isdigit():
        wanted = f"APR-{int(text)}"
        for item in items:
            if item.label == wanted:
                return item
    for item in items:
        if item.ticket_id == text:
            return item
    raise CliError(
        f"找不到审批 {text}。",
        "运行会触发高风险动作的对话，记下新的 APR 编号后再批准或拒绝。",
        exit_code=2,
    )


def role_label(role: str) -> str:
    mapping = {
        "user": "你",
        "assistant": "星期五",
        "tool": "工具",
        "system": "系统",
        "preference": "偏好",
        "summary": "摘要",
        "raw_message": "对话",
    }
    return mapping.get(role, role)


def command_help() -> int:
    print(
        "\n".join(
            [
                "星期五：直接说话即可，不必先启动服务，也不必复制内部编号。",
                "",
                "常用命令：",
                "  shufu init                 准备本机数据目录",
                "  shufu paste                打印给 Grok Bot 的接入文字",
                "  shufu \"现在室温多少\"        用一句话提问，回复会边生成边显示",
                "  shufu memory               查看已记住的内容",
                "  shufu memory forget 1      忘掉第 1 条记忆",
                "  shufu pair                 显示 60 秒有效的 6 位配对码",
                "  shufu nodes                查看本机和已配对设备",
                "  shufu approve APR-1        批准一项高风险动作",
                "  shufu reject APR-1         拒绝一项高风险动作",
                "",
                "旧命令仍可用：run / serve / invoke / sync / doctor",
                "以及 memory list、summary、agent、discover。",
            ]
        )
    )
    return 0


def command_paste() -> int:
    print(GROK_BOT_PASTE, end="")
    return 0


def command_init(home: Path) -> int:
    try:
        if home.exists() and not home.is_dir():
            raise CliError(
                "数据目录的位置被一个文件占住了。",
                "换一个空目录作为 --home 或 SHUFU_HOME，然后重新运行 shufu init。",
            )
        home.mkdir(parents=True, exist_ok=True)
        (home / "v2").mkdir(parents=True, exist_ok=True)
        (home / "skills").mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise translate_exception(exc) from exc
    print("星期五已准备好。")
    print(f"数据目录：{home}")
    print("现在可以直接说一句话，例如：shufu \"现在室温多少\"")
    print("不必先运行 shufu serve，也不必复制任何内部编号。")
    return 0


def command_chat(home: Path, prompt: str) -> int:
    text = prompt.strip()
    if not text:
        raise CliError("还没有听到要问的话。", "试一下：shufu \"现在室温多少\"", exit_code=2)
    endpoint = ensure_ready(home)
    printed = False
    pending_label = None
    failed_message = None
    for event, data in iter_sse(
        endpoint,
        "/v2/chat",
        {"session_id": DEFAULT_SESSION, "input": text},
    ):
        if event == "delta":
            chunk = str(data.get("text") or "")
            if chunk:
                print(chunk, end="", flush=True)
                printed = True
            continue
        if event == "tool":
            name = str(data.get("name") or "工具")
            if data.get("ok", True):
                print(f"\n已完成：{name}")
            else:
                error = data.get("error") if isinstance(data.get("error"), dict) else {}
                message = str(error.get("message") or "工具没有完成")
                print(f"\n工具未完成：{hide_uuids(message)}")
            printed = True
            continue
        if event == "approval_pending":
            ticket_id = str(data.get("id") or "")
            label = "APR-1"
            for item in list_approval_items(home):
                if item.ticket_id == ticket_id:
                    label = item.label
                    break
            pending_label = label
            tool_name = str(data.get("tool_name") or "高风险动作")
            description = str(data.get("description") or tool_name)
            print()
            print(f"需要你批准：{description}")
            print(f"批准请运行：shufu approve {label}")
            print(f"拒绝请运行：shufu reject {label}")
            printed = True
            continue
        if event == "done":
            if data.get("ok") is False:
                failed_message = str(data.get("error") or "模型这次没有给出回复")
            continue
    if printed:
        print()
    if failed_message:
        print(hide_uuids(failed_message))
        return 1
    if pending_label:
        return 0
    if not printed:
        print("星期五这次没有返回文字。")
        print("下一步：换一种问法再试，或运行 shufu doctor。")
        return 1
    return 0


def command_memory(home: Path, args: list[str]) -> int:
    if args and args[0] == "forget":
        if len(args) < 2:
            raise CliError("请告诉我要忘掉第几条。", "先运行 shufu memory 查看编号，再执行 shufu memory forget 1。", exit_code=2)
        try:
            index = int(args[1])
        except ValueError as exc:
            raise CliError("记忆编号必须是数字。", "例如：shufu memory forget 1", exit_code=2) from exc
        items = list_memory_items(home)
        if index < 1 or index > len(items):
            raise CliError(
                f"没有第 {index} 条记忆。",
                "先运行 shufu memory 查看当前编号。",
                exit_code=2,
            )
        target = items[index - 1]
        store = open_store(home)
        try:
            store.delete_memory(target.memory_id)
        finally:
            store.close()
        print(f"已忘掉第 {index} 条：{target.content}")
        return 0
    if args:
        raise CliError(
            "无法识别这个 memory 子命令。",
            "查看记忆用 shufu memory。忘掉一条用 shufu memory forget 1。旧导出命令仍是 shufu memory list。",
            exit_code=2,
        )
    items = list_memory_items(home)
    if not items:
        print("目前还没有记住任何内容。")
        print("下一步：直接说一句话，例如 shufu \"记住晚上11点静默\"")
        return 0
    print("已记住的内容：")
    for item in items:
        print(f"{item.index}. [{role_label(item.role)}] {item.content}")
    print("忘掉某一条：shufu memory forget 编号")
    return 0


def command_pair(home: Path) -> int:
    endpoint = ensure_ready(home)
    payload = request_json(endpoint, "GET", "/v2/pairing")
    code = str(payload.get("code") or "").strip()
    if not code:
        raise CliError("这次没有拿到配对码。", "重新运行 shufu pair。")
    ttl = payload.get("ttl_seconds", 60)
    try:
        seconds = max(1, int(float(ttl)))
    except (TypeError, ValueError):
        seconds = 60
    print(f"配对码：{code}")
    print(f"请在 {seconds} 秒内，于设备上输入这 6 位数字。")
    print("这个配对码只能使用一次。")
    return 0


def command_nodes(home: Path) -> int:
    endpoint = ensure_ready(home)
    payload = request_json(endpoint, "GET", "/v2/nodes")
    nodes = payload.get("nodes") if isinstance(payload.get("nodes"), list) else []
    if not nodes:
        print("目前没有看到任何节点。")
        print("下一步：运行 shufu pair，让设备用配对码加入。")
        return 0
    print("当前节点：")
    for index, node in enumerate(nodes, start=1):
        if not isinstance(node, dict):
            continue
        role = str(node.get("role") or "")
        status = str(node.get("status") or "unknown")
        transport = str(node.get("transport") or "")
        node_id = str(node.get("id") or "")
        if role == "core" or node_id == "local":
            name = "本机核心"
        elif _UUID_RE.fullmatch(node_id):
            name = f"设备 {index}"
        else:
            name = node_id or f"设备 {index}"
        status_text = {"online": "在线", "offline": "离线"}.get(status, status)
        transport_text = {"http": "本机服务", "ndjson": "局域网节点"}.get(transport, transport)
        extra = ""
        rtt = node.get("rtt_ms")
        if isinstance(rtt, (int, float)):
            extra = f"，延迟 {rtt:.0f} 毫秒"
        print(f"{index}. {name}  {status_text}  {transport_text}{extra}")
    print("配对新设备：shufu pair")
    return 0


def command_decide(home: Path, args: list[str], *, approved: bool) -> int:
    if not args:
        action = "approve" if approved else "reject"
        raise CliError(
            "缺少审批编号。",
            f"对话里出现 APR 编号后，运行 shufu {action} APR-1。",
            exit_code=2,
        )
    item = resolve_approval(home, args[0])
    if item.status != "PENDING":
        state = {
            "EXECUTED": "已经执行过",
            "REJECTED": "已经拒绝过",
            "EXPIRED": "已经过期",
            "APPROVED": "已经批准",
        }.get(item.status, item.status)
        raise CliError(
            f"{item.label} {state}，不能再改。",
            "如需新的高风险动作，重新发起对话并等待新的 APR 编号。",
        )
    endpoint = ensure_ready(home)
    result = request_json(
        endpoint,
        "POST",
        f"/v2/approvals/{item.ticket_id}",
        {"approved": True if approved else False},
    )
    tool_name = str(item.description or result.get("tool_name") or item.tool_name)
    if approved:
        print(f"已批准 {item.label}：{tool_name}")
        if result.get("executed"):
            print("该动作已执行一次。")
        else:
            print("该动作此前已经处理过，没有重复执行。")
    else:
        print(f"已拒绝 {item.label}：{item.description or tool_name}")
        print("该动作没有执行。")
    return 0


def dispatch(home: Path, args: list[str]) -> int:
    if not args or args[0] in {"-h", "--help", "help"}:
        return command_help()
    command = args[0]
    if command == "init":
        if len(args) > 1:
            raise CliError("init 不需要其他参数。", "直接运行 shufu init。", exit_code=2)
        return command_init(home)
    if command == "paste":
        if len(args) > 1:
            raise CliError("paste 不需要其他参数。", "直接运行 shufu paste。", exit_code=2)
        return command_paste()
    if command == "memory":
        return command_memory(home, args[1:])
    if command == "pair":
        if len(args) > 1:
            raise CliError("pair 不需要其他参数。", "直接运行 shufu pair。", exit_code=2)
        return command_pair(home)
    if command == "nodes":
        if len(args) > 1:
            raise CliError("nodes 不需要其他参数。", "直接运行 shufu nodes。", exit_code=2)
        return command_nodes(home)
    if command == "approve":
        return command_decide(home, args[1:], approved=True)
    if command == "reject":
        return command_decide(home, args[1:], approved=False)
    if command.startswith("-"):
        raise CliError(
            f"无法识别选项 {command}。",
            "运行 shufu --help 查看可用命令。",
            exit_code=2,
        )
    return command_chat(home, " ".join(args))


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        home, args = parse_home_and_args(raw)
        return dispatch(home, args)
    except KeyboardInterrupt:
        print_error("已取消。", "需要时重新运行刚才的命令。")
        return 130
    except BrokenPipeError:
        return 0
    except Exception as exc:
        error = translate_exception(exc)
        print_error(error.message, error.next_step)
        return error.exit_code

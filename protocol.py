"""井字棋网络协议 —— 服务端和客户端共享的约定。

传输方式：
    TCP 长连接，每条消息是一行 UTF-8 编码的 JSON（消息之间用 \\n 分隔）。

设计原则：
    客户端只表达"意图"（例如想在哪落子），
    棋盘、轮次、胜负这些事实全部由服务端维护并广播。
"""

from __future__ import annotations

import json

# 单条消息上限，防止超长行撑爆内存
MAX_LINE = 64 * 1024

# 8 种获胜连线
WIN_LINES = (
    (0, 1, 2), (3, 4, 5), (6, 7, 8),   # 横
    (0, 3, 6), (1, 4, 7), (2, 5, 8),   # 竖
    (0, 4, 8), (2, 4, 6),              # 斜
)


def encode(message: dict) -> bytes:
    """把消息编码成一行 JSON 字节串。"""
    text = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    return (text + "\n").encode("utf-8")


def decode(line: bytes) -> dict:
    """把一行 JSON 字节串解析成消息；格式不合法时抛出 ValueError。"""
    if len(line) > MAX_LINE:
        raise ValueError("消息过大")
    try:
        data = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"非法的 JSON 消息：{exc}") from exc
    if not isinstance(data, dict) or "type" not in data:
        raise ValueError("消息必须是一个带 type 字段的 JSON 对象")
    return data


def win_line(board: list[str]) -> tuple[str | None, tuple[int, int, int] | None]:
    """检查棋盘是否有人获胜，返回 (获胜方, 连线) 或 (None, None)。"""
    for line in WIN_LINES:
        a, b, c = line
        if board[a] and board[a] == board[b] and board[a] == board[c]:
            return board[a], line
    return None, None


def is_full(board: list[str]) -> bool:
    """棋盘是否已下满。"""
    return all(board)

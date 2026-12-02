"""井字棋命令行客户端。

用法：
    python client.py --server 127.0.0.1 --port 8765 --name 小明

命令：
    q            开始匹配
    c            取消匹配
    1-9          在对应格子落子
    r            对局结束后再来一局
    l            离开当前对局
    h            显示帮助
    quit         退出
"""

from __future__ import annotations

import argparse
import socket
import sys
import threading

import protocol

HELP = """\
命令：
  q            开始匹配
  c            取消匹配
  1-9          在对应格子落子
  r            对局结束后再来一局
  l            离开当前对局
  h            显示帮助
  quit         退出"""


class CliClient:
    def __init__(self, name: str, host: str, port: int):
        self.name = name
        self.host = host
        self.port = port
        self.state: dict | None = None
        self.opponent_left = False
        self.sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._print_lock = threading.Lock()
        self._prompting = False
        self._closed = threading.Event()

    # ---------- 网络 ----------

    def connect(self) -> None:
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=10)
        except OSError as exc:
            raise SystemExit(
                f"无法连接服务器 {self.host}:{self.port} —— {exc}\n"
                "请确认服务端已启动，地址和端口是否正确。"
            ) from exc
        self.sock.settimeout(None)
        self.sock.sendall(protocol.encode({"type": "hello", "name": self.name}))
        threading.Thread(target=self._read_loop, daemon=True, name="receiver").start()

    def _read_loop(self) -> None:
        try:
            assert self.sock is not None
            for line in self.sock.makefile("rb"):
                try:
                    message = protocol.decode(line)
                except ValueError:
                    continue
                self._handle(message)
        except OSError:
            pass
        finally:
            self._emit("\n[连接已断开]")
            self._closed.set()

    def send(self, message: dict) -> None:
        if self._closed.is_set() or self.sock is None:
            return
        try:
            with self._send_lock:
                self.sock.sendall(protocol.encode(message))
        except OSError as exc:
            self._emit(f"[发送失败] {exc}")
            self._closed.set()

    def close(self) -> None:
        sock = self.sock
        self.sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        self._closed.set()

    # ---------- 输出 ----------

    def _emit(self, text: str) -> None:
        """线程安全的打印；如果用户正停在输入提示符上，先擦掉再重画。"""
        with self._print_lock:
            if self._prompting:
                sys.stdout.write("\r" + " " * 78 + "\r")
            print(text, flush=True)
            if self._prompting:
                sys.stdout.write("> ")
                sys.stdout.flush()

    # ---------- 消息处理 ----------

    def _handle(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "hello_ok":
            self.name = message.get("name", self.name)
            self._emit(f"已连接服务器，你好 {self.name}！")
            self._emit(HELP)
        elif kind == "queued":
            self._emit("正在匹配对手……（输入 c 取消）")
        elif kind == "cancelled":
            self._emit("已取消匹配。")
        elif kind == "game":
            self.state = message["state"]
            self.opponent_left = False
            self._render(self.state)
        elif kind == "opponent_left":
            self.opponent_left = True
            self._emit("对手已离开房间。")
            if self.state is not None:
                self._render(self.state)
        elif kind == "left":
            self.state = None
            self.opponent_left = False
            self._emit("你已离开对局。")
        elif kind == "info":
            self._emit(message.get("message", ""))
        elif kind == "error":
            self._emit(f"[错误] {message.get('message', '操作失败')}")

    def _render(self, state: dict) -> None:
        you = state["you"]
        names = state["players"]
        board = state["board"]

        x_label = f"X: {names['X']}" + ("（你）" if you == "X" else "")
        o_label = f"O: {names['O']}" + ("（你）" if you == "O" else "")
        lines = [
            f"—— 对局 #{state['game_id']} ——",
            f"{x_label}    {o_label}    比分 {state['score']['X']} : {state['score']['O']}",
            "",
        ]
        for row in range(3):
            cells = " | ".join(
                f"{board[row * 3 + col] or (row * 3 + col + 1):^3}"
                for col in range(3)
            )
            lines.append(f"  {cells}")
            if row < 2:
                lines.append("  " + "-" * 15)
        lines.append("")

        status = state["status"]
        if status == "playing":
            if state["turn"] == you:
                lines.append(f"轮到你落子（{you}），输入格子编号 1-9。")
            else:
                lines.append(f"等待 {names[state['turn']]} 落子（{state['turn']}）……")
        elif status == "won":
            lines.append("你赢了！" if state["winner"] == you
                         else f"你输了，{state['winner']} 获胜。")
        elif status == "draw":
            lines.append("平局。")
        else:
            lines.append("对手已离开，对局结束。输入 q 重新匹配。")

        if status in ("won", "draw"):
            if self.opponent_left:
                lines.append("对手已离开，输入 q 重新匹配。")
            elif you not in state.get("rematch_votes", []):
                lines.append("输入 r 再来一局，输入 l 离开对局。")
        self._emit("\n".join(lines))

    # ---------- 输入 ----------

    def _command(self, line: str) -> None:
        if not line:
            return
        command = line.lower()
        if command in ("quit", "exit"):
            self.close()
            return
        if command in ("h", "help", "?"):
            self._emit(HELP)
        elif command == "q":
            self.send({"type": "queue"})
        elif command == "c":
            self.send({"type": "cancel"})
        elif command == "r":
            self.send({"type": "rematch"})
        elif command == "l":
            self.send({"type": "leave"})
        elif command.isdigit():
            number = int(command)
            if not 1 <= number <= 9:
                self._emit("请输入 1-9 的格子编号。")
                return
            self.send({"type": "move", "cell": number - 1})
        else:
            self._emit(f"未知命令：{line}（输入 h 查看帮助）")

    def run(self) -> None:
        self.connect()
        try:
            while not self._closed.is_set():
                self._prompting = True
                try:
                    line = input("> ")
                except (EOFError, KeyboardInterrupt):
                    break
                finally:
                    self._prompting = False
                self._command(line.strip())
        finally:
            self.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="井字棋命令行客户端")
    parser.add_argument("--server", default="127.0.0.1", help="服务端地址")
    parser.add_argument("--port", type=int, default=8765, help="服务端端口")
    parser.add_argument("--name", default="玩家", help="昵称")
    args = parser.parse_args()

    client = CliClient(args.name.strip() or "玩家", args.server, args.port)
    try:
        client.run()
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        raise


if __name__ == "__main__":
    main()

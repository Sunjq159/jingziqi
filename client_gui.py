"""井字棋图形客户端（Tkinter）。

用法：
    python client_gui.py --server 127.0.0.1 --port 8765 --name 小明

网络在后台线程中收发，消息进入队列，由 Tk 主线程用 after() 轮询刷新界面。
"""

from __future__ import annotations

import argparse
import queue
import socket
import threading
import tkinter as tk

import protocol

# 配色
BG = "#0f172a"
PANEL = "#1e293b"
HOVER = "#334155"
TEXT = "#e2e8f0"
MUTED = "#94a3b8"
X_COLOR = "#60a5fa"
O_COLOR = "#fbbf24"
WIN_BG = "#3b4a63"
FONT = "Microsoft YaHei UI"


class NetClient:
    """负责 socket 收发；所有收到的消息都放进 inbox 队列。"""

    def __init__(self, host: str, port: int, name: str, inbox: queue.Queue):
        self.host = host
        self.port = port
        self.name = name
        self.inbox = inbox
        self.sock: socket.socket | None = None
        self._send_lock = threading.Lock()

    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=10)
        sock.settimeout(None)
        self.sock = sock
        sock.sendall(protocol.encode({"type": "hello", "name": self.name}))
        threading.Thread(target=self._read_loop, daemon=True,
                         name="receiver").start()

    def _read_loop(self) -> None:
        try:
            assert self.sock is not None
            for line in self.sock.makefile("rb"):
                try:
                    self.inbox.put(protocol.decode(line))
                except ValueError:
                    continue
        except OSError:
            pass
        finally:
            self.inbox.put({"type": "_closed"})

    def send(self, message: dict) -> bool:
        sock = self.sock
        if sock is None:
            return False
        try:
            with self._send_lock:
                sock.sendall(protocol.encode(message))
            return True
        except OSError:
            self.inbox.put({"type": "_closed"})
            return False

    def close(self) -> None:
        sock = self.sock
        self.sock = None
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


class App:
    def __init__(self, root: tk.Tk, host: str, port: int, name: str):
        self.root = root
        self.host = host
        self.port = port
        self.name = name
        self.inbox: queue.Queue = queue.Queue()
        self.net: NetClient | None = None
        self.state: dict | None = None
        self.connected = False
        self.queued = False
        self.opponent_left = False

        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(50, self._poll)
        threading.Thread(target=self._connect, daemon=True, name="connect").start()

    # ---------- 界面搭建 ----------

    def _build(self) -> None:
        root = self.root
        root.title(f"井字棋 · {self.name}")
        root.geometry("420x620")
        root.minsize(360, 560)
        root.configure(bg=BG)

        header = tk.Frame(root, bg=BG, padx=24, pady=18)
        header.pack(fill="x")

        tk.Label(header, text="井字棋", font=(FONT, 20, "bold"),
                 bg=BG, fg=TEXT).pack(anchor="w")

        self.status_var = tk.StringVar(value="正在连接服务器……")
        tk.Label(header, textvariable=self.status_var, font=(FONT, 11),
                 bg=BG, fg=MUTED, anchor="w", justify="left",
                 wraplength=360).pack(anchor="w", pady=(6, 10))

        self.players_var = tk.StringVar(value="")
        tk.Label(header, textvariable=self.players_var, font=(FONT, 10),
                 bg=BG, fg=TEXT, anchor="w").pack(anchor="w")

        self.score_var = tk.StringVar(value="")
        tk.Label(header, textvariable=self.score_var, font=(FONT, 10),
                 bg=BG, fg=MUTED, anchor="w").pack(anchor="w", pady=(2, 0))

        controls = tk.Frame(root, bg=BG, padx=24, pady=18)
        controls.pack(side="bottom", fill="x")
        controls.columnconfigure(0, weight=1)
        controls.columnconfigure(1, weight=1)

        self.queue_btn = self._mk_button(controls, "开始匹配", self._on_queue)
        self.queue_btn.grid(row=0, column=0, sticky="ew", padx=4, pady=4)
        self.cancel_btn = self._mk_button(controls, "取消匹配", self._on_cancel)
        self.cancel_btn.grid(row=0, column=1, sticky="ew", padx=4, pady=4)
        self.rematch_btn = self._mk_button(controls, "再来一局", self._on_rematch)
        self.rematch_btn.grid(row=1, column=0, sticky="ew", padx=4, pady=4)
        self.leave_btn = self._mk_button(controls, "离开对局", self._on_leave)
        self.leave_btn.grid(row=1, column=1, sticky="ew", padx=4, pady=4)

        board = tk.Frame(root, bg=BG, padx=24)
        board.pack(expand=True)
        self.cells: list[tk.Button] = []
        for index in range(9):
            cell = tk.Button(
                board, text="", width=4, height=2,
                font=(FONT, 28, "bold"),
                bg=PANEL, fg=TEXT, activebackground=HOVER, activeforeground=TEXT,
                disabledforeground=MUTED, relief="flat", bd=0,
                highlightthickness=0, cursor="hand2",
                command=lambda i=index: self._on_cell(i),
            )
            cell.grid(row=index // 3, column=index % 3,
                      padx=3, pady=3, sticky="nsew")
            self.cells.append(cell)
        for i in range(3):
            board.rowconfigure(i, weight=1)
            board.columnconfigure(i, weight=1)

        self._clear_board()
        self._refresh_controls()

    def _mk_button(self, parent: tk.Widget, text: str, command) -> tk.Button:
        return tk.Button(
            parent, text=text, command=command, font=(FONT, 10),
            bg=PANEL, fg=TEXT, activebackground=HOVER, activeforeground=TEXT,
            disabledforeground="#64748b", relief="flat", bd=0,
            highlightthickness=0, cursor="hand2", pady=9,
        )

    # ---------- 网络 ----------

    def _connect(self) -> None:
        net = NetClient(self.host, self.port, self.name, self.inbox)
        self.net = net
        try:
            net.connect()
        except OSError as exc:
            self.inbox.put({"type": "_connect_failed", "message": str(exc)})

    # ---------- 消息轮询 ----------

    def _poll(self) -> None:
        try:
            while True:
                self._handle(self.inbox.get_nowait())
        except queue.Empty:
            pass
        self.root.after(50, self._poll)

    def _handle(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "hello_ok":
            self.name = message.get("name", self.name)
            self.connected = True
            self._status(f"已连接。你好，{self.name}！点击「开始匹配」找对手。")
        elif kind == "queued":
            self.queued = True
            self._status("正在寻找对手……")
        elif kind == "cancelled":
            self.queued = False
            self._status("已取消匹配。")
        elif kind == "game":
            self.queued = False
            self.opponent_left = False
            self.state = message["state"]
            self._render()
        elif kind == "opponent_left":
            self.opponent_left = True
            if self.state is not None:
                self._status(f"{self.status_var.get()} 对手已离开，可以重新匹配。")
        elif kind == "left":
            self.queued = False
            self.state = None
            self.opponent_left = False
            self._status("你已离开对局。")
            self._clear_board()
        elif kind == "info":
            self._status(message.get("message", ""))
        elif kind == "error":
            self._status(f"提示：{message.get('message', '操作失败')}")
        elif kind == "_connect_failed":
            self.connected = False
            self._status(f"连接失败：{message.get('message')}\n"
                         "请确认服务端已启动，地址和端口是否正确。")
        elif kind == "_closed":
            if not self.connected:
                return
            self.connected = False
            self.queued = False
            self.state = None
            self._status("与服务器的连接已断开。")
            self._clear_board()
        self._refresh_controls()

    # ---------- 渲染 ----------

    def _status(self, text: str) -> None:
        self.status_var.set(text)

    def _clear_board(self) -> None:
        for cell in self.cells:
            cell.config(text="", bg=PANEL, state="disabled", fg=TEXT,
                        disabledforeground=MUTED)
        self.players_var.set("")
        self.score_var.set("")

    def _render(self) -> None:
        state = self.state
        if state is None:
            self._clear_board()
            return
        you = state["you"]
        names = state["players"]
        board = state["board"]
        winning = set(state.get("line") or [])

        for index, cell in enumerate(self.cells):
            value = board[index]
            clickable = (state["status"] == "playing"
                         and state["turn"] == you and not value)
            color = X_COLOR if value == "X" else O_COLOR if value == "O" else MUTED
            cell.config(
                text=value,
                fg=color,
                disabledforeground=color,
                bg=WIN_BG if index in winning else PANEL,
                state="normal" if clickable else "disabled",
            )

        x_label = f"X: {names['X']}" + ("（你）" if you == "X" else "")
        o_label = f"O: {names['O']}" + ("（你）" if you == "O" else "")
        self.players_var.set(f"{x_label}      {o_label}")
        self.score_var.set(f"比分  {state['score']['X']} : {state['score']['O']}")

        status = state["status"]
        if status == "playing":
            if state["turn"] == you:
                self._status(f"轮到你落子（{you}）")
            else:
                self._status(f"等待 {names[state['turn']]} 落子（{state['turn']}）……")
        elif status == "won":
            self._status("你赢了！" if state["winner"] == you
                         else f"你输了，{state['winner']} 获胜。")
        elif status == "draw":
            self._status("平局。")
        else:
            self._status("对手已离开，对局结束。可以重新匹配。")

    def _refresh_controls(self) -> None:
        state = self.state
        finished = state is not None and state["status"] in ("won", "draw")
        idle = state is None or state["status"] == "aborted"
        can_queue = idle or (finished and self.opponent_left)
        votes = len(state.get("rematch_votes", [])) if state else 0
        voted = bool(state and state["you"] in state.get("rematch_votes", []))

        self.queue_btn.config(
            state="normal" if self.connected and not self.queued and can_queue
            else "disabled")
        self.cancel_btn.config(
            state="normal" if self.connected and self.queued else "disabled")
        self.leave_btn.config(
            state="normal" if self.connected and state is not None else "disabled")
        self.rematch_btn.config(
            state="normal" if (self.connected and finished
                               and not self.opponent_left and not voted)
            else "disabled",
            text=f"再来一局（{votes}/2）" if votes else "再来一局",
        )

    # ---------- 操作 ----------

    def _on_queue(self) -> None:
        if self.net is not None and self.net.send({"type": "queue"}):
            self.queued = True
            self._status("正在寻找对手……")
            self._refresh_controls()

    def _on_cancel(self) -> None:
        if self.net is not None:
            self.net.send({"type": "cancel"})

    def _on_rematch(self) -> None:
        if self.net is not None:
            self.net.send({"type": "rematch"})
        self.rematch_btn.config(state="disabled")

    def _on_leave(self) -> None:
        if self.net is not None:
            self.net.send({"type": "leave"})

    def _on_cell(self, index: int) -> None:
        state = self.state
        if (state is None or state["status"] != "playing"
                or state["turn"] != state["you"] or state["board"][index]):
            return
        self.cells[index].config(state="disabled")
        if self.net is not None:
            self.net.send({"type": "move", "cell": index})

    # ---------- 退出 ----------

    def _on_close(self) -> None:
        if self.net is not None:
            self.net.close()
        self.root.destroy()


def main() -> None:
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass  # 非 Windows 或旧系统，忽略

    parser = argparse.ArgumentParser(description="井字棋图形客户端")
    parser.add_argument("--server", default="127.0.0.1", help="服务端地址")
    parser.add_argument("--port", type=int, default=8765, help="服务端端口")
    parser.add_argument("--name", default="玩家", help="昵称")
    args = parser.parse_args()

    root = tk.Tk()
    App(root, args.server, args.port, args.name.strip() or "玩家")
    root.mainloop()


if __name__ == "__main__":
    main()

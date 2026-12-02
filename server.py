"""井字棋服务端（asyncio + TCP + JSON 行协议）。

服务端是唯一权威：棋盘、轮次、胜负判定全部在这里完成。
客户端只发送意图，并渲染服务端广播的完整状态快照。

运行：
    python server.py --host 0.0.0.0 --port 8765
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import logging

import protocol

log = logging.getLogger("jingziqi.server")


def clean_name(raw, fallback: str) -> str:
    """把客户端昵称限制为可打印、无多余空白、最长 20 字。"""
    if not isinstance(raw, str):
        return fallback
    printable = "".join(ch for ch in raw if ch.isprintable())
    name = " ".join(printable.split())
    return name[:20] or fallback


class Game:
    """一局井字棋；重赛时在同一对象内重置，保留比分。"""

    _ids = itertools.count(1)

    def __init__(self, first: "Client", second: "Client"):
        self.id = next(Game._ids)
        self.players = {"X": first, "O": second}
        self.board: list[str] = [""] * 9
        self.turn = "X"
        self.status = "playing"          # playing | won | draw | aborted
        self.winner: str | None = None
        self.line: tuple[int, ...] | None = None
        self.reason: str | None = None
        self.score = {"X": 0, "O": 0}
        self.rematch_votes: set[str] = set()
        self.round = 0

    def symbol_of(self, client: "Client") -> str | None:
        for symbol, player in self.players.items():
            if player is client:
                return symbol
        return None

    def opponent_of(self, client: "Client") -> "Client | None":
        symbol = self.symbol_of(client)
        if symbol is None:
            return None
        return self.players["O" if symbol == "X" else "X"]

    def play(self, client: "Client", cell: int) -> str | None:
        """执行一次落子；成功返回 None，失败返回给玩家看的错误信息。"""
        if self.status != "playing":
            return "对局已经结束"
        symbol = self.symbol_of(client)
        if symbol is None:
            return "你不在这个对局中"
        if symbol != self.turn:
            return "还没轮到你"
        if not 0 <= cell < 9:
            return "格子编号必须是 0-8"
        if self.board[cell]:
            return "这个格子已经有棋子了"

        self.board[cell] = symbol
        winner, line = protocol.win_line(self.board)
        if winner:
            self.status = "won"
            self.winner = winner
            self.line = line
            self.score[winner] += 1
        elif protocol.is_full(self.board):
            self.status = "draw"
        else:
            self.turn = "O" if symbol == "X" else "X"
        return None

    def reset_for_rematch(self) -> None:
        """双方都同意重赛：清空棋盘，交换先手。"""
        self.round += 1
        self.board = [""] * 9
        self.status = "playing"
        self.winner = None
        self.line = None
        self.reason = None
        self.rematch_votes.clear()
        self.turn = "X" if self.round % 2 == 0 else "O"

    def snapshot(self, viewer: "Client") -> dict:
        """针对某个玩家视角的完整对局快照。"""
        return {
            "game_id": self.id,
            "board": list(self.board),
            "turn": self.turn,
            "status": self.status,
            "winner": self.winner,
            "line": list(self.line) if self.line else None,
            "players": {symbol: p.name for symbol, p in self.players.items()},
            "you": self.symbol_of(viewer),
            "score": dict(self.score),
            "reason": self.reason,
            "rematch_votes": sorted(self.rematch_votes),
        }


class Client:
    """一条 TCP 连接。"""

    _ids = itertools.count(1)

    def __init__(self, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter,
                 server: "Server"):
        self.reader = reader
        self.writer = writer
        self.server = server
        self.id = next(Client._ids)
        self.name = f"玩家{self.id}"
        self.game: Game | None = None
        self.alive = True
        self.peer = writer.get_extra_info("peername")

    async def send(self, message: dict) -> None:
        if self.writer.is_closing():
            return
        try:
            self.writer.write(protocol.encode(message))
            await self.writer.drain()
        except (ConnectionError, OSError):
            log.debug("向 %s 发送失败", self)

    async def serve(self) -> None:
        await self.send({"type": "welcome", "client_id": self.id, "name": self.name})
        try:
            while True:
                line = await self.reader.readline()
                if not line:
                    break
                try:
                    message = protocol.decode(line)
                except ValueError as exc:
                    await self.send({"type": "error", "message": str(exc)})
                    continue
                await self.server.dispatch(self, message)
        except (ConnectionError, OSError, ValueError) as exc:
            log.debug("连接异常：%s", exc)
        finally:
            await self.server.drop(self)

    def close(self) -> None:
        if not self.writer.is_closing():
            self.writer.close()

    def __repr__(self) -> str:
        return f"<Client {self.id} {self.name!r} {self.peer}>"


class Server:
    """匹配队列 + 对局表。所有回调都在同一个事件循环里执行，不需要锁。"""

    def __init__(self) -> None:
        self.clients: set[Client] = set()
        self.queue: list[Client] = []
        self.games: dict[int, Game] = {}

    async def start(self, host: str, port: int) -> asyncio.Server:
        return await asyncio.start_server(self._accept, host, port)

    async def _accept(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        client = Client(reader, writer, self)
        self.clients.add(client)
        log.info("客户端已连接：%s", client)
        await client.serve()

    async def dispatch(self, client: Client, message: dict) -> None:
        handlers = {
            "hello": self.on_hello,
            "queue": self.on_queue,
            "cancel": self.on_cancel,
            "move": self.on_move,
            "rematch": self.on_rematch,
            "leave": self.on_leave,
            "ping": self.on_ping,
        }
        handler = handlers.get(message.get("type"))
        if handler is None:
            await self._error(client, f"未知消息类型: {message.get('type')!r}")
            return
        await handler(client, message)

    async def _error(self, client: Client, text: str) -> None:
        await client.send({"type": "error", "message": text})

    async def on_hello(self, client: Client, message: dict) -> None:
        client.name = clean_name(message.get("name"), client.name)
        await client.send({"type": "hello_ok", "client_id": client.id,
                           "name": client.name})
        log.info("%s 自我介绍为 %r", client, client.name)

    async def on_queue(self, client: Client, message: dict) -> None:
        if client.game is not None:
            await self._error(client, "你已在对局中，请先离开当前对局")
            return
        if client in self.queue:
            await client.send({"type": "queued",
                               "position": self.queue.index(client) + 1})
            return
        while self.queue:
            opponent = self.queue.pop(0)
            if opponent is client or not opponent.alive or opponent.game is not None:
                continue
            game = Game(opponent, client)
            self.games[game.id] = game
            opponent.game = game
            client.game = game
            log.info("对局 #%s 开始：%r (X) vs %r (O)",
                     game.id, opponent.name, client.name)
            await self._broadcast(game)
            return
        self.queue.append(client)
        await client.send({"type": "queued", "position": len(self.queue)})

    async def on_cancel(self, client: Client, message: dict) -> None:
        if client in self.queue:
            self.queue.remove(client)
            await client.send({"type": "cancelled"})
        else:
            await self._error(client, "你不在匹配队列中")

    async def on_move(self, client: Client, message: dict) -> None:
        game = client.game
        if game is None:
            await self._error(client, "你当前没有对局")
            return
        cell = message.get("cell")
        if isinstance(cell, bool) or not isinstance(cell, int):
            await self._error(client, "cell 必须是 0-8 的整数")
            return
        error = game.play(client, cell)
        if error:
            await self._error(client, error)
            return
        await self._broadcast(game)

    async def on_rematch(self, client: Client, message: dict) -> None:
        game = client.game
        if game is None:
            await self._error(client, "你当前没有对局")
            return
        if game.status not in ("won", "draw"):
            await self._error(client, "对局还没结束")
            return
        game.rematch_votes.add(game.symbol_of(client))
        if len(game.rematch_votes) == 2:
            game.reset_for_rematch()
            log.info("对局 #%s 开始第 %s 回合", game.id, game.round + 1)
        await self._broadcast(game)

    async def on_leave(self, client: Client, message: dict) -> None:
        await self.leave_game(client)
        await client.send({"type": "left"})

    async def on_ping(self, client: Client, message: dict) -> None:
        await client.send({"type": "pong"})

    async def _broadcast(self, game: Game) -> None:
        for client in game.players.values():
            await client.send({"type": "game", "state": game.snapshot(client)})

    async def leave_game(self, client: Client) -> None:
        """让客户端脱离当前对局，并妥善通知对手。"""
        game = client.game
        if game is None:
            return
        client.game = None
        self.games.pop(game.id, None)
        opponent = game.opponent_of(client)
        if opponent is not None:
            opponent.game = None
            if game.status == "playing":
                game.status = "aborted"
                game.reason = "opponent_left"
                await opponent.send({"type": "game",
                                     "state": game.snapshot(opponent)})
            else:
                # 对局已经结束：保留最终结果，只告诉对手无法再重赛
                await opponent.send({"type": "opponent_left"})
        log.info("对局 #%s 结束：%r 离开", game.id, client.name)

    async def drop(self, client: Client) -> None:
        """连接断开后的统一清理。"""
        if not client.alive:
            return
        client.alive = False
        self.clients.discard(client)
        if client in self.queue:
            self.queue.remove(client)
        await self.leave_game(client)
        client.close()
        log.info("客户端已断开：%s", client)


async def run_server(host: str, port: int) -> None:
    server = Server()
    tcp = await server.start(host, port)
    addresses = ", ".join(str(sock.getsockname()[:2]) for sock in tcp.sockets)
    log.info("井字棋服务端已启动：%s", addresses)
    async with tcp:
        await tcp.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description="井字棋服务端")
    parser.add_argument("--host", default="0.0.0.0",
                        help="监听地址，默认 0.0.0.0（局域网可访问）")
    parser.add_argument("--port", type=int, default=8765,
                        help="监听端口，默认 8765")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        asyncio.run(run_server(args.host, args.port))
    except KeyboardInterrupt:
        log.info("服务端已停止")


if __name__ == "__main__":
    main()

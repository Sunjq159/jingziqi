"""集成测试：在同一个进程里启动服务端，用真实 TCP 客户端走完整流程。

运行：
    python test_game.py -v
"""

from __future__ import annotations

import asyncio
import unittest

import protocol
import server


class Conn:
    """测试用的最小客户端。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self.closed = False

    async def send(self, **message) -> None:
        self.writer.write(protocol.encode(message))
        await self.writer.drain()

    async def recv(self, kind: str | None = None, timeout: float = 5.0) -> dict:
        while True:
            line = await asyncio.wait_for(self.reader.readline(), timeout)
            if not line:
                raise AssertionError("服务端关闭了连接")
            message = protocol.decode(line)
            if kind is None or message["type"] == kind:
                return message

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except (ConnectionError, OSError):
            pass


class ProtocolTest(unittest.TestCase):
    def test_win_line(self):
        board = ["X", "X", "X", "", "O", "", "O", "", ""]
        self.assertEqual(protocol.win_line(board), ("X", (0, 1, 2)))

    def test_draw(self):
        board = ["X", "O", "X", "X", "O", "O", "O", "X", "X"]
        self.assertEqual(protocol.win_line(board), (None, None))
        self.assertTrue(protocol.is_full(board))

    def test_encode_decode_roundtrip(self):
        message = {"type": "hello", "name": "小明"}
        self.assertEqual(protocol.decode(protocol.encode(message)), message)

    def test_decode_rejects_garbage(self):
        with self.assertRaises(ValueError):
            protocol.decode(b"not json\n")
        with self.assertRaises(ValueError):
            protocol.decode(b'{"no_type": 1}\n')


class ServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.app = server.Server()
        self.tcp = await self.app.start("127.0.0.1", 0)
        self.port = self.tcp.sockets[0].getsockname()[1]
        self.conns: list[Conn] = []

    async def asyncTearDown(self) -> None:
        for conn in self.conns:
            await conn.close()
        self.tcp.close()
        await self.tcp.wait_closed()

    async def connect(self, name: str) -> Conn:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        conn = Conn(reader, writer)
        self.conns.append(conn)
        await conn.send(type="hello", name=name)
        reply = await conn.recv("hello_ok")
        self.assertEqual(reply["name"], name)
        return conn

    async def pair(self) -> tuple[Conn, Conn, dict, dict]:
        a = await self.connect("A")
        b = await self.connect("B")
        await a.send(type="queue")
        await a.recv("queued")
        await b.send(type="queue")
        state_a = (await a.recv("game"))["state"]
        state_b = (await b.recv("game"))["state"]
        return a, b, state_a, state_b

    async def test_matchmaking(self):
        a, b, state_a, state_b = await self.pair()
        self.assertEqual({state_a["you"], state_b["you"]}, {"X", "O"})
        self.assertEqual(state_a["players"], {"X": "A", "O": "B"})
        self.assertEqual(state_b["you"], "O")
        self.assertEqual(state_a["board"], [""] * 9)
        self.assertEqual(state_a["turn"], "X")
        self.assertEqual(state_a["status"], "playing")
        self.assertEqual(state_a["score"], {"X": 0, "O": 0})

    async def test_rules_win_and_rematch(self):
        a, b, state_a, _ = await self.pair()
        if state_a["you"] == "X":
            x, o = a, b
        else:
            x, o = b, a

        # 非回合落子被拒绝
        await o.send(type="move", cell=4)
        error = await o.recv("error")
        self.assertIn("还没轮到你", error["message"])

        # X 落子后双方都收到新快照
        await x.send(type="move", cell=0)
        state_x = (await x.recv("game"))["state"]
        state_o = (await o.recv("game"))["state"]
        self.assertEqual(state_x["board"][0], "X")
        self.assertEqual(state_o["board"][0], "X")
        self.assertEqual(state_x["turn"], "O")

        # 占用格子被拒绝
        await o.send(type="move", cell=0)
        error = await o.recv("error")
        self.assertIn("已经有棋子", error["message"])

        # X: 0,1,2  O: 3,4 —— X 连成第一行
        final_x = final_o = None
        for actor, cell in ((o, 3), (x, 1), (o, 4), (x, 2)):
            await actor.send(type="move", cell=cell)
            final_x = (await x.recv("game"))["state"]
            final_o = (await o.recv("game"))["state"]
        self.assertEqual(final_x["status"], "won")
        self.assertEqual(final_x["winner"], "X")
        self.assertEqual(final_x["line"], [0, 1, 2])
        self.assertEqual(final_x["score"], {"X": 1, "O": 0})
        self.assertEqual(final_o["winner"], "X")
        self.assertEqual(final_o["you"], "O")

        # 一方点重赛：仍显示旧结果，记录一票
        await x.send(type="rematch")
        self.assertEqual((await x.recv("game"))["state"]["rematch_votes"], ["X"])
        await o.recv("game")

        # 双方都点重赛：清空棋盘、交换先手、比分保留
        await o.send(type="rematch")
        rematch_x = (await x.recv("game"))["state"]
        rematch_o = (await o.recv("game"))["state"]
        self.assertEqual(rematch_x["status"], "playing")
        self.assertEqual(rematch_x["board"], [""] * 9)
        self.assertEqual(rematch_x["turn"], "O")
        self.assertEqual(rematch_o["turn"], "O")
        self.assertEqual(rematch_x["score"], {"X": 1, "O": 0})
        self.assertEqual(rematch_x["rematch_votes"], [])

    async def test_disconnect_aborts_game(self):
        a, b, _, _ = await self.pair()
        await a.close()
        state = (await b.recv("game"))["state"]
        self.assertEqual(state["status"], "aborted")
        self.assertEqual(state["reason"], "opponent_left")

    async def test_opponent_left_after_game(self):
        a, b, state_a, _ = await self.pair()
        if state_a["you"] == "X":
            x, o = a, b
        else:
            x, o = b, a

        for actor, cell in ((x, 0), (o, 3), (x, 1), (o, 4), (x, 2)):
            await actor.send(type="move", cell=cell)
            await x.recv("game")
            await o.recv("game")

        await o.close()
        message = await x.recv()
        self.assertEqual(message["type"], "opponent_left")
        # 对手离开后，服务端已释放该对局，可以重新匹配
        await x.send(type="queue")
        self.assertEqual((await x.recv("queued"))["type"], "queued")

    async def test_concurrent_games(self):
        async def bot(name: str) -> dict:
            conn = await self.connect(name)
            await conn.send(type="queue")
            while True:
                message = await conn.recv()
                if message["type"] != "game":
                    continue
                state = message["state"]
                if state["status"] != "playing":
                    return state
                if state["turn"] == state["you"]:
                    empty = [i for i, value in enumerate(state["board"])
                             if not value]
                    await conn.send(type="move", cell=empty[0])

        results = await asyncio.gather(*(bot(f"P{i}") for i in range(12)))
        self.assertEqual(len(results), 12)
        self.assertEqual(len({state["game_id"] for state in results}), 6)
        for state in results:
            self.assertIn(state["status"], ("won", "draw"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

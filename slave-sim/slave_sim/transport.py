"""传输层：TCP 服务端 / UDP 服务端 / 串口。"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from .codec import DecodedFrame, FrameSplitter, decode_frame, to_hex
from .engine import Engine, Reply
from .spec import Spec

log = logging.getLogger("slave_sim")


def log_rx(frame: bytes, decoded: DecodedFrame) -> None:
    log.info("<- 收 %s | %s", to_hex(frame), decoded.describe())


def log_tx(reply: Reply, decoded: DecodedFrame | None = None) -> None:
    note = reply.source
    if decoded is None:
        log.info("-> 发 %s | %s", to_hex(reply.frame), note)
    else:
        log.info("-> 发 %s | %s（%s）", to_hex(reply.frame), decoded.describe(), note)


async def _answer(engine: Engine, frame: bytes, send, peer: str) -> None:
    decoded = decode_frame(engine.spec, frame)
    log_rx(frame, decoded)
    reply = engine.handle(frame)
    if reply is None:
        log.info("   （不应答）")
        return
    if reply.delay_ms:
        await asyncio.sleep(reply.delay_ms / 1000)
    send(reply.frame)
    log_tx(reply)


# ---------------------------------------------------------------- TCP


async def serve_tcp(spec: Spec, engine: Engine, host: str, port: int) -> None:
    async def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        peer_text = f"{peer[0]}:{peer[1]}" if isinstance(peer, tuple) else str(peer)
        log.info("上位机已连接 %s", peer_text)
        splitter = FrameSplitter(spec)
        buf = bytearray()

        def send(data: bytes) -> None:
            writer.write(data)

        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buf += chunk
                for frame in splitter.feed(buf):
                    await _answer(engine, frame, send, peer_text)
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 单连接异常不应拖垮服务
            log.error("连接处理异常 %s: %s", peer_text, exc)
        finally:
            log.info("上位机断开 %s", peer_text)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(on_client, host, port)
    addrs = ", ".join(str(s.getsockname()[:2]) for s in server.sockets or [])
    log.info("TCP 模拟器已启动，监听 %s", addrs)
    async with server:
        await server.serve_forever()


# ---------------------------------------------------------------- UDP


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, spec: Spec, engine: Engine):
        self.spec = spec
        self.engine = engine
        self.transport: asyncio.DatagramTransport | None = None
        self.tasks: set[asyncio.Task] = set()

    def connection_made(self, transport) -> None:  # type: ignore[override]
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        def send(payload: bytes) -> None:
            assert self.transport is not None
            self.transport.sendto(payload, addr)

        task = asyncio.create_task(_answer(self.engine, data, send, str(addr)))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def error_received(self, exc: Exception) -> None:
        log.warning("UDP 错误: %s", exc)


async def serve_udp(spec: Spec, engine: Engine, host: str, port: int) -> None:
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _UdpProtocol(spec, engine), local_addr=(host, port))
    log.info("UDP 模拟器已启动，监听 %s:%s", host, port)
    try:
        await asyncio.Event().wait()
    finally:
        transport.close()


# ---------------------------------------------------------------- 串口


async def serve_serial(spec: Spec, engine: Engine, device: str, baud: int,
                       bytesize: int = 8, parity: str = "N", stopbits: int = 1) -> None:
    try:
        import serial  # pyserial 是可选依赖
    except ImportError as exc:
        raise SystemExit("串口模式需要 pyserial：pip install pyserial") from exc

    port = serial.Serial(device, baud, bytesize=bytesize, parity=parity, stopbits=stopbits, timeout=0.2)
    log.info("串口模拟器已启动 %s @ %d %d%s%d", device, baud, bytesize, parity, stopbits)
    loop = asyncio.get_running_loop()
    buf = bytearray()
    splitter = FrameSplitter(spec)
    try:
        while True:
            chunk = await loop.run_in_executor(None, port.read, 4096)
            if not chunk:
                continue
            buf += chunk
            for frame in splitter.feed(buf):
                await _answer(engine, frame, port.write, device)
    finally:
        port.close()


# ---------------------------------------------------------------- 统一入口


async def run(spec: Spec, engine: Engine, options: dict[str, Any]) -> None:
    kind = str(options.get("transport") or spec.transport.get("type") or "tcp").lower()
    if kind == "tcp":
        await serve_tcp(
            spec, engine,
            host=str(options.get("host") or spec.transport.get("host") or "0.0.0.0"),
            port=int(options.get("port") or spec.transport.get("port") or 5020),
        )
    elif kind == "udp":
        await serve_udp(
            spec, engine,
            host=str(options.get("host") or spec.transport.get("host") or "0.0.0.0"),
            port=int(options.get("port") or spec.transport.get("port") or 5020),
        )
    elif kind == "serial":
        device = options.get("device") or spec.transport.get("device") or spec.transport.get("port")
        if not device:
            raise SystemExit("串口模式需要 --device（或协议文件里的 transport.device）")
        await serve_serial(
            spec, engine, str(device),
            baud=int(options.get("baud") or spec.transport.get("baud") or 9600),
            bytesize=int(spec.transport.get("bytesize", 8)),
            parity=str(spec.transport.get("parity", "N")),
            stopbits=float(spec.transport.get("stopbits", 1)),
        )
    else:
        raise SystemExit(f"不支持的传输类型: {kind}（可选 tcp / udp / serial）")

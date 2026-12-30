"""命令行入口：parse / validate / list / serve / client。"""
from __future__ import annotations

import argparse
import asyncio
import logging
import socket
import sys
import time
from pathlib import Path

from .codec import FrameSplitter, decode_fields, decode_frame, encode_fields, encode_frame
from .crc import parse_hex, to_hex
from .doc_extract import extract
from .engine import Engine
from .spec import SpecError, load_spec
from .spec_gen import build_draft, build_replies_draft


def _setup_log(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-5s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("slave_sim").setLevel(logging.DEBUG if verbose else logging.INFO)


def cmd_parse(args: argparse.Namespace) -> int:
    doc = extract(args.document)
    draft = build_draft(doc)
    out = Path(args.output) if args.output else Path(args.document).with_name("protocol.yaml")
    if out.exists() and not args.force:
        print(f"目标已存在，未覆盖：{out}（加 --force 覆盖）", file=sys.stderr)
        return 1
    out.write_text(draft, encoding="utf-8")
    print(f"协议草稿已生成: {out}")

    replies = Path(args.replies) if args.replies else out.with_name("replies.yaml")
    if not replies.exists() or args.force:
        import yaml
        spec_dict = yaml.safe_load(draft) or {}
        replies.write_text(build_replies_draft(spec_dict, doc), encoding="utf-8")
        print(f"应答配置已生成: {replies}")
    print("下一步：核对 protocol.yaml 的偏移/校验/字段，然后 serve 启动模拟器。")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    try:
        spec = load_spec(args.protocol)
    except SpecError as exc:
        print(f"校验失败:\n{exc}", file=sys.stderr)
        return 2
    engine = Engine(spec, args.replies)
    print(engine.describe())
    if spec.commands:
        print("\n示例响应帧（按当前回复配置、请求字段取 0）:")
        for cmd in spec.commands[:8]:
            try:
                frame = engine.reply_preview(cmd)
                print(f"  {cmd.code:#04x} -> {to_hex(frame)}")
            except Exception as exc:
                print(f"  {cmd.code:#04x} -> 无法生成: {exc}")
    print("\n协议定义通过校验。")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    spec = load_spec(args.protocol)
    engine = Engine(spec, args.replies)
    print(engine.describe())
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from . import transport

    spec = load_spec(args.protocol)
    engine = Engine(spec, args.replies)
    print(engine.describe())
    print()
    options = {
        "transport": args.transport,
        "host": args.host,
        "port": args.port,
        "device": args.device,
        "baud": args.baud,
    }
    try:
        asyncio.run(transport.run(spec, engine, options))
    except KeyboardInterrupt:
        print("\n模拟器已停止。")
    return 0


def cmd_client(args: argparse.Namespace) -> int:
    spec = load_spec(args.protocol)
    if args.hex:
        request = parse_hex(args.hex)
    elif args.cmd is not None:
        cmd = spec.find_command(int(str(args.cmd), 0))
        if cmd is None:
            print(f"协议里没有命令 {args.cmd}", file=sys.stderr)
            return 2
        data = encode_fields(cmd.request, lambda fd: fd.default, {})
        request = encode_frame(spec, cmd.code, data)
    else:
        print("需要 --hex 或 --cmd", file=sys.stderr)
        return 2

    host = args.host or "127.0.0.1"
    port = args.port or int(spec.transport.get("port") or 5020)
    print(f"发送 -> {to_hex(request)}")
    try:
        sock = socket.create_connection((host, port), timeout=3)
    except OSError as exc:
        print(f"连接 {host}:{port} 失败: {exc}（模拟器没启动？）", file=sys.stderr)
        return 1
    sock.sendall(request)
    splitter = FrameSplitter(spec)
    buf = bytearray()
    reply = None
    deadline = time.time() + args.timeout
    try:
        while time.time() < deadline:
            sock.settimeout(max(0.05, deadline - time.time()))
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            frames = splitter.feed(buf)
            if frames:
                reply = frames[0]
                break
    except socket.timeout:
        pass
    finally:
        sock.close()

    if reply is None:
        print("未收到应答（超时）")
        return 1
    decoded = decode_frame(spec, reply)
    print(f"应答 <- {to_hex(reply)} | {decoded.describe()}")
    cmd = spec.find_command(decoded.command) if decoded.command is not None else None
    if cmd and cmd.response:
        try:
            values = decode_fields(cmd.response, decoded.data)
            print("解析字段: " + ", ".join(f"{k}={v}" for k, v in values.items()))
        except Exception as exc:
            print(f"响应字段解析失败: {exc}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="slave_sim",
        description="下位机协议模拟器：文档 -> 协议定义 -> 自动应答上位机")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sub = parser.add_subparsers(dest="command", required=True)

    p_parse = sub.add_parser("parse", help="解析协议文档，生成 protocol.yaml 与 replies.yaml 草稿")
    p_parse.add_argument("document", help="协议文档路径（pdf / docx / md / txt）")
    p_parse.add_argument("-o", "--output", help="输出的协议文件，默认与文档同目录的 protocol.yaml")
    p_parse.add_argument("-r", "--replies", help="输出的应答配置文件，默认与协议文件同目录的 replies.yaml")
    p_parse.add_argument("-f", "--force", action="store_true", help="覆盖已存在的文件")
    p_parse.set_defaults(func=cmd_parse)

    p_val = sub.add_parser("validate", help="校验协议定义并预览示例响应帧")
    p_val.add_argument("protocol")
    p_val.add_argument("-r", "--replies")
    p_val.set_defaults(func=cmd_validate)

    p_list = sub.add_parser("list", help="列出协议里的命令表")
    p_list.add_argument("protocol")
    p_list.add_argument("-r", "--replies")
    p_list.set_defaults(func=cmd_list)

    p_serve = sub.add_parser("serve", help="启动下位机模拟器")
    p_serve.add_argument("protocol")
    p_serve.add_argument("-r", "--replies", help="应答配置文件（热加载）")
    p_serve.add_argument("-t", "--transport", choices=["tcp", "udp", "serial"], help="覆盖协议里的传输类型")
    p_serve.add_argument("--host")
    p_serve.add_argument("--port", type=int)
    p_serve.add_argument("--device", help="串口设备，例如 /dev/ttyUSB0 或 COM3")
    p_serve.add_argument("--baud", type=int)
    p_serve.set_defaults(func=cmd_serve)

    p_client = sub.add_parser("client", help="用一条请求帧测试模拟器（模拟上位机）")
    p_client.add_argument("protocol")
    p_client.add_argument("--hex", help="原始请求帧，例如 'AA 55 00 02 01 03 xx xx'")
    p_client.add_argument("--cmd", help="按命令码自动构造全 0 请求帧，例如 0x03")
    p_client.add_argument("--host", default="127.0.0.1")
    p_client.add_argument("--port", type=int)
    p_client.add_argument("--timeout", type=float, default=1.5)
    p_client.set_defaults(func=cmd_client)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_log(args.verbose)
    try:
        return args.func(args)
    except SpecError as exc:
        print(f"协议定义有问题:\n{exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2

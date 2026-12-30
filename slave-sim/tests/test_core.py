import os
import sys
import time
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from slave_sim.codec import (FrameSplitter, decode_fields, decode_frame,
                             encode_fields, encode_frame, eval_expr)
from slave_sim.crc import crc16_modbus, to_hex
from slave_sim.engine import Engine, ReplyError
from slave_sim.spec import load_spec

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ROOT / "examples" / "protocol.yaml"
REPLIES = ROOT / "examples" / "replies.yaml"


class CrcTest(unittest.TestCase):
    def test_modbus_known_value(self):
        self.assertEqual(crc16_modbus(b"123456789"), 0x4B37)


class CodecTest(unittest.TestCase):
    def setUp(self):
        self.spec = load_spec(PROTOCOL)

    def test_roundtrip(self):
        cmd = self.spec.find_command(0x03)
        data = encode_fields(cmd.request, lambda fd: {"start": 0x0102, "count": 3}.get(fd.name, 0))
        frame = encode_frame(self.spec, 0x03, data, address=7)
        decoded = decode_frame(self.spec, frame)
        self.assertTrue(decoded.ok)
        self.assertEqual(decoded.command, 0x03)
        self.assertEqual(decoded.address, 7)
        self.assertEqual(decoded.data, data)
        self.assertEqual(decode_fields(cmd.request, decoded.data),
                         {"start": 0x0102, "count": 3})

    def test_length_and_crc_layout(self):
        spec = load_spec(PROTOCOL)
        frame = encode_frame(spec, 0x01, bytes([0, 0, 0, 0, 1]), address=1)
        # 头2 + 地址1 + 长度2 + 命令1 + 数据5 + CRC2 = 13
        self.assertEqual(len(frame), 13)
        # 长度域 = 长度域之后的字节数 = 命令1 + 数据5 + CRC2
        self.assertEqual(int.from_bytes(frame[3:5], "big"), 8)
        self.assertTrue(decode_frame(spec, frame).ok)

    def test_splitter_handles_garbage_and_batch(self):
        spec = load_spec(PROTOCOL)
        f1 = encode_frame(spec, 0x01, b"\x00\x00\x00\x00\x01", address=1)
        f2 = encode_frame(spec, 0x01, b"\x00\x00\x00\x00\x02", address=1)
        splitter = FrameSplitter(spec)
        buf = bytearray(b"\xff\x00" + f1 + f2[:4])
        frames = splitter.feed(buf)
        self.assertEqual(len(frames), 1)
        self.assertEqual(bytes(buf), f2[:4])
        buf += f2[4:]
        self.assertEqual(len(splitter.feed(buf)), 1)
        self.assertEqual(bytes(buf), b"")

    def test_bad_checksum_detected(self):
        spec = load_spec(PROTOCOL)
        frame = bytearray(encode_frame(spec, 0x01, b"\x00" * 5, address=1))
        frame[-1] ^= 0xFF
        self.assertFalse(decode_frame(spec, bytes(frame)).checksum_ok)


class ExprTest(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(eval_expr("count * 2 + 1", {"count": 4}), 9)
        self.assertEqual(eval_expr("(a | 0x30) & 0xFF", {"a": 1}), 0x31)

    def test_rejects_calls(self):
        with self.assertRaises(Exception):
            eval_expr("__import__('os')", {})


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.replies = Path(self.tmp.name) / "replies.yaml"
        self.replies.write_text(
            "default:\n  values: {}\ncommands:\n  \"0x03\":\n    values:\n"
            "      start: \"$echo(start)\"\n      count: \"$echo(count)\"\n"
            "      data: \"$repeat(count*2, 0x22)\"\n", encoding="utf-8")
        self.spec = load_spec(PROTOCOL)
        self.engine = Engine(self.spec, self.replies)

    def tearDown(self):
        self.tmp.cleanup()

    def _request(self, code, values, address=1):
        cmd = self.spec.find_command(code)
        data = encode_fields(cmd.request, lambda fd: values.get(fd.name, fd.default), {})
        return encode_frame(self.spec, code, data, address=address)

    def test_override_reply(self):
        reply = self.engine.handle(self._request(0x03, {"start": 0x10, "count": 2}))
        decoded = decode_frame(self.spec, reply.frame)
        self.assertEqual(decode_fields(self.spec.find_command(0x03).response, decoded.data),
                         {"start": 0x10, "count": 2, "data": b"\x22\x22\x22\x22"})

    def test_default_reply_echoes_request(self):
        # 0x06 没在 replies 里覆盖，应回显请求字段
        reply = self.engine.handle(self._request(0x06, {"reg": 5, "value": -2}))
        decoded = decode_frame(self.spec, reply.frame)
        self.assertEqual(decode_fields(self.spec.find_command(0x06).response, decoded.data),
                         {"reg": 5, "value": -2})
        self.assertEqual(reply.source, "default")

    def test_unknown_command_error_frame(self):
        frame = encode_frame(self.spec, 0x77, b"", address=1)
        reply = self.engine.handle(frame)
        decoded = decode_frame(self.spec, reply.frame)
        self.assertEqual(decoded.command, 0x77 | 0x80)
        self.assertEqual(decoded.data, b"\x01")

    def test_hot_reload_changes_reply(self):
        first = decode_frame(self.spec, self.engine.handle(
            self._request(0x03, {"start": 0, "count": 1})).frame)
        self.assertEqual(first.data[-1], 0x22)
        self.replies.write_text(
            "default:\n  values: {}\ncommands:\n  \"0x03\":\n    values:\n"
            "      start: 0\n      count: 1\n      data: \"0x99\"\n", encoding="utf-8")
        os.utime(self.replies, (time.time() + 5, time.time() + 5))
        second = decode_frame(self.spec, self.engine.handle(
            self._request(0x03, {"start": 0, "count": 1})).frame)
        # data 字段按 count*2=2 字节补齐
        self.assertEqual(second.data, b"\x00\x00\x00\x01\x99\x00")

    def test_raw_reply(self):
        self.replies.write_text(
            "commands:\n  \"0x01\":\n    raw: \"AA BB\"\n", encoding="utf-8")
        os.utime(self.replies, (time.time() + 5, time.time() + 5))
        reply = self.engine.handle(self._request(0x01, {}))
        self.assertEqual(decode_frame(self.spec, reply.frame).data, b"\xaa\xbb")

    def test_bad_macro_reports_without_crash(self):
        self.replies.write_text(
            "commands:\n  \"0x03\":\n    values:\n      data: \"$nope(1)\"\n", encoding="utf-8")
        os.utime(self.replies, (time.time() + 5, time.time() + 5))
        self.assertIsNone(self.engine.handle(self._request(0x03, {"start": 0, "count": 1})))


class SpecGenTest(unittest.TestCase):
    def test_parse_sample_docx(self):
        from slave_sim.doc_extract import extract
        from slave_sim.spec_gen import analyse

        doc_path = ROOT / "examples" / "温控下位机协议.docx"
        if not doc_path.exists():
            self.skipTest("示例文档未生成，先运行 examples/make_sample_doc.py")
        detection = analyse(extract(doc_path))
        frame = detection.spec["frame"]
        self.assertEqual(frame["header"].upper(), "AA 55")
        self.assertEqual(frame["address"]["offset"], 2)
        self.assertEqual(frame["length"]["offset"], 3)
        self.assertEqual(frame["command"]["offset"], 5)
        self.assertEqual(frame["checksum"]["type"], "crc16_modbus")
        self.assertEqual([c["code"] for c in detection.spec["commands"]],
                         ["0x03", "0x06", "0x10", "0x01"])
        self.assertEqual(detection.spec["transport"]["type"], "tcp")


if __name__ == "__main__":
    unittest.main(verbosity=2)

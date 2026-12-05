"""Provide synthetic attachments for offline PR lifecycle fixtures."""
import json
import struct
import zlib


def write_screenshot(path):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    pixels = b"\x00" + bytes([27, 24, 22]) * 2
    path.write_bytes(b"\x89PNG\r\n\x1a\n" +
        chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)) +
        chunk(b"IDAT", zlib.compress(pixels * 2)) + chunk(b"IEND", b""))


def write_fixture_evidence(work, prompt, *, ui=False):
    instructions = json.loads(prompt.rsplit("\n\n", 1)[-1])
    paths = instructions["pull_request_evidence"]["attachments"]
    path = work / paths["after.png" if ui else "architecture.mmd"]
    path.parent.mkdir(parents=True, exist_ok=True)
    if ui:
        write_screenshot(path)
    else:
        path.write_text("flowchart LR\n    Order --> Totals\n")

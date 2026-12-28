#!/usr/bin/env python3
"""打包用：从苹果官网的 iTunes 12.8.3 安装包里取出 CoreADI，核对哈希后压缩成 helpers/oneduo-adi/vendor/CoreADI.gz。
这个文件不入库，只进安装包。地址、位置、哈希直接读 local_mac.rs 里的，和程序自己下载时用的是同一份。"""
import gzip
import hashlib
import re
import struct
import subprocess
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "helpers" / "oneduo-adi" / "vendor" / "CoreADI.gz"
SRC = (ROOT / "3rdparty" / "omnisette" / "src" / "local_mac.rs").read_text("utf-8")


def const(name):
    return re.search(rf'const {name}: [^=]+= "?([^";]+)"?;', SRC).group(1)


SHA = const("LIBRARY_SHA256")


def good(data):
    return hashlib.sha256(data).hexdigest() == SHA


def extract(payload):
    cpio, at = zlib.decompressobj(31).decompress(payload), 0
    while cpio[at:at + 6] == b"070707":
        n, size = int(cpio[at + 59:at + 65], 8), int(cpio[at + 65:at + 76], 8)
        name, data = cpio[at + 76:at + 75 + n].decode(), cpio[at + 76 + n:at + 76 + n + size]
        if name.removeprefix("./") == const("LIBRARY_ENTRY"):
            for i in range(struct.unpack(">I", data[4:8])[0]):
                cpu, _, start, length, _ = struct.unpack(">5I", data[8 + i * 20:28 + i * 20])
                if cpu == 0x01000007:
                    return data[start:start + length]
        at += 76 + n + size
    raise SystemExit("❌ 苹果安装包里没找到 CoreADI")


def main():
    try:
        if good(gzip.decompress(OUT.read_bytes())):
            print("✅ CoreADI 已有，哈希正确")
            return
    except (OSError, EOFError, zlib.error):
        pass
    start, length = (int(const(k).replace("_", "")) for k in ("LIBRARY_OFFSET", "LIBRARY_LENGTH"))
    payload = subprocess.run(["curl", "-fsS", "--retry", "3", "-m", "300", "-r", f"{start}-{start + length - 1}", const("LIBRARY_URL")],
                             check=True, capture_output=True).stdout
    data = extract(payload)
    if not good(data):
        raise SystemExit("❌ CoreADI 哈希不对")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(gzip.compress(data, 9, mtime=0))
    print(f"✅ CoreADI {len(data)} 字节 → {OUT.stat().st_size} 字节")


if __name__ == "__main__":
    main()

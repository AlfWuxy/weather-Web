"""发布文件的内容摘要与版本标识。"""
import hashlib
import os
from typing import BinaryIO

# Windows 的 ctime 可能记录创建时间，恢复 mtime 后需要重读内容才能确认版本。
HAS_STAT_CHANGE_TIME = os.name == "posix"


def stream_sha256(stream: BinaryIO) -> str:
    """从当前位置读到末尾；调用方持有文件并负责检查版本和关闭。"""
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def file_revision(info: os.stat_result) -> tuple[int, ...]:
    """区分文件替换、原位写入和保留修改时间的发布；Windows 的 ctime 可能是创建时间。"""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

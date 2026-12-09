"""只增更正日志（``overlay/journal.jsonl``）的断电容错解析。

为什么不能直接用 ``open(path, "r", encoding="utf-8")``
------------------------------------------------------
日志是 ``json.dumps(record, ensure_ascii=False) + "\\n"`` 逐行追加的。
断电可能让最后一笔只写下一部分，于是文件尾可能出现：

1. 纯残段 —— 一个没有写完的 JSON（可能在 UTF-8 多字节字符中间被截断）。
   读成文本会抛 ``UnicodeDecodeError``，整个服务启动失败；按残段入账又会
   把一笔**未经确认**的半个记录当成更正。
2. 残段 + 完整记录 —— 旧版在下一次提交时没有先补换行，完整的新记录直接
   接在残段后面（``<fragment>{"seq": ...}\\n``），整行 JSON 解析失败，旧
   实现会把这笔**已有成功回执**的完整记录一起丢掉；这正是“下次启动读到
   旧值”的根因。

本模块按字节切行，对无法整行解析的行再扫描其中**完整**的 JSON 对象：

* 完整对象必须通过字段校验（kind/seq/block/bytes/sha256/file）；
* 只有从残段行里提取出来的对象才标记 ``embedded=True``，由 :mod:`calib.store`
  再核对覆盖块文件的实际 SHA-256。摘要不符、文件缺失或长度不对的，一律
  不入账（也不出现在网页日志里）；
* 纯残段（没有可提取的完整对象）不产生任何记录，因此不入账。

解析是只读的：恢复过程从不改写、截断或重写 journal。这样即使恢复过程中
再次断电，哪怕是在同一份卷上，下次启动仍能从原始日志里找回全部此前已
确认的更正；恢复可重复执行且结果幂等，也不需要第二份 64 MiB 表或大块临时
文件（恢复期间卷上新增实占为 0）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, NamedTuple

from .config import BLOCK_SIZE, TABLE_BLOCKS


class JournalEntry(NamedTuple):
    """一条可用的更正记录；``embedded`` 表示它从残段行中被提取。"""

    record: dict[str, Any]
    embedded: bool


def is_valid_record(obj: Any) -> bool:
    """字段级校验。残段截在半路时即使恰好仍是合法 JSON，也会因缺字段被拒。"""
    if not isinstance(obj, dict):
        return False
    if obj.get("kind", "correction") != "correction":
        return False
    try:
        seq = int(obj["seq"])
        block = int(obj["block"])
        size = int(obj.get("bytes", BLOCK_SIZE))
    except (KeyError, TypeError, ValueError):
        return False
    if seq < 0 or not (0 <= block < TABLE_BLOCKS):
        return False
    if size != BLOCK_SIZE:
        return False
    sha = obj.get("sha256")
    if not isinstance(sha, str) or len(sha) != 64:
        return False
    try:
        bytes.fromhex(sha)
    except ValueError:
        return False
    file = obj.get("file")
    return isinstance(file, str) and bool(file)


def _entry_from_object(obj: Any, embedded: bool) -> JournalEntry | None:
    if not is_valid_record(obj):
        return None
    return JournalEntry(obj, embedded)


def parse_line(line: bytes) -> list[JournalEntry]:
    """解析一行（不含换行符）。正常行零成本；残段行扫描完整 JSON 对象。"""
    if not line.strip():
        return []

    try:
        text = line.decode("utf-8")
        obj = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        obj = None
    if isinstance(obj, dict):
        entry = _entry_from_object(obj, embedded=False)
        return [entry] if entry else []

    # 残段行：从每个 '{' 起点尝试解码一个完整 JSON 值。残段自身的起点会因
    # JSON 不完整而失败；接在后面的完整记录会被找到。使用 errors="replace"
    # 是为了容忍残段里被截断的 UTF-8 字节（例如标签中一个汉字的前半个）。
    entries: list[JournalEntry] = []
    seen: set[tuple[int, int, str]] = set()
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        brace = line.find(b"{", pos)
        if brace < 0:
            break
        pos = brace + 1
        try:
            candidate, _end = decoder.raw_decode(
                line[brace:].decode("utf-8", errors="replace")
            )
        except (json.JSONDecodeError, ValueError):
            continue
        entry = _entry_from_object(candidate, embedded=True)
        if entry is None:
            continue
        key = (int(entry.record["seq"]), int(entry.record["block"]),
               str(entry.record["sha256"]))
        if key in seen:
            continue
        seen.add(key)
        entries.append(entry)
    return entries


def parse_journal_bytes(data: bytes) -> list[JournalEntry]:
    """按字节切行解析整份日志；任何坏行都不会抛出异常。"""
    entries: list[JournalEntry] = []
    for line in data.split(b"\n"):
        entries.extend(parse_line(line))
    return entries


def parse_journal_file(path: str | Path) -> list[JournalEntry]:
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError:
        return []
    return parse_journal_bytes(data)

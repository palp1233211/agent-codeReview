"""代码位置索引：「某类问题该从哪里开始读」，由人整理、随代码提交。

只给起点，不给结论——业务会变，agent 每次仍要读代码求证；索引对不上代码时以代码为准。
为什么不让 agent 自己往里写：答错一次，错的位置就会被固化，之后每次都从错的地方开始读。
新的位置由人确认后改 `code_locations.yaml`（走 git 评审）。

文件格式见 `code_locations.yaml` 顶部注释。加载时严格校验，格式错误直接报出来，
而不是等到某次提问时悄悄不生效。
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..path_safety import is_sensitive_path

logger = logging.getLogger(__name__)

DEFAULT_LOCATIONS_FILE = Path(__file__).with_name("code_locations.yaml")
LOCATIONS_ENV = "CODE_QA_LOCATIONS_FILE"
_DEFAULT_MATCH_LIMIT = 3

# 带项目前缀的相对路径，如 fbi/app/BLL/Foo.php
_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[\w.\-]+)+$")


class LocationIndexError(ValueError):
    """位置索引文件格式不对。"""


@dataclass(frozen=True)
class LocationStart:
    path: str
    why: str
    symbol: str = ""

    @property
    def project(self) -> str:
        return self.path.split("/", 1)[0]


@dataclass(frozen=True)
class LocationEntry:
    id: str
    title: str
    keywords: tuple[str, ...]
    starts: tuple[LocationStart, ...]
    check: tuple[str, ...] = ()
    verified: str = ""


class LocationIndex:
    def __init__(self, entries: tuple[LocationEntry, ...] = ()):
        self._entries = entries

    def __len__(self) -> int:
        return len(self._entries)

    def match(self, text: str, limit: int = _DEFAULT_MATCH_LIMIT) -> tuple[LocationEntry, ...]:
        """关键词命中越多越靠前；一个都没命中的主题不返回。"""
        haystack = text.lower()
        scored: list[tuple[int, int, LocationEntry]] = []
        for position, entry in enumerate(self._entries):
            score = sum(1 for kw in entry.keywords if kw.lower() in haystack)
            if score:
                scored.append((-score, position, entry))
        scored.sort(key=lambda item: (item[0], item[1]))
        return tuple(entry for _, _, entry in scored[:limit])

    def render(
        self, entries: tuple[LocationEntry, ...], *, available_projects: tuple[str, ...]
    ) -> str:
        """渲染成提示词片段；没有可用起点（没命中、或所在项目本次不开放）时返回空串。"""
        blocks: list[str] = []
        for entry in entries:
            starts = [s for s in entry.starts if s.project in available_projects]
            if not starts:
                continue
            lines = [f"- {entry.title}"]
            for start in starts:
                where = f"`{start.path}`" + (f" 的 `{start.symbol}`" if start.symbol else "")
                lines.append(f"  - 从这里开始读：{where}（{start.why}）")
            if entry.check:
                lines.append(f"  - 读的时候要核对：{'；'.join(entry.check)}")
            blocks.append("\n".join(lines))
        if not blocks:
            return ""
        header = (
            "## 已知的起点（人工整理的位置索引）\n\n"
            "只告诉你从哪里开始读，不是答案；结论必须读代码确认。"
            "如果这里的位置和代码对不上（文件或方法已改名/挪走），以代码为准，并在答案里说明。"
        )
        return header + "\n\n" + "\n".join(blocks)


# ---------- 加载与校验 ----------

def _fail(entry_id: str, field: str, detail: str) -> LocationIndexError:
    return LocationIndexError(f"位置索引 {entry_id!r} 的 {field} 不合规：{detail}")


def _text_list(entry_id: str, field: str, raw: Any, *, required: bool) -> tuple[str, ...]:
    if raw is None:
        raw = []
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise _fail(entry_id, field, "需要是非空字符串列表")
    if required and not raw:
        raise _fail(entry_id, field, "不能为空")
    return tuple(x.strip() for x in raw)


def _parse_start(entry_id: str, raw: Any) -> LocationStart:
    if not isinstance(raw, dict):
        raise _fail(entry_id, "starts", "每一项需要是 {path, why, symbol?}")
    path = str(raw.get("path") or "").strip()
    segments = path.split("/")
    if (
        not _PATH_RE.match(path)
        or any(s in ("", ".", "..") for s in segments)
        or is_sensitive_path(path)
    ):
        raise _fail(entry_id, "starts.path", f"需为带项目前缀的非敏感相对路径：{path[:80]!r}")
    why = str(raw.get("why") or "").strip()
    if not why:
        raise _fail(entry_id, "starts.why", "要写明为什么从这里开始")
    return LocationStart(path=path, why=why, symbol=str(raw.get("symbol") or "").strip())


def _parse_entry(raw: Any) -> LocationEntry:
    if not isinstance(raw, dict):
        raise LocationIndexError("位置索引的 entries 每一项需要是映射")
    entry_id = str(raw.get("id") or "").strip()
    if not entry_id:
        raise LocationIndexError("位置索引有一项缺少 id")
    starts_raw = raw.get("starts")
    if not isinstance(starts_raw, list) or not starts_raw:
        raise _fail(entry_id, "starts", "不能为空")
    return LocationEntry(
        id=entry_id,
        title=str(raw.get("title") or entry_id).strip(),
        keywords=_text_list(entry_id, "keywords", raw.get("keywords"), required=True),
        starts=tuple(_parse_start(entry_id, s) for s in starts_raw),
        check=_text_list(entry_id, "check", raw.get("check"), required=False),
        verified=str(raw.get("verified") or "").strip(),
    )


def parse_location_index(data: Any) -> LocationIndex:
    if data is None:  # 空文件
        return LocationIndex()
    entries_raw = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries_raw, list):
        raise LocationIndexError("位置索引需要有 entries 列表")
    entries = tuple(_parse_entry(raw) for raw in entries_raw)
    seen: set[str] = set()
    for entry in entries:
        if entry.id in seen:
            raise LocationIndexError(f"位置索引有重复的 id：{entry.id}")
        seen.add(entry.id)
    return LocationIndex(entries)


def load_location_index(path: str | os.PathLike[str]) -> LocationIndex:
    """读取并校验索引文件。文件不存在按"没有索引"处理（只记日志）；内容不合规抛 LocationIndexError。"""
    file = Path(path)
    if not file.is_file():
        logger.warning("代码位置索引文件不存在，按没有索引处理: %s", file)
        return LocationIndex()
    try:
        data = yaml.safe_load(file.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise LocationIndexError(f"位置索引不是合法的 YAML：{exc}") from exc
    return parse_location_index(data)


def location_index_from_env() -> LocationIndex:
    """按环境变量（默认随代码提交的文件）加载；坏了不能拖垮问答，记错误后按没有索引处理。"""
    path = os.environ.get(LOCATIONS_ENV, "").strip() or DEFAULT_LOCATIONS_FILE
    try:
        index = load_location_index(path)
    except LocationIndexError:
        logger.exception("代码位置索引加载失败，本次不使用索引: %s", path)
        return LocationIndex()
    logger.info("代码位置索引已加载 %d 条: %s", len(index), path)
    return index

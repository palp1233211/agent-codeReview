"""纯 Python 的文本搜索，给 Grep 工具用。

为什么不依赖 ripgrep：运行镜像里没有 `rg`，原先的 Grep 工具一调用就 FileNotFoundError，
模型搜不了代码，只好把大文件一段一段通读（答案又慢又浅）。纯 Python 实现没有外部依赖，
行为在本机、容器里一致，也方便在这里统一做安全过滤。

安全：和代码问答的读文件守卫同一套规则（`src/path_safety.py`）——隐藏文件、`config` 目录、
密钥/证书/`env.*` 环境文件/带 secret、password 字样的文件一律不搜；符号链接不跟随；`vendor`、
`node_modules`、`.git` 不进；命中的行里带凭据特征（`password=...`、连接串、密钥头）的内容会被替换掉。
否则按目录搜 `password` 就会把账号密码带进模型上下文（实测 `fbi/env.id` 就被原样搜出来过）。
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from ..path_safety import is_sensitive_path, looks_like_secret

_SKIP_DIRS = frozenset({"vendor", "node_modules", "__pycache__"})
_SKIP_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg", ".webp", ".bmp",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".zip", ".gz", ".tar", ".rar", ".7z", ".jar", ".phar",
    ".pdf", ".xls", ".xlsx", ".doc", ".docx", ".mp3", ".mp4", ".mov",
    ".map", ".log", ".lock", ".sql",
})
_MAX_FILE_BYTES = 2_000_000
_MAX_LINE_CHARS = 300
_BINARY_SNIFF_BYTES = 8192
_TRUNCATED = "\n…（结果已截断，请缩小搜索路径或换更具体的关键词）"
_NO_MATCH = "未找到匹配。"
_REDACTED = "（这一行像是账号/密钥配置，已隐藏）"


def _compile(pattern: str) -> re.Pattern[str]:
    """和 rg 一样把 pattern 当正则；不是合法正则时按普通文本找。"""
    try:
        return re.compile(pattern)
    except re.error:
        return re.compile(re.escape(pattern))


def _is_binary(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            return b"\0" in handle.read(_BINARY_SNIFF_BYTES)
    except OSError:
        return True


def _searchable(path: str, rel: str) -> bool:
    name = os.path.basename(path)
    if name.startswith(".") or os.path.splitext(name)[1].lower() in _SKIP_SUFFIXES:
        return False
    if is_sensitive_path(rel) or os.path.islink(path):
        return False
    try:
        return os.path.getsize(path) <= _MAX_FILE_BYTES and not _is_binary(path)
    except OSError:
        return False


def _iter_files(target: Path, root: Path):
    """按路径排序遍历 target 下的候选文件，并剪掉不该进的目录。"""
    if target.is_file():
        yield str(target)
        return
    for current, dirs, files in os.walk(target, followlinks=False):
        rel_dir = os.path.relpath(current, root)
        dirs[:] = sorted(
            d for d in dirs
            if d not in _SKIP_DIRS
            and not d.startswith(".")
            and not is_sensitive_path(os.path.join(rel_dir, d))
        )
        for name in sorted(files):
            yield os.path.join(current, name)


def python_grep(
    pattern: str,
    target: Path,
    root: Path,
    *,
    max_matches: int = 500,
    max_chars: int = 20_000,
    time_budget_seconds: float = 60.0,
) -> str:
    """在 target（文件或目录，须已确认在 root 内）里找 pattern，返回 `相对路径:行号:内容` 的多行文本。"""
    regex = _compile(pattern)
    deadline = time.monotonic() + time_budget_seconds
    lines: list[str] = []
    size = 0
    truncated = False

    for path in _iter_files(target, root):
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        if not _searchable(path, rel):
            continue
        if time.monotonic() > deadline:
            truncated = True
            break
        try:
            with open(path, encoding="utf-8", errors="ignore") as handle:
                for number, text in enumerate(handle, 1):
                    if not regex.search(text):
                        continue
                    shown = _REDACTED if looks_like_secret(text) else text.rstrip()[:_MAX_LINE_CHARS]
                    line = f"{rel}:{number}:{shown}"
                    if len(lines) >= max_matches or size + len(line) > max_chars:
                        truncated = True
                        break
                    lines.append(line)
                    size += len(line) + 1
        except OSError:
            continue
        if truncated:
            break

    if not lines:
        return _NO_MATCH
    return "\n".join(lines) + (_TRUNCATED if truncated else "")

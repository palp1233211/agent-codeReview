"""哪些路径、哪些内容不该让代码问答的 agent 读到，也不该出现在答案里。

单独成模块（放在 src 顶层），是因为 `code_qa`（守卫、来源校验）、`code_locations`（位置索引校验）
和运行时的 Grep 工具（`agents/py_grep`）都要用，放在任一边都会形成循环导入。
"""
from __future__ import annotations

import re

_SENSITIVE_DIRS = frozenset({".git", ".ssh", "config", "configs"})
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks")
_SENSITIVE_PREFIXES = (".env", "id_rsa", "id_ed25519")
_SENSITIVE_WORDS = ("secret", "credential", "password")


SECRET_PATTERNS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"[a-z][a-z0-9+.\-]*://[^\s:@/]+:[^\s@/]+@",                          # 带账号密码的连接串
        r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)\s*[:=]\s*['\"]?[^\s'\"]{4,}",
        r"AKIA[0-9A-Z]{16}",                                                   # AWS access key
        r"sk-[A-Za-z0-9]{20,}",                                                # OpenAI 风格密钥
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    )
)


def looks_like_secret(text: str) -> bool:
    """文本里是否带账号密码、密钥、连接串之类的凭据特征。"""
    return any(p.search(text) for p in SECRET_PATTERNS)


def _is_env_style_name(name: str) -> bool:
    """`env.id`、`prod.env`、`app.env.local`、`env_prod` 这类放环境变量/凭据的文件名。"""
    return (
        name == "env"
        or name.startswith(("env.", "env_"))
        or name.endswith(".env")
        or ".env." in name
    )


def is_sensitive_path(path: str) -> bool:
    """路径是否指向密钥/配置/版本库内部等不该让 agent 读的东西。"""
    segments = [s for s in path.replace("\\", "/").split("/") if s]
    if not segments:
        return False
    if any(s.lower() in _SENSITIVE_DIRS for s in segments[:-1]):
        return True
    name = segments[-1].lower()
    return (
        name in _SENSITIVE_DIRS
        or name.startswith(_SENSITIVE_PREFIXES)
        or _is_env_style_name(name)
        or name.endswith(_SENSITIVE_SUFFIXES)
        or any(word in name for word in _SENSITIVE_WORDS)
    )

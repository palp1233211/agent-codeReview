"""哪些路径不该让代码问答的 agent 读到、也不该出现在答案来源里。

单独成模块，是因为 `code_qa`（守卫、来源校验）和 `code_locations`（位置索引校验）都要用，
放在任一边都会形成循环导入。
"""
from __future__ import annotations

_SENSITIVE_DIRS = frozenset({".git", ".ssh", "config", "configs"})
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks")
_SENSITIVE_PREFIXES = (".env", "id_rsa", "id_ed25519")
_SENSITIVE_WORDS = ("secret", "credential", "password")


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
        or name.endswith(_SENSITIVE_SUFFIXES)
        or any(word in name for word in _SENSITIVE_WORDS)
    )

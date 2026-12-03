"""代码问答：知识库答不了、但读代码能确定的问题，现场读代码回答。

和 `gap_agent` 一脉相承——**agent 只返回结构化 JSON，Python 校验后才放行**：
来源必须是开放项目里的真实路径、答案里不能带凭据、可沉淀的知识块过同一套锚点/长度校验。
校验不过就老实说"没查出来"，不把没把握的东西当结论发给用户。

三道防线，缺一不可：
1. 工具只给 Read/Grep/Glob，且读文件前过 `make_read_guard`（不出仓库、不碰密钥文件）；
2. 提示词禁止输出凭据（建议，不可靠）；
3. 输出里命中凭据特征一律拦截（强制）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pymysql

from ..dify.intent import DifyEnvelope
from .code_locations import LocationIndex, location_index_from_env
from .docs_repo import DocsRepo
from .gap_agent import AgentOutputError, _extract_json, _validate_blocks, resolve_doc_path
from .path_safety import is_sensitive_path

logger = logging.getLogger(__name__)

DEFAULT_PROJECTS = ("fbi", "bi-common", "ard-api", "ard-etl")
_DEFAULT_MAX_TURNS = 40
_DEFAULT_TIMEOUT_SECONDS = 600
# 单次 Read 最多读多少行。运行时是无状态的，每一轮都把完整历史重发给模型：
# 一次读上千行，之后每一轮都要背着它，实测一个问题的上下文涨到 55 万字符、单轮 50 多秒。
_DEFAULT_MAX_READ_LINES = 400
# 上下文保护：整段对话每轮整体重发，累计输入超过模型窗口时上游直接 502
# "input exceeds the context window"。累计超过这个字符数就不再给工具、让模型基于已读内容收尾；
# 单个工具输出（Grep 命中很多、读大文件）也截断。默认值留足余量，可用环境变量调。
_DEFAULT_CONTEXT_CHARS = 300_000
_DEFAULT_TOOL_OUTPUT_CHARS = 20_000
_CONTEXT_OVERFLOW_MARKERS = (
    "exceeds the context window",
    "maximum context length",
    "context_length_exceeded",
)
_DEFAULT_BRANCH = "master"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_MAX_ANSWER_CHARS = 4000
_MAX_HISTORY_CHARS = 1500
_MAX_CLARIFY_QUESTIONS = 3
_MAX_CLARIFY_CHARS = 120
_MAX_LOG_CHARS = 200

_SOURCE_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[\w.\-]+)+(?::\d+(?:-\d+)?)?$")

_SECRET_PATTERNS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"[a-z][a-z0-9+.\-]*://[^\s:@/]+:[^\s@/]+@",                          # 带账号密码的连接串
        r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)\s*[:=]\s*['\"]?[^\s'\"]{4,}",
        r"AKIA[0-9A-Z]{16}",                                                   # AWS access key
        r"sk-[A-Za-z0-9]{20,}",                                                # OpenAI 风格密钥
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    )
)


class CodeAnswerError(ValueError):
    """agent 输出不合约定或未通过安全校验。消息会展示给用户，不得回显敏感内容。"""


@dataclass(frozen=True)
class CodeAnswer:
    found: bool
    answer: str = ""
    sources: tuple[str, ...] = ()
    reason: str = ""
    # 缺关键条件（国家、页面、角色……）时 agent 不猜，改为向提问的人追问；found=False 且非空时才有意义
    clarify: tuple[str, ...] = ()
    # 以下是可沉淀成知识草稿的部分，整体可选
    topic: str = ""
    title: str = ""
    aliases: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    blocks: str = ""
    summary: str = ""


# ---------- 敏感路径与读文件守卫 ----------

def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _inside(root: str, target: str) -> bool:
    try:
        return os.path.commonpath([root, target]) == root
    except ValueError:  # 不同盘符等
        return False


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _line_count(path: str) -> int | None:
    try:
        with open(path, encoding="utf-8", errors="ignore") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return None


def _read_cap_reason(root: str, raw: str, tool_input: dict[str, Any], cap: int) -> str | None:
    """Read 一次要读的行数超过上限就返回拒绝理由；读不了的文件、乱写的行号交给工具自己处理。"""
    path = raw if os.path.isabs(raw) else os.path.join(root, raw)
    total = _line_count(path)
    start = _as_int(tool_input.get("start_line")) if tool_input.get("start_line") else 1
    end = _as_int(tool_input.get("end_line")) if tool_input.get("end_line") else None
    if total is None or start is None or start < 1 or (tool_input.get("end_line") and end is None):
        return None
    last = min(end, total) if end else total
    requested = last - start + 1
    if requested <= cap:
        return None
    return (
        f"单次最多读 {cap} 行，这次要读约 {requested} 行（文件共 {total} 行）。"
        f"请先用 Grep 定位关键位置，再用 start_line/end_line 分段读取，每次不超过 {cap} 行。"
    )


def make_read_guard(
    repo_path: str, max_read_lines: int = _DEFAULT_MAX_READ_LINES
) -> Callable[..., Any]:
    """PreToolUse 钩子：Read/Grep/Glob 只能碰仓库内的非敏感路径；Read 单次行数有上限。

    路径用 realpath 展开后再比较，符号链接逃不出去。Grep 的 `pattern` 是正则不是路径，不检查。
    """
    root = os.path.realpath(repo_path)

    def _path_fields(tool: str, tool_input: dict[str, Any]) -> list[str]:
        keys = {"Read": ("file_path",), "Grep": ("path", "glob"), "Glob": ("pattern", "path")}
        return [str(tool_input[k]) for k in keys.get(tool, ()) if tool_input.get(k)]

    def _deny_reason(tool: str, tool_input: dict[str, Any]) -> str | None:
        for raw in _path_fields(tool, tool_input):
            if is_sensitive_path(raw):
                return f"禁止访问敏感路径: {raw}"
            if ".." in raw.replace("\\", "/").split("/"):
                return f"禁止访问仓库外路径: {raw}"
            if os.path.isabs(raw):
                resolved = os.path.realpath(raw)
                if not _inside(root, resolved):
                    return f"禁止访问仓库外路径: {raw}"
            elif "*" not in raw and "?" not in raw:
                resolved = os.path.realpath(os.path.join(root, raw))
                if not _inside(root, resolved):
                    return f"禁止访问仓库外路径: {raw}"
        if tool == "Read":
            raw = str(tool_input.get("file_path") or "")
            return _read_cap_reason(root, raw, tool_input, max_read_lines) if raw else None
        return None

    async def guard(input_data: dict[str, Any], tool_use_id: Any, context: Any) -> dict[str, Any]:
        tool = str(input_data.get("tool_name", ""))
        tool_input = input_data.get("tool_input") or {}
        reason = _deny_reason(tool, tool_input)
        _log_tool_call(tool, tool_input, denied=reason is not None)
        return _deny(reason) if reason else {}

    return guard


def describe_tool_call(tool: str, tool_input: dict[str, Any]) -> str:
    """工具调用的一行摘要：只含路径、行号区间、搜索词，不含文件内容。"""
    if tool == "Read":
        start, end = tool_input.get("start_line"), tool_input.get("end_line")
        span = f" {start or 1}-{end}" if (start or end) else ""
        text = f"{tool_input.get('file_path', '')}{span}"
    elif tool == "Grep":
        scope = tool_input.get("path") or tool_input.get("glob") or ""
        text = f"{tool_input.get('pattern', '')} @ {scope}" if scope else str(tool_input.get("pattern", ""))
    elif tool == "Glob":
        text = f"{tool_input.get('pattern', '')} @ {tool_input.get('path', '')}".rstrip(" @")
    else:
        text = ""
    return text[:_MAX_LOG_CHARS]


def _log_tool_call(tool: str, tool_input: dict[str, Any], *, denied: bool) -> None:
    """记下 agent 每一步读了什么，事后才能看出答案为什么浅、为什么没找到该看的文件。"""
    logger.info("代码问答工具调用%s: %s %s", "（拒绝）" if denied else "", tool, describe_tool_call(tool, tool_input))


def read_guard_hooks(repo_path: str) -> dict[str, list[Any]]:
    """按当前 provider 的钩子格式包装守卫：Claude SDK 要 HookMatcher，OpenAI 运行时要字典。"""
    guard = make_read_guard(
        repo_path,
        max_read_lines=int(os.environ.get("CODE_QA_MAX_READ_LINES", _DEFAULT_MAX_READ_LINES)),
    )
    provider = (os.getenv("AGENT_PROVIDER") or os.getenv("AGENT_SDK") or "claude").lower()
    if provider in {"claude", "claude_sdk", "anthropic"}:
        from claude_agent_sdk import HookMatcher

        return {"PreToolUse": [HookMatcher(matcher="Read|Grep|Glob", hooks=[guard])]}
    return {"PreToolUse": [{"matcher": "*", "hooks": [guard]}]}


# ---------- 输出校验 ----------

def _looks_like_secret(text: str) -> bool:
    return any(p.search(text) for p in _SECRET_PATTERNS)


def _validate_sources(sources: Any, allowed_projects: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(sources, (list, tuple)) or not sources:
        raise CodeAnswerError("答案没有给出代码来源，不能当作结论")

    checked: list[str] = []
    for raw in sources:
        source = str(raw).strip()
        path = source.split(":", 1)[0]
        segments = path.split("/")
        ok = (
            bool(_SOURCE_RE.match(source))
            and segments[0] in allowed_projects
            and not any(s in ("", ".", "..") for s in segments)
            and not is_sensitive_path(path)
        )
        if not ok:
            raise CodeAnswerError(f"来源不合规（需为开放项目内、带项目前缀的非敏感路径）：{source[:80]}")
        checked.append(source)
    return tuple(checked)


def _clean_clarify(raw: Any) -> tuple[str, ...]:
    """追问要发给用户：只留合格的几条（非空、不过长、不含凭据特征），最多 3 条；整体格式不对就当没有。"""
    if not isinstance(raw, (list, tuple)):
        return ()
    kept = [
        text
        for text in (str(item).strip() for item in raw if isinstance(item, str))
        if text and len(text) <= _MAX_CLARIFY_CHARS and not _looks_like_secret(text)
    ]
    return tuple(kept[:_MAX_CLARIFY_QUESTIONS])


def parse_code_answer(
    text: str, *, allowed_projects: tuple[str, ...] = DEFAULT_PROJECTS
) -> CodeAnswer:
    """从 agent 的最终输出里取出约定的 JSON 并校验；不合格抛 CodeAnswerError。"""
    try:
        payload = _extract_json(text)
    except AgentOutputError as exc:
        raise CodeAnswerError(str(exc)) from exc

    if not payload.get("found"):
        reason = str(payload.get("reason") or "").strip()
        return CodeAnswer(
            found=False,
            reason=reason or "agent 未说明原因",
            clarify=_clean_clarify(payload.get("clarify")),
        )

    answer = str(payload.get("answer") or "").strip()
    if not answer:
        raise CodeAnswerError("agent 声称查到了，但没有给出答案")
    if len(answer) > _MAX_ANSWER_CHARS:
        raise CodeAnswerError(f"答案过长（{len(answer)} 字符，上限 {_MAX_ANSWER_CHARS}）")
    if _looks_like_secret(answer):
        raise CodeAnswerError("答案疑似包含敏感信息（账号/密钥/连接串），已拦截")

    sources = _validate_sources(payload.get("sources"), allowed_projects)
    draft = payload.get("draft") if isinstance(payload.get("draft"), dict) else {}
    blocks = str(draft.get("blocks") or "").strip()
    if blocks:
        if _looks_like_secret(blocks):
            raise CodeAnswerError("知识块疑似包含敏感信息（账号/密钥/连接串），已拦截")
        try:
            _validate_blocks(blocks)
        except AgentOutputError as exc:
            raise CodeAnswerError(str(exc)) from exc

    return CodeAnswer(
        found=True,
        answer=answer,
        sources=sources,
        topic=str(draft.get("topic") or "").strip(),
        title=str(draft.get("title") or "").strip(),
        aliases=tuple(draft.get("aliases") or ()),
        keywords=tuple(draft.get("keywords") or ()),
        blocks=blocks,
        summary=str(draft.get("summary") or "").strip(),
    )


# ---------- 回复文案 ----------

_NOT_EXECUTED_NOTICE = "以上结论来自代码分析，没有实际执行 SQL；用于线上报表前请先小范围核对。"


def render_reply(answer: CodeAnswer, *, versions: tuple[str, ...], warning: str = "") -> str:
    if not answer.found and answer.clarify:
        asked = [f"{i}. {q}" for i, q in enumerate(answer.clarify, 1)]
        return "\n".join(
            ["这个问题还缺几个条件，补充后我才能查准：", *asked, "", "直接回复补充的内容就行，我会接着上面的问题继续查。"]
        )
    if not answer.found:
        return f"我没能从代码里确定这个问题的答案。\n原因：{answer.reason}"

    lines = [answer.answer, "", "---", "来源："]
    lines += [f"- `{s}`" for s in answer.sources]
    if versions:
        lines.append(f"代码版本：{'、'.join(versions)}")
    if warning:
        lines.append(f"⚠️ {warning}")
    lines.append(_NOT_EXECUTED_NOTICE)
    return "\n".join(lines)


def _git_dir(directory: str) -> str | None:
    """项目的 .git 目录；.git 是文件（工作树/子模块）时跟到它指向的目录。"""
    dot_git = os.path.join(directory, ".git")
    try:
        if os.path.isdir(dot_git):
            return dot_git
        if os.path.isfile(dot_git):
            with open(dot_git, encoding="utf-8") as fh:
                first = fh.readline().strip()
            if first.startswith("gitdir:"):
                target = first.split(":", 1)[1].strip()
                return target if os.path.isabs(target) else os.path.normpath(os.path.join(directory, target))
    except OSError:
        return None
    return None


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


_REF_PREFIX = "ref: "
_HEADS = "refs/heads/"


def git_branch(directory: str) -> str:
    """目录当前检出的分支名；不是 git 仓库、读不到或处于游离 HEAD 都返回空串。

    直接读 `.git/HEAD`，不调用 git 命令——运行镜像里没有 git，而且挂载进容器的仓库
    属主和容器用户不同，git 还会因为 dubious ownership 拒绝工作。
    """
    git_dir = _git_dir(directory)
    if git_dir is None:
        return ""
    head = _read_text(os.path.join(git_dir, "HEAD"))
    if head.startswith(_REF_PREFIX + _HEADS):
        return head[len(_REF_PREFIX + _HEADS):]
    return ""


def git_commit(directory: str) -> str:
    """当前提交的 7 位短哈希；读不到返回空串。先找松散 ref，再找 packed-refs。"""
    git_dir = _git_dir(directory)
    if git_dir is None:
        return ""
    head = _read_text(os.path.join(git_dir, "HEAD"))
    if not head.startswith(_REF_PREFIX):
        return head[:7] if re.fullmatch(r"[0-9a-f]{40}", head) else ""

    ref = head[len(_REF_PREFIX):]
    sha = _read_text(os.path.join(git_dir, *ref.split("/")))
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        sha = ""
        for line in _read_text(os.path.join(git_dir, "packed-refs")).splitlines():
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1] == ref and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
                sha = parts[0]
                break
    return sha[:7]


def code_versions(repo_path: str, projects: tuple[str, ...]) -> tuple[str, ...]:
    """各项目当前检出的 `项目@短哈希(分支)`，让提问的人知道答案对应哪版代码。读不到就略过。"""
    versions: list[str] = []
    for project in projects:
        directory = os.path.join(repo_path, project)
        branch = git_branch(directory)
        if not branch:
            continue
        commit = git_commit(directory)
        versions.append(f"{project}@{commit}({branch})" if commit else f"{project}({branch})")
    return tuple(versions)


# ---------- agent 调用 ----------

def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        return default
    return value if value > 0 else default


def is_context_overflow(exc: BaseException) -> bool:
    """模型报"输入超出上下文窗口"。沿 __cause__/__context__ 往里找，各家 SDK 的异常类型不统一。"""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        text = str(current).lower()
        if any(marker in text for marker in _CONTEXT_OVERFLOW_MARKERS):
            return True
        current = current.__cause__ or current.__context__
    return False


def _run_agent(prompt: str, *, repo_path: str, max_turns: int, timeout_seconds: int) -> str:
    """在代码库根目录跑一次只读 agent，返回最后一段助手输出。

    调用方是后台守护线程，线程里没有事件循环，asyncio.run 可以安全新建一个。
    """
    from .. import tools as _tools  # noqa: F401 - importing registers local tools
    from ..agents.runtime import RuntimeOptions, create_agent_runtime
    from ..prompts import load_agent_definition

    definition = load_agent_definition("code_qa")
    options = RuntimeOptions(
        allowed_tools=list(definition.tools),
        cwd=repo_path,
        max_turns=max_turns,
        hooks=read_guard_hooks(repo_path),
        max_context_chars=_env_positive_int("CODE_QA_CONTEXT_CHARS", _DEFAULT_CONTEXT_CHARS),
        max_tool_output_chars=_env_positive_int(
            "CODE_QA_TOOL_OUTPUT_CHARS", _DEFAULT_TOOL_OUTPUT_CHARS
        ),
    )
    runtime = create_agent_runtime()

    async def _collect() -> str:
        messages = await runtime.run(f"{definition.prompt}\n\n---\n\n{prompt}", options)
        for message in reversed(messages):
            if message.get("type") == "assistant":
                return "\n".join(message.get("content", []))
        return ""

    async def _bounded() -> str:
        try:
            return await asyncio.wait_for(_collect(), timeout=timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(f"代码问答超过 {timeout_seconds} 秒仍未完成") from exc

    return asyncio.run(_bounded())


class CodeQA:
    def __init__(
        self,
        *,
        repo_path: str,
        run_agent: Callable[[str], str] | None = None,
        allowed_projects: tuple[str, ...] = DEFAULT_PROJECTS,
        max_turns: int = _DEFAULT_MAX_TURNS,
        timeout_seconds: int = _DEFAULT_TIMEOUT_SECONDS,
        required_branch: str = _DEFAULT_BRANCH,
        branch_of: Callable[[str], str] = git_branch,
        allow_any_branch: bool = False,
        locations: LocationIndex | None = None,
    ):
        self._repo_path = repo_path
        self._locations = locations if locations is not None else LocationIndex()
        self._allow_any_branch = allow_any_branch
        self._allowed_projects = allowed_projects
        self._required_branch = required_branch
        self._branch_of = branch_of
        self._run_agent = run_agent or (
            lambda prompt: _run_agent(
                prompt, repo_path=repo_path, max_turns=max_turns, timeout_seconds=timeout_seconds
            )
        )

    @classmethod
    def from_env(cls) -> "CodeQA":
        raw = os.environ.get("CODE_QA_PROJECTS", "")
        projects = tuple(p.strip() for p in raw.split(",") if p.strip()) or DEFAULT_PROJECTS
        return cls(
            repo_path=os.environ["FBI_REPO_PATH"],
            allowed_projects=projects,
            max_turns=int(os.environ.get("CODE_QA_MAX_TURNS", _DEFAULT_MAX_TURNS)),
            timeout_seconds=int(os.environ.get("CODE_QA_TIMEOUT", _DEFAULT_TIMEOUT_SECONDS)),
            required_branch=os.environ.get("CODE_QA_BRANCH", "").strip() or _DEFAULT_BRANCH,
            allow_any_branch=os.environ.get("CODE_QA_ALLOW_ANY_BRANCH", "").strip().lower()
            in _TRUTHY,
            locations=location_index_from_env(),
        )

    def _present_projects(self) -> tuple[str, ...]:
        return tuple(
            p for p in self._allowed_projects if os.path.isdir(os.path.join(self._repo_path, p))
        )

    @property
    def required_branch(self) -> str:
        return self._required_branch

    @property
    def available_projects(self) -> tuple[str, ...]:
        """开放范围内、本机存在、且检出的正是要求分支（默认 master）的项目。

        答案要和线上口径一致，所以不在要求分支上的项目一律不让 agent 看，也不接受它的来源。
        本机开发可以用 `CODE_QA_ALLOW_ANY_BRANCH` 放开（此时回复会带上分支警告）；生产不要开。
        """
        present = self._present_projects()
        if self._allow_any_branch:
            return present
        return tuple(
            p for p in present
            if self._branch_of(os.path.join(self._repo_path, p)) == self._required_branch
        )

    def describe_root(self) -> str:
        """给日志用的根目录描述（含服务器路径，不要发给用户）。"""
        try:
            entries = sorted(os.listdir(self._repo_path))[:20]
        except OSError as exc:
            return f"代码根目录 {self._repo_path} 读取失败：{exc.__class__.__name__}"
        return f"代码根目录 {self._repo_path} 下有：{', '.join(entries) or '（空）'}"

    def describe_projects(self) -> tuple[str, ...]:
        """逐个说明每个开放项目当前的状态，排查「为什么没有可用项目」用。"""
        lines: list[str] = []
        for project in self._allowed_projects:
            directory = os.path.join(self._repo_path, project)
            if not os.path.isdir(directory):
                lines.append(f"{project}: 目录不存在")
                continue
            branch = self._branch_of(directory)
            if not branch:
                lines.append(f"{project}: 目录存在，但读不到分支（不是 git 仓库、.git 读不出 HEAD 或处于游离 HEAD）")
            elif branch == self._required_branch or self._allow_any_branch:
                lines.append(f"{project}: 分支 {branch}，可用")
            else:
                lines.append(f"{project}: 分支 {branch}，不在 {self._required_branch}")
        return tuple(lines)

    def off_branch_projects(self) -> tuple[str, ...]:
        """放开分支限制时，实际在回答里用到、但不在要求分支上的项目；没放开就恒为空。"""
        if not self._allow_any_branch:
            return ()
        return tuple(
            p for p in self.available_projects
            if self._branch_of(os.path.join(self._repo_path, p)) != self._required_branch
        )

    def versions(self) -> tuple[str, ...]:
        return code_versions(self._repo_path, self.available_projects)

    def ask(
        self,
        question: str,
        *,
        hint: str = "",
        history: tuple[tuple[str, str], ...] = (),
    ) -> CodeAnswer:
        """读代码回答一个问题。

        `history` 是该用户最近几轮的（问题, 答案），只用来听懂"那个/这个/它"指什么。

        agent 输出没过校验时返回 found=False（对用户诚实说没查出来）；
        agent 本身跑挂了（模型不可用等）则让异常冒出去，由调用方决定怎么告知。
        """
        question = question.strip()
        if not question:
            raise ValueError("问题不能为空")

        if not self.available_projects:
            logger.warning(
                "代码问答没有可用项目：%s；%s",
                self.describe_root(),
                "；".join(self.describe_projects()),
            )
            return CodeAnswer(found=False, reason=self._no_project_reason())

        raw = self._run_agent(self._build_prompt(question, hint, history))
        try:
            return parse_code_answer(raw, allowed_projects=self.available_projects)
        except CodeAnswerError as exc:
            logger.warning("代码问答输出未通过校验: question=%s reason=%s", question[:60], exc)
            return CodeAnswer(found=False, reason=f"查到的结果没通过校验：{exc}")

    def _no_project_reason(self) -> str:
        present = {
            p: self._branch_of(os.path.join(self._repo_path, p)) or "读不到分支"
            for p in self._present_projects()
        }
        if not present:
            return (
                f"没有找到可查阅的项目目录（找的是：{'、'.join(self._allowed_projects)}），"
                "请管理员检查 FBI_REPO_PATH 的挂载和 CODE_QA_PROJECTS。"
            )
        detail = "、".join(f"{p}（当前 {b}）" for p, b in present.items())
        return (
            f"只回答 {self._required_branch} 分支上的代码，但这些项目没在该分支上：{detail}。"
            "为避免答案和线上不一致，暂不回答。"
        )

    def _project_line(self, project: str) -> str:
        branch = self._branch_of(os.path.join(self._repo_path, project))
        if branch == self._required_branch:
            return f"- {project}"
        return f"- {project}（当前分支 {branch or '未知'}，不是 {self._required_branch}，答案里要说明）"

    def _build_prompt(
        self, question: str, hint: str, history: tuple[tuple[str, str], ...] = ()
    ) -> str:
        lines: list[str] = []
        if history:
            lines += [
                "## 之前的对话（只用来理解“这个/那个/它”指什么，结论仍须读代码确认，不能照抄之前的答案）",
                "",
            ]
            for old_question, old_answer in history:
                lines += [f"- 用户问：{old_question}", f"  回答摘要：{old_answer[:_MAX_HISTORY_CHARS]}"]
            lines.append("")
        lines += ["## 本次要回答的问题", "", f"用户提问：{question}"]
        if hint:
            lines.append(f"人工补充线索（涉及的项目/方法，优先按此定位）：{hint}")
        lines += [
            "",
            f"代码库根目录：{self._repo_path}（已是当前工作目录）",
            "",
            "本次允许查阅的项目：",
        ]
        lines += [self._project_line(p) for p in self.available_projects] or [
            "- （本机没有可查阅的项目）"
        ]
        hints = self._location_hints(question, hint, history)
        if hints:
            lines += ["", hints]
        return "\n".join(lines)

    def _location_hints(
        self, question: str, hint: str, history: tuple[tuple[str, str], ...]
    ) -> str:
        """按本次问题、人工线索和上一轮的问题匹配位置索引（追问常常不再重复主题词）。"""
        text = "\n".join([question, hint, *(old_question for old_question, _ in history[-1:])])
        return self._locations.render(
            self._locations.match(text), available_projects=self.available_projects
        )


# ---------- 沉淀成知识草稿 ----------

class CodeQADrafter:
    """把可复用的答案写成知识草稿（待人工 `/kb approve` 后才会推到 Dify）。

    写本地 markdown 不需要确认（git 可回滚）；推线上知识库永远需要确认，这里不碰。
    """

    def __init__(self, *, gap_store: Any, docs_repo: DocsRepo):
        self._gap_store = gap_store
        self._docs_repo = docs_repo

    def save(
        self,
        question: str,
        answer: CodeAnswer,
        *,
        user_id: str,
        chat_id: str,
        message_id: str,
    ) -> int | None:
        """返回草稿对应的队列编号；没有可沉淀的内容、重复投递或写入失败返回 None。

        草稿是锦上添花——任何失败都只记日志，绝不能挡住已经查到的答案发给用户。
        """
        if not (answer.found and answer.blocks):
            return None

        envelope = DifyEnvelope(
            content="",
            gap_query=question,
            raw_json=json.dumps({"intent": "code_question", "question": question}, ensure_ascii=False),
        )
        try:
            gap_id = self._gap_store.enqueue(
                user_id=user_id, chat_id=chat_id, message_id=message_id, envelope=envelope
            )
            if gap_id is None:
                logger.info("该消息已记录过，跳过知识草稿: message_id=%s", message_id)
                return None

            if not self._gap_store.try_claim(
                gap_id, from_status="pending", to_status="filling", operator_id="code_qa"
            ):
                logger.info("知识草稿行已被他处领走: gap_id=%s", gap_id)
                return None

            doc_path = resolve_doc_path(
                self._docs_repo,
                task_name="",
                query=question,
                topic=answer.topic,
                title=answer.title,
                aliases=answer.aliases,
                keywords=answer.keywords,
                fallback_topic=f"gap_{gap_id}",
            )
            sha = self._docs_repo.append_blocks(doc_path, answer.blocks)
            self._gap_store.mark_drafted(
                gap_id,
                doc_path=doc_path,
                draft_summary=answer.summary or question,
                content_sha256=sha,
            )
        except (pymysql.MySQLError, OSError, ValueError):
            logger.exception("保存知识草稿失败: message_id=%s", message_id)
            return None

        logger.info("代码问答已沉淀为知识草稿: gap_id=%s doc=%s", gap_id, doc_path)
        return gap_id

"""Fail closed when an MR report cites code outside its actual patch."""
import json
import os
import re

INCOMPLETE_MARK = '⚠️ 审查不完整：'


def _result_text(result):
    return '\n'.join(b['text'] for b in result['content'] if b.get('type') == 'text')


def _quotes_line(evidence, line):
    """证据用反引号包裹，行内本身也可能有反引号；接受单、双反引号两种写法。"""
    fence = len(evidence) - len(evidence.lstrip('`'))
    for width in range(1, fence + 1):
        if evidence.endswith('`' * width) and evidence[width:-width].strip() == line:
            return True
    return False


def _files_cut_off(full, visible):
    """返回 diff 没有完整出现在模型可见内容里的文件。"""
    seen = len(os.path.commonprefix([full, visible]))
    decoder = json.JSONDecoder()
    position = full.index('[', full.index('"diffs"')) + 1
    files = []
    while True:
        position = re.compile(r'[\s,]*').match(full, position).end()
        if full[position] == ']':
            return files
        item, position = decoder.raw_decode(full, position)
        if position > seen and item.get('diff'):
            files.append(item.get('newPath') or item['oldPath'])


class ReviewGuard:
    def __init__(self, target=None):
        self.target = target or {}
        self.binary_files = []
        self.missing_diff_files = []
        self.lines = None
        self.commented = False
        self.valid_comment = None
        self.unseen_files = []
        self._compared = False

    def note_truncation(self, full_result, visible_result):
        if self.lines is None:
            return
        cut = []
        if visible_result.get('truncated'):
            cut = _files_cut_off(_result_text(full_result), _result_text(visible_result))
        # 多次 compare 时，只要有一次完整看到就不算漏审
        self.unseen_files = [f for f in cut if f in self.unseen_files] if self._compared else cut
        self._compared = True

    def annotate(self, report):
        def names(paths):
            return '、'.join(f'`{path}`' for path in paths)

        if self.unseen_files:
            report += (f'\n\n> {INCOMPLETE_MARK}本次 diff 超出长度限制，以下文件未完整审查，'
                       f'上述结论和合并建议不覆盖它们，请人工复查：{names(self.unseen_files)}')
        if self.missing_diff_files:
            report += (f'\n\n> {INCOMPLETE_MARK}以下文件云效没有返回 diff 内容，'
                       f'请人工复查：{names(self.missing_diff_files)}')
        if self.binary_files:
            report += f'\n\n> 以下二进制文件未审查：{names(self.binary_files)}'
        return report

    def capture(self, result):
        self.lines = None
        try:
            payload = json.loads('\n'.join(b['text'] for b in result['content'] if b.get('type') == 'text'))
            diffs = payload['diffs']
            if not isinstance(diffs, list):
                return
            lines = {}
            for item in diffs:
                path = item.get('newPath') or item['oldPath']
                old_path = item.get('oldPath') or path
                if not item.get('diff'):
                    continue
                old = new = None
                for text in item['diff'].splitlines():
                    match = re.match(r'^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@', text)
                    if match:
                        old, new = map(int, match.groups())
                    elif old is not None:
                        if text.startswith('+'):
                            lines[(path, 'new', new)] = text[1:].strip()
                            new += 1
                        elif text.startswith('-'):
                            lines[(old_path, 'old', old)] = text[1:].strip()
                            old += 1
                        elif text.startswith(' '):
                            old += 1
                            new += 1
            self.lines = lines
            self.binary_files, self.missing_diff_files = [], []
            for item in diffs:
                if item.get('binary'):
                    self.binary_files.append(item.get('newPath') or item['oldPath'])
                elif not item.get('diff') and not item.get('renamedFile'):
                    self.missing_diff_files.append(item.get('newPath') or item['oldPath'])
        except (KeyError, TypeError, ValueError):
            return

    def validate(self, report):
        if self.lines is None:
            return '未取得可验证的 MR diff，禁止输出或发布审查结论。'
        if '## 🤖 AI 代码审查报告' not in report or '### 📊 审查结论' not in report:
            return '报告缺少规定的标题或审查结论。'
        # Each finding must have a machine-checkable exact changed-line quote.
        for block in re.split(r'(?m)^#### (?=\d+\.)', report)[1:]:
            heading = block.splitlines()[0]
            location = re.search(r'`([^`]+):(\d+)`', heading)
            evidence = re.search(r'(?m)^- 变更证据：(new|old) (`.*`)\s*$', block)
            if not location or not evidence:
                return '正式问题必须提供 文件:行号 和 变更证据：new/old `原始变更行`。'
            path, number = location.groups()
            side, quote = evidence.groups()
            line = self.lines.get((path, side, int(number)))
            if line is None or not _quotes_line(quote, line):
                return f'正式问题 {path}:{number} 未命中本次 diff 的对应变更行及原文。'
        # A report with counts but no finding blocks must not bypass validation.
        for severity in ('Critical', 'High', 'Medium', 'Low'):
            if re.search(rf'{severity}\s*[:：]?\s*[1-9]\d*', report) and '#### ' not in report:
                return '存在问题统计但缺少可验证的问题条目。'
        return None

    def before(self, name, args):
        if name.startswith('mcp__yunxiao__'):
            # 组织、仓库、MR 编号以本次任务为准，不信模型填的值（diff 里可能有诱导指令）
            args.update({key: value for key, value in self.target.items() if key in args})
        if name == 'mcp__yunxiao__compare':
            args['straight'] = 'false'
            args.pop('sourceType', None)
            args.pop('targetType', None)
        if name == 'mcp__yunxiao__create_change_request_comment':
            if self.commented:
                return '云效评论已实际发起，禁止重复发布。'
            error = self.validate(str(args.get('content') or ''))
            if error:
                return (
                    f'本地 ReviewGuard 已拦截：{error} '
                    '未向 Yunxiao 发起请求，不计入一次评论发布；'
                    '请修正文件、行号或变更证据后重新调用。'
                    '校验通过后，只允许向 Yunxiao 实际发布一次。'
                )
            self.commented = True
            args['content'] = self.annotate(str(args.get('content') or ''))
            self.valid_comment = args['content']
        return None

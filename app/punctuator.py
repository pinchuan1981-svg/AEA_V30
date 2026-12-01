from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from app.contracts import (
    ASCII_TECH_SHIELD_PATTERN,
    ATOMIC_RULE_PATTERNS,
    ATOMIC_RULE_REGISTRY,
    BRACKET_FORBIDDEN_PREFIX_CLASS,
    MICRO_SLICE_CONTEXT_RADIUS,
    SEPARATOR_LINE_PATTERN,
    SHIELD_TOKEN_END,
    SHIELD_TOKEN_PATTERN,
    SHIELD_TOKEN_PREFIX,
    SHIELD_TOKEN_START,
    STANDARD_BOOK_TITLE_PATTERN,
    STATIC_RULE_REPLACEMENTS,
    AtomicRuleId,
    AtomicRuleSpec,
    MicroSliceRecord,
    PunctuationResult,
    RuleCategory,
)

# 執行順序具有嚴格相依性：
# 1. C 類須早於 D 類，避免三個以上全形句號被 D-02 提前壓成單句號而非刪節號
# 2. A 與 E 類須早於 G 類，確保新轉出之全形標點周邊多餘半形空格能一併收尾
_RULE_EXECUTION_ORDER: Final[tuple[AtomicRuleId, ...]] = (
    AtomicRuleId.B_01,
    AtomicRuleId.B_02,
    AtomicRuleId.B_03,
    AtomicRuleId.C_01,
    AtomicRuleId.C_02,
    AtomicRuleId.C_03,
    AtomicRuleId.C_04,
    AtomicRuleId.A_01,
    AtomicRuleId.A_02,
    AtomicRuleId.A_03,
    AtomicRuleId.A_04,
    AtomicRuleId.A_05,
    AtomicRuleId.A_06,
    AtomicRuleId.D_01,
    AtomicRuleId.D_02,
    AtomicRuleId.D_03,
    AtomicRuleId.D_04,
    AtomicRuleId.D_05,
    AtomicRuleId.E_01,
    AtomicRuleId.E_02,
    AtomicRuleId.F_01,
    AtomicRuleId.F_02,
    AtomicRuleId.G_01,
    AtomicRuleId.G_02,
)

_FORBIDDEN_BRACKET_PREFIX_CHAR_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"[{BRACKET_FORBIDDEN_PREFIX_CLASS}]"
)
_HALFWIDTH_BRACKET_CHARS: Final[frozenset[str]] = frozenset({"(", ")", "[", "]"})
_BOOK_TITLE_OPEN: Final[str] = "\u300a"
_BOOK_TITLE_CLOSE: Final[str] = "\u300b"
_FULLWIDTH_PAREN_OPEN: Final[str] = "\uff08"
_FULLWIDTH_PAREN_CLOSE: Final[str] = "\uff09"
_FULLWIDTH_SQUARE_OPEN: Final[str] = "\uff3b"
_FULLWIDTH_SQUARE_CLOSE: Final[str] = "\uff3d"


@dataclass(frozen=True)
class ShieldedDocument:
    """完成獨立分隔行隔離與技術語法遮罩之不可變文本契約。"""

    masked_text: str
    token_map: Mapping[str, str]


@dataclass(frozen=True)
class _CorpusExecutionState:
    """單本書規則貫穿期間共用之唯讀語料狀態。"""

    token_map: Mapping[str, str]
    verified_book_titles: frozenset[str]


@dataclass(frozen=True)
class _PositionIndex:
    """用於將遮罩文本偏移量精準換算回原文行號與全域字元座標之索引。"""

    line_starts: tuple[int, ...]
    token_ends: tuple[int, ...]
    cumulative_deltas: tuple[int, ...]


@dataclass(frozen=True)
class _RuleCandidate:
    """通過邊界核驗之單筆標點替換候選項目。"""

    start: int
    end: int
    original_span: str
    corrected_span: str


@dataclass(frozen=True)
class _RulePassContext:
    """單次規則掃描共用之唯讀上下文，避免底層函式參數過長。"""

    working_text: str
    corpus_state: _CorpusExecutionState
    position_index: _PositionIndex


# ------------------------------------------------------------------------------
# 1. 前置隔離層：行級分隔線跳過與純 ASCII 技術語法遮罩
# ------------------------------------------------------------------------------


def _build_shield_token(sequence_number: int) -> str:
    """生成位於 Unicode 私用區之唯一技術語法佔位符。"""
    return (
        f"{SHIELD_TOKEN_START}{SHIELD_TOKEN_PREFIX}{sequence_number}{SHIELD_TOKEN_END}"
    )


def mask_protected_segments(source_text: str) -> ShieldedDocument:
    """逐行隔離獨立符號分隔行並遮罩純 ASCII 技術語法，嚴格保留所有換行邊界。"""
    if not source_text:
        return ShieldedDocument(masked_text="", token_map=MappingProxyType({}))

    token_map: dict[str, str] = {}
    masked_lines: list[str] = []

    def register_token(raw_segment: str) -> str:
        token = _build_shield_token(len(token_map))
        token_map[token] = raw_segment
        return token

    for raw_line in source_text.splitlines(keepends=True):
        has_newline = raw_line.endswith("\n")
        line_body = raw_line[:-1] if has_newline else raw_line
        suffix = "\n" if has_newline else ""

        if SEPARATOR_LINE_PATTERN.match(line_body):
            masked_lines.append(f"{register_token(line_body)}{suffix}")
            continue

        shielded_body = ASCII_TECH_SHIELD_PATTERN.sub(
            lambda match: register_token(match.group(0)),
            line_body,
        )
        masked_lines.append(f"{shielded_body}{suffix}")

    return ShieldedDocument(
        masked_text="".join(masked_lines),
        token_map=MappingProxyType(token_map),
    )


def restore_protected_segments(
    masked_text: str,
    token_map: Mapping[str, str],
) -> str:
    """將遮罩文本中之所有私用區佔位符無損還原為原始文字。"""
    if not token_map or SHIELD_TOKEN_START not in masked_text:
        return masked_text
    return SHIELD_TOKEN_PATTERN.sub(
        lambda match: token_map.get(match.group(0), match.group(0)),
        masked_text,
    )


# ------------------------------------------------------------------------------
# 2. 全書共現書名號客觀集合抽取 (Zero Guessing)
# ------------------------------------------------------------------------------


def extract_verified_book_titles(shielded_doc: ShieldedDocument) -> frozenset[str]:
    """掃描全書所有獨立單層標準書名號，建立客觀已確認書名集合。"""
    verified_titles: set[str] = set()
    text = shielded_doc.masked_text
    text_length = len(text)

    for match in STANDARD_BOOK_TITLE_PATTERN.finditer(text):
        start = match.start()
        end = match.end()
        # 排除緊貼外層書名號的雙重或巢狀書名號，避免未經確認的雙重書名號自我認證
        if start > 0 and text[start - 1] == _BOOK_TITLE_OPEN:
            continue
        if end < text_length and text[end] == _BOOK_TITLE_CLOSE:
            continue

        restored_title = restore_protected_segments(
            match.group(1),
            shielded_doc.token_map,
        )
        if restored_title:
            verified_titles.add(restored_title)

    return frozenset(verified_titles)


# ------------------------------------------------------------------------------
# 3. 座標索引與無污染微切片語境抽取 (extract_micro_slice)
# ------------------------------------------------------------------------------


def _build_position_index(
    working_text: str,
    token_map: Mapping[str, str],
) -> _PositionIndex:
    """建立行首偏移與遮罩長度差額累積索引，支援對數時間座標換算。"""
    line_starts: list[int] = [0]
    search_offset = 0
    while True:
        newline_pos = working_text.find("\n", search_offset)
        if newline_pos == -1:
            break
        line_starts.append(newline_pos + 1)
        search_offset = newline_pos + 1

    token_ends: list[int] = []
    cumulative_deltas: list[int] = []
    running_delta = 0

    if token_map and SHIELD_TOKEN_START in working_text:
        for match in SHIELD_TOKEN_PATTERN.finditer(working_text):
            token = match.group(0)
            original_segment = token_map.get(token, token)
            running_delta += len(original_segment) - len(token)
            token_ends.append(match.end())
            cumulative_deltas.append(running_delta)

    return _PositionIndex(
        line_starts=tuple(line_starts),
        token_ends=tuple(token_ends),
        cumulative_deltas=tuple(cumulative_deltas),
    )


def _locate_unshielded_position(
    masked_offset: int,
    position_index: _PositionIndex,
) -> tuple[int, int]:
    """將遮罩文本零基偏移換算為一基行號與還原後一基全域字元位置。"""
    line_number = bisect_right(position_index.line_starts, masked_offset)
    token_idx = bisect_right(position_index.token_ends, masked_offset)
    delta = position_index.cumulative_deltas[token_idx - 1] if token_idx > 0 else 0
    global_char_pos = masked_offset + delta + 1
    return line_number, global_char_pos


def _extract_unshielded_before(
    working_text: str,
    match_start: int,
    token_map: Mapping[str, str],
) -> str:
    """擷取修正點左側固定字數之已還原純淨語境，確保不殘留私用區佔位符。"""
    if match_start <= 0:
        return ""

    window_span = MICRO_SLICE_CONTEXT_RADIUS * 2
    while True:
        window_start = max(0, match_start - window_span)
        if window_start > 0:
            raw_slice = working_text[window_start:match_start]
            first_end = raw_slice.find(SHIELD_TOKEN_END)
            first_start = raw_slice.find(SHIELD_TOKEN_START)
            if first_end != -1 and (first_start == -1 or first_end < first_start):
                aligned_start = working_text.rfind(SHIELD_TOKEN_START, 0, window_start)
                if aligned_start != -1:
                    window_start = aligned_start

        restored = restore_protected_segments(
            working_text[window_start:match_start],
            token_map,
        )
        if window_start == 0 or len(restored) >= MICRO_SLICE_CONTEXT_RADIUS:
            return restored[-MICRO_SLICE_CONTEXT_RADIUS:]
        window_span *= 2


def _extract_unshielded_after(
    working_text: str,
    match_end: int,
    token_map: Mapping[str, str],
) -> str:
    """擷取修正點右側固定字數之已還原純淨語境，確保不殘留私用區佔位符。"""
    text_length = len(working_text)
    if match_end >= text_length:
        return ""

    window_span = MICRO_SLICE_CONTEXT_RADIUS * 2
    while True:
        window_end = min(text_length, match_end + window_span)
        if window_end < text_length:
            raw_slice = working_text[match_end:window_end]
            last_start = raw_slice.rfind(SHIELD_TOKEN_START)
            last_end = raw_slice.rfind(SHIELD_TOKEN_END)
            if last_start != -1 and last_start > last_end:
                aligned_end = working_text.find(SHIELD_TOKEN_END, window_end)
                if aligned_end != -1:
                    window_end = aligned_end + 1

        restored = restore_protected_segments(
            working_text[match_end:window_end],
            token_map,
        )
        if window_end == text_length or len(restored) >= MICRO_SLICE_CONTEXT_RADIUS:
            return restored[:MICRO_SLICE_CONTEXT_RADIUS]
        window_span *= 2


def extract_micro_slice(
    context: _RulePassContext,
    rule_spec: AtomicRuleSpec,
    candidate: _RuleCandidate,
) -> MicroSliceRecord:
    """依統一契約抽取單筆標點修正之行號、全域座標與前後語境微切片。"""
    token_map = context.corpus_state.token_map
    line_number, global_char_pos = _locate_unshielded_position(
        candidate.start,
        context.position_index,
    )
    before_context = _extract_unshielded_before(
        context.working_text,
        candidate.start,
        token_map,
    )
    after_context = _extract_unshielded_after(
        context.working_text,
        candidate.end,
        token_map,
    )
    original_span = restore_protected_segments(candidate.original_span, token_map)
    corrected_span = restore_protected_segments(candidate.corrected_span, token_map)

    return MicroSliceRecord(
        rule_id=rule_spec.rule_id,
        rule_category=rule_spec.category,
        line_number=line_number,
        global_char_pos=global_char_pos,
        before_context=before_context,
        original_span=original_span,
        corrected_span=corrected_span,
        after_context=after_context,
    )


# ------------------------------------------------------------------------------
# 4. 進階原子規則邊界驗證器 (E 類括號防巢狀/前置保護、F 類書名共現核驗)
# ------------------------------------------------------------------------------


def _extract_preceding_non_space_char(
    line_prefix: str,
    token_map: Mapping[str, str],
) -> str:
    """取得同列左括號前略過半形空白與製表符後之最後一個還原字元。"""
    restored_prefix = restore_protected_segments(line_prefix, token_map)
    trimmed = restored_prefix.rstrip(" \t")
    if not trimmed:
        return ""
    return trimmed[-1]


def _has_open_halfwidth_bracket(
    line_prefix: str,
    token_map: Mapping[str, str],
) -> bool:
    """檢查同列左括號之前是否存在尚未閉合之半形圓括號或方括號。"""
    restored_prefix = restore_protected_segments(line_prefix, token_map)
    paren_depth = 0
    square_depth = 0

    for char in restored_prefix:
        if char == "(":
            paren_depth += 1
        elif char == ")" and paren_depth > 0:
            paren_depth -= 1
        elif char == "[":
            square_depth += 1
        elif char == "]" and square_depth > 0:
            square_depth -= 1

    return paren_depth > 0 or square_depth > 0


def _resolve_bracket_replacement(
    rule_id: AtomicRuleId,
    match: re.Match[str],
    context: _RulePassContext,
) -> str | None:
    """核驗含漢字成對半形括號之前置排除與非巢狀條件，通過後回傳全形替換結果。"""
    token_map = context.corpus_state.token_map
    match_start = match.start()
    line_start = context.working_text.rfind("\n", 0, match_start) + 1
    line_prefix = context.working_text[line_start:match_start]

    # 還原前置遮罩並略過空白，防堵 func (參數) 與 v1.2.3(中文) 等技術語法繞過正則
    preceding_char = _extract_preceding_non_space_char(line_prefix, token_map)
    if preceding_char and _FORBIDDEN_BRACKET_PREFIX_CHAR_PATTERN.match(preceding_char):
        return None

    if _has_open_halfwidth_bracket(line_prefix, token_map):
        return None

    inner_text = match.group(1)
    restored_inner = restore_protected_segments(inner_text, token_map)
    if any(char in _HALFWIDTH_BRACKET_CHARS for char in restored_inner):
        return None

    if rule_id == AtomicRuleId.E_01:
        return f"{_FULLWIDTH_PAREN_OPEN}{inner_text}{_FULLWIDTH_PAREN_CLOSE}"
    return f"{_FULLWIDTH_SQUARE_OPEN}{inner_text}{_FULLWIDTH_SQUARE_CLOSE}"


def _resolve_book_title_replacement(
    rule_id: AtomicRuleId,
    match: re.Match[str],
    context: _RulePassContext,
) -> str | None:
    """核驗非標書名號之核心字串是否存在於全書已確認書名集合內。"""
    verified_titles = context.corpus_state.verified_book_titles
    if not verified_titles:
        return None

    if rule_id == AtomicRuleId.F_02:
        text = context.working_text
        if match.start() > 0 and text[match.start() - 1] == _BOOK_TITLE_OPEN:
            return None
        if match.end() < len(text) and text[match.end()] == _BOOK_TITLE_CLOSE:
            return None

    inner_text = match.group(1)
    restored_title = restore_protected_segments(
        inner_text,
        context.corpus_state.token_map,
    )
    if restored_title not in verified_titles:
        return None
    return f"{_BOOK_TITLE_OPEN}{inner_text}{_BOOK_TITLE_CLOSE}"


def _resolve_rule_replacement(
    rule_id: AtomicRuleId,
    match: re.Match[str],
    context: _RulePassContext,
) -> str | None:
    """依原子規則編號分派靜態替換或邊界核驗替換。"""
    static_target = STATIC_RULE_REPLACEMENTS.get(rule_id)
    if static_target is not None:
        return static_target

    if rule_id in {AtomicRuleId.E_01, AtomicRuleId.E_02}:
        return _resolve_bracket_replacement(rule_id, match, context)

    if rule_id in {AtomicRuleId.F_01, AtomicRuleId.F_02}:
        return _resolve_book_title_replacement(rule_id, match, context)

    return None


# ------------------------------------------------------------------------------
# 5. 單項原子規則執行器與全文組裝 (Pure Functions)
# ------------------------------------------------------------------------------


def _collect_rule_candidates(
    rule_id: AtomicRuleId,
    context: _RulePassContext,
) -> list[_RuleCandidate]:
    """對當前全文執行單一原子規則掃描並蒐集所有合法替換候選。"""
    pattern = ATOMIC_RULE_PATTERNS[rule_id]
    candidates: list[_RuleCandidate] = []

    for match in pattern.finditer(context.working_text):
        replacement = _resolve_rule_replacement(rule_id, match, context)
        if replacement is None:
            continue
        original_span = match.group(0)
        if replacement == original_span:
            continue
        candidates.append(
            _RuleCandidate(
                start=match.start(),
                end=match.end(),
                original_span=original_span,
                corrected_span=replacement,
            )
        )

    return candidates


def _apply_candidates_to_text(
    working_text: str,
    candidates: list[_RuleCandidate],
) -> str:
    """以線性時間單次切片重組完成所有候選區間之無重疊替換。"""
    segments: list[str] = []
    cursor = 0
    for candidate in candidates:
        segments.append(working_text[cursor : candidate.start])
        segments.append(candidate.corrected_span)
        cursor = candidate.end
    segments.append(working_text[cursor:])
    return "".join(segments)


def _execute_single_atomic_rule(
    working_text: str,
    rule_spec: AtomicRuleSpec,
    corpus_state: _CorpusExecutionState,
) -> tuple[str, list[MicroSliceRecord]]:
    """執行單一原子規則，同步產出更新後文本與本輪微切片紀錄清單。"""
    pattern = ATOMIC_RULE_PATTERNS[rule_spec.rule_id]
    if pattern.search(working_text) is None:
        return working_text, []

    position_index = _build_position_index(working_text, corpus_state.token_map)
    context = _RulePassContext(
        working_text=working_text,
        corpus_state=corpus_state,
        position_index=position_index,
    )
    candidates = _collect_rule_candidates(rule_spec.rule_id, context)
    if not candidates:
        return working_text, []

    slices = [
        extract_micro_slice(context, rule_spec, candidate) for candidate in candidates
    ]
    updated_text = _apply_candidates_to_text(working_text, candidates)
    return updated_text, slices


def _run_all_atomic_rules(
    masked_text: str,
    corpus_state: _CorpusExecutionState,
) -> tuple[str, dict[RuleCategory, int], list[MicroSliceRecord]]:
    """依序貫穿執行所有已啟用之二十四項原子規則並彙整七類計數與微切片。"""
    working_text = masked_text
    category_counts: dict[RuleCategory, int] = {
        category: 0 for category in RuleCategory
    }
    collected_slices: list[MicroSliceRecord] = []

    for rule_id in _RULE_EXECUTION_ORDER:
        rule_spec = ATOMIC_RULE_REGISTRY[rule_id]
        if not rule_spec.enabled:
            continue

        working_text, rule_slices = _execute_single_atomic_rule(
            working_text,
            rule_spec,
            corpus_state,
        )
        if rule_slices:
            category_counts[rule_spec.category] += len(rule_slices)
            collected_slices.extend(rule_slices)

    return working_text, category_counts, collected_slices


# ------------------------------------------------------------------------------
# 6. 高階純函式調度入口 (Single Level of Abstraction)
# ------------------------------------------------------------------------------


def apply_punctuation_rules(source_text: str) -> PunctuationResult:
    """高階入口：無切塊單次貫穿全文執行二十四項原子標點規則並產出不可變結果。"""
    if not source_text:
        empty_counts = MappingProxyType({category: 0 for category in RuleCategory})
        return PunctuationResult(
            corrected_text="",
            category_increments=empty_counts,
            micro_slices=(),
            total_corrections=0,
        )

    shielded_doc = mask_protected_segments(source_text)
    verified_book_titles = extract_verified_book_titles(shielded_doc)
    corpus_state = _CorpusExecutionState(
        token_map=shielded_doc.token_map,
        verified_book_titles=verified_book_titles,
    )
    processed_masked_text, category_counts, collected_slices = _run_all_atomic_rules(
        shielded_doc.masked_text,
        corpus_state,
    )
    corrected_text = restore_protected_segments(
        processed_masked_text,
        shielded_doc.token_map,
    )

    ordered_slices = tuple(
        sorted(
            collected_slices,
            key=lambda record: (record.line_number, record.global_char_pos),
        )
    )
    return PunctuationResult(
        corrected_text=corrected_text,
        category_increments=MappingProxyType(category_counts),
        micro_slices=ordered_slices,
        total_corrections=len(ordered_slices),
    )

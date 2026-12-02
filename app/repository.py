from __future__ import annotations

import os
import threading
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from app.contracts import (
    CATEGORY_STATS_FILENAME,
    COLD_DB_DIR,
    COLD_DB_DIR_ENV_VAR,
    COLD_SLICE_POOL_FILENAMES,
    COLD_STATS_SCHEMA_VERSION,
    CategoryStatItem,
    CategoryStatsResponse,
    ColdDatabaseError,
    ColdStatsDocument,
    MicroSliceExportItem,
    MicroSliceRecord,
    PunctuationResult,
    RuleCategory,
)

_TAIL_SCAN_CHUNK_BYTES: Final[int] = 4096
_JSON_INDENT_SPACES: Final[int] = 2


@dataclass(frozen=True)
class _PoolFileSnapshot:
    """串流匯出前於鎖內取得之分檔位元組長度快照契約。"""

    pool_path: Path
    snapshot_size: int


# ------------------------------------------------------------------------------
# 1. 冷資料庫儲存池路徑解析 (Fail-Fast)
# ------------------------------------------------------------------------------


def resolve_cold_db_dir(explicit_dir: Path | str | None = None) -> Path:
    """解析冷資料庫儲存池目錄，優先採顯式參數，其次為環境變數與預設值。"""
    if explicit_dir is not None:
        raw_value = str(explicit_dir).strip()
        if not raw_value:
            raise ColdDatabaseError("冷資料庫儲存池目錄路徑不可為空白。")
        return Path(raw_value)

    env_value = os.getenv(COLD_DB_DIR_ENV_VAR)
    if env_value is not None:
        normalized_env = env_value.strip()
        if not normalized_env:
            raise ColdDatabaseError(
                f"環境變數 '{COLD_DB_DIR_ENV_VAR}' 不可為空白。"
            )
        return Path(normalized_env)

    return COLD_DB_DIR


def _stats_file_path(cold_db_dir: Path) -> Path:
    """回傳七大類別累計統計主檔之完整本地路徑。"""
    return cold_db_dir / CATEGORY_STATS_FILENAME


def _slice_pool_file_path(cold_db_dir: Path, category: RuleCategory) -> Path:
    """依靜態分檔映射表回傳指定類別之 JSONL 微切片分檔路徑。"""
    return cold_db_dir / COLD_SLICE_POOL_FILENAMES[category]


# ------------------------------------------------------------------------------
# 2. 邊界校驗與序列化純函式 (Pure Functions)
# ------------------------------------------------------------------------------


def _extract_positive_increments(
    category_increments: Mapping[RuleCategory, int],
) -> tuple[tuple[RuleCategory, int], ...]:
    """核驗各類別增量皆為非負整數，並過濾出需要累加之正數增量項目。"""
    positive_items: list[tuple[RuleCategory, int]] = []
    for category, delta in category_increments.items():
        if delta < 0:
            raise ColdDatabaseError(
                f"統計類別 '{category.value}' 出現非法負數增量：{delta}"
            )
        if delta > 0:
            positive_items.append((category, delta))
    return tuple(positive_items)


def _serialize_micro_slice_line(record: MicroSliceRecord) -> str:
    """將單筆微切片紀錄驗證為公開匯出契約並序列化為 UTF-8 單行 JSONL。"""
    if record.line_number < 1 or record.global_char_pos < 1:
        raise ColdDatabaseError(
            "微切片座標必須為正整數："
            f"line={record.line_number}, pos={record.global_char_pos}"
        )

    try:
        export_item = MicroSliceExportItem(
            rule_id=record.rule_id,
            rule_category=record.rule_category,
            line_number=record.line_number,
            global_char_pos=record.global_char_pos,
            before_context=record.before_context,
            original_span=record.original_span,
            corrected_span=record.corrected_span,
            after_context=record.after_context,
        )
    except ValidationError as exc:
        raise ColdDatabaseError(
            f"微切片紀錄無法通過契約驗證：{exc}"
        ) from exc

    return f"{export_item.model_dump_json()}\n"


def _group_slice_payloads_by_category(
    micro_slices: Sequence[MicroSliceRecord],
) -> dict[RuleCategory, bytes]:
    """於記憶體中完成全數驗證與分組，轉為各分檔單次附加用 UTF-8 位元組區塊。"""
    grouped_lines: dict[RuleCategory, list[str]] = defaultdict(list)
    for record in micro_slices:
        serialized_line = _serialize_micro_slice_line(record)
        grouped_lines[record.rule_category].append(serialized_line)

    return {
        category: "".join(lines).encode("utf-8")
        for category, lines in grouped_lines.items()
    }


def _build_initial_stats_document() -> ColdStatsDocument:
    """建立七大法定統計類別皆歸零之初始統計文件契約。"""
    return ColdStatsDocument(
        schema_version=COLD_STATS_SCHEMA_VERSION,
        updated_at=datetime.now(UTC),
        counts={category: 0 for category in RuleCategory},
    )


def _apply_increments_to_stats(
    current_doc: ColdStatsDocument,
    positive_increments: Sequence[tuple[RuleCategory, int]],
) -> ColdStatsDocument:
    """回傳累加本次正數增量並更新時間戳後之新不可變統計文件。"""
    updated_counts = dict(current_doc.counts)
    for category, delta in positive_increments:
        updated_counts[category] = updated_counts[category] + delta

    return ColdStatsDocument(
        schema_version=COLD_STATS_SCHEMA_VERSION,
        updated_at=datetime.now(UTC),
        counts=updated_counts,
    )


def _build_category_stats_response(
    counts: Mapping[RuleCategory, int],
) -> CategoryStatsResponse:
    """依累計次數降冪、類別代碼升冪排序並組裝排行榜 API 回傳契約。"""
    ranked_rows = sorted(
        counts.items(),
        key=lambda item: (-item[1], item[0].value),
    )
    max_count = max((count for _, count in ranked_rows), default=0)
    total_corrections = sum(count for _, count in ranked_rows)
    items = [
        CategoryStatItem(
            rule_category=category,
            total_count=count,
            is_top_category=(max_count > 0 and count == max_count),
        )
        for category, count in ranked_rows
    ]
    return CategoryStatsResponse(
        total_corrections=total_corrections,
        categories=items,
    )


# ------------------------------------------------------------------------------
# 3. 冷資料庫儲存池底層檔案讀寫與完整性核驗 (I/O Primitives)
# ------------------------------------------------------------------------------


def _read_stats_document(stats_path: Path) -> ColdStatsDocument:
    """讀取並透過 Pydantic 契約驗證 category_stats.json，缺失或損毀即失敗。"""
    if not stats_path.is_file():
        raise ColdDatabaseError(
            f"冷資料庫統計檔不存在（{stats_path.name}），"
            "請先執行啟動初始化檢查。"
        )

    try:
        raw_content = stats_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ColdDatabaseError(
            f"讀取冷資料庫統計檔 '{stats_path.name}' 失敗：{exc}"
        ) from exc

    try:
        return ColdStatsDocument.model_validate_json(raw_content)
    except ValidationError as exc:
        raise ColdDatabaseError(
            f"冷資料庫統計檔 '{stats_path.name}' 格式損毀或欄位不合法：{exc}"
        ) from exc


def _write_stats_document_atomically(
    stats_path: Path,
    document: ColdStatsDocument,
) -> None:
    """以寫入暫存檔、強制刷盤再原子替換方式落盤統計檔，防止斷電產生半殘 JSON。"""
    staging_path = stats_path.parent / f".{stats_path.name}.tmp"
    serialized = f"{document.model_dump_json(indent=_JSON_INDENT_SPACES)}\n"

    try:
        with staging_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging_path, stats_path)
    except OSError as exc:
        staging_path.unlink(missing_ok=True)
        raise ColdDatabaseError(
            f"寫入冷資料庫統計檔 '{stats_path.name}' 失敗：{exc}"
        ) from exc


def _append_pool_payload(pool_path: Path, payload: bytes) -> None:
    """以單次附加寫入並刷盤方式將已驗證微切片位元組區塊寫入分檔尾端。"""
    try:
        with pool_path.open("ab") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise ColdDatabaseError(
            f"附加寫入微切片分檔 '{pool_path.name}' 失敗：{exc}"
        ) from exc


def _read_last_line_bytes(pool_path: Path) -> bytes | None:
    """從檔尾反向掃描取得最後一行原始位元組，確保大型分檔驗證僅佔 O(1) 記憶體。"""
    try:
        with pool_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            file_size = handle.tell()
            if file_size == 0:
                return None

            handle.seek(file_size - 1)
            if handle.read(1) != b"\n":
                raise ColdDatabaseError(
                    f"微切片分檔 '{pool_path.name}' 尾端缺少換行符號，"
                    "可能因強制中斷導致紀錄截斷。"
                )

            cursor = file_size - 1
            tail_chunks: list[bytes] = []
            while cursor > 0:
                read_size = min(_TAIL_SCAN_CHUNK_BYTES, cursor)
                cursor -= read_size
                handle.seek(cursor)
                chunk = handle.read(read_size)
                newline_pos = chunk.rfind(b"\n")
                if newline_pos != -1:
                    tail_chunks.append(chunk[newline_pos + 1 :])
                    break
                tail_chunks.append(chunk)
    except ColdDatabaseError:
        raise
    except OSError as exc:
        raise ColdDatabaseError(
            f"核驗微切片分檔 '{pool_path.name}' 尾行失敗：{exc}"
        ) from exc

    tail_chunks.reverse()
    return b"".join(tail_chunks)


def _verify_pool_tail_integrity(
    pool_path: Path,
    expected_category: RuleCategory,
) -> None:
    """確認既有微切片分檔尾行完整、可解析為合法契約且類別歸屬正確。"""
    last_line_bytes = _read_last_line_bytes(pool_path)
    if last_line_bytes is None:
        return

    try:
        decoded_line = last_line_bytes.decode("utf-8")
        parsed_item = MicroSliceExportItem.model_validate_json(decoded_line)
    except (UnicodeDecodeError, ValidationError) as exc:
        raise ColdDatabaseError(
            f"微切片分檔 '{pool_path.name}' 尾行資料損毀：{exc}"
        ) from exc

    if parsed_item.rule_category != expected_category:
        raise ColdDatabaseError(
            f"微切片分檔 '{pool_path.name}' 尾行類別不符："
            f"預期 {expected_category.value}，實際 {parsed_item.rule_category.value}"
        )


def _stream_pool_snapshots(
    snapshots: tuple[_PoolFileSnapshot, ...],
) -> Iterator[str]:
    """依位元組快照上限逐行串流輸出原始 UTF-8 JSONL，零反序列化且避免長鎖。"""
    for snapshot in snapshots:
        bytes_remaining = snapshot.snapshot_size
        try:
            with snapshot.pool_path.open("rb") as handle:
                while bytes_remaining > 0:
                    raw_line = handle.readline(bytes_remaining)
                    if not raw_line:
                        break
                    bytes_remaining -= len(raw_line)
                    yield raw_line.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ColdDatabaseError(
                f"串流讀取微切片分檔 '{snapshot.pool_path.name}' 失敗：{exc}"
            ) from exc


# ------------------------------------------------------------------------------
# 4. 本地冷資料庫儲存池倉儲 (Strict CQS, Thread-Safe & Dependency Inversion)
# ------------------------------------------------------------------------------


class ColdDatabaseRepository:
    """封裝單機冷資料庫儲存池之初始化核驗、原子累加、排行查詢與串流匯出。"""

    def __init__(self, cold_db_dir: Path | str | None = None) -> None:
        self._cold_db_dir: Path = resolve_cold_db_dir(cold_db_dir)
        self._lock: threading.Lock = threading.Lock()

    @property
    def cold_db_dir(self) -> Path:
        """唯讀查詢目前冷資料庫儲存池根目錄路徑。"""
        return self._cold_db_dir

    def verify_cold_db_ready(self) -> None:
        """啟動檢查：自動建立儲存池與初始統計檔，並核驗既有統計檔與分檔尾行。"""
        with self._lock:
            if self._cold_db_dir.exists() and not self._cold_db_dir.is_dir():
                raise ColdDatabaseError(
                    f"冷資料庫儲存池路徑非有效目錄：{self._cold_db_dir}"
                )

            try:
                self._cold_db_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ColdDatabaseError(
                    f"無法建立冷資料庫儲存池目錄 '{self._cold_db_dir}'：{exc}"
                ) from exc

            stats_path = _stats_file_path(self._cold_db_dir)
            if not stats_path.exists():
                _write_stats_document_atomically(
                    stats_path,
                    _build_initial_stats_document(),
                )
            else:
                _read_stats_document(stats_path)

            for category in RuleCategory:
                pool_path = _slice_pool_file_path(self._cold_db_dir, category)
                if pool_path.exists():
                    if not pool_path.is_file():
                        raise ColdDatabaseError(
                            f"微切片分檔路徑非實體檔案：{pool_path}"
                        )
                    _verify_pool_tail_integrity(pool_path, category)

    def persist_correction_batch(
        self,
        punctuation_result: PunctuationResult,
    ) -> None:
        """純指令：先附加七大類微切片分檔，確認成功後再原子更新統計主檔。"""
        positive_increments = _extract_positive_increments(
            punctuation_result.category_increments
        )
        grouped_payloads = _group_slice_payloads_by_category(
            punctuation_result.micro_slices
        )
        if not positive_increments and not grouped_payloads:
            return

        stats_path = _stats_file_path(self._cold_db_dir)
        with self._lock:
            # 先校驗統計主檔合法性，避免主檔已損毀卻仍繼續附加微切片分檔
            current_stats = _read_stats_document(stats_path)
            updated_stats = (
                _apply_increments_to_stats(current_stats, positive_increments)
                if positive_increments
                else None
            )

            # 嚴守「先附加 .jsonl 分檔、最後原子替換 category_stats.json」順序
            for category, payload in grouped_payloads.items():
                pool_path = _slice_pool_file_path(self._cold_db_dir, category)
                _append_pool_payload(pool_path, payload)

            if updated_stats is not None:
                _write_stats_document_atomically(stats_path, updated_stats)

    def fetch_category_ranking(self) -> CategoryStatsResponse:
        """純查詢：讀取累計統計檔並依修正次數降冪回傳七大類別即時排行榜。"""
        stats_path = _stats_file_path(self._cold_db_dir)
        with self._lock:
            stats_doc = _read_stats_document(stats_path)
        return _build_category_stats_response(stats_doc.counts)

    def iter_micro_slices_jsonl(
        self,
        category: RuleCategory | None = None,
    ) -> Iterator[str]:
        """純查詢生成器：先於鎖內取得分檔大小快照，再零解析串流輸出標準 JSONL。"""
        target_categories: tuple[RuleCategory, ...] = (
            (category,) if category is not None else tuple(RuleCategory)
        )
        snapshots: list[_PoolFileSnapshot] = []

        with self._lock:
            for target_category in target_categories:
                pool_path = _slice_pool_file_path(
                    self._cold_db_dir,
                    target_category,
                )
                if not pool_path.exists():
                    continue
                if not pool_path.is_file():
                    raise ColdDatabaseError(
                        f"微切片分檔路徑非實體檔案：{pool_path}"
                    )
                try:
                    file_size = pool_path.stat().st_size
                except OSError as exc:
                    raise ColdDatabaseError(
                        f"無法讀取微切片分檔狀態 '{pool_path.name}'：{exc}"
                    ) from exc
                if file_size > 0:
                    snapshots.append(
                        _PoolFileSnapshot(
                            pool_path=pool_path,
                            snapshot_size=file_size,
                        )
                    )

        return _stream_pool_snapshots(tuple(snapshots))

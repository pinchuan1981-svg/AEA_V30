from __future__ import annotations

import os
from collections.abc import Iterator, Mapping, Sequence
from typing import Final

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from app.contracts import (
    DATABASE_URL_ENV_VAR,
    DEFAULT_DATABASE_URL,
    JSONL_EXPORT_BATCH_SIZE,
    AtomicRuleId,
    CategoryStatItem,
    CategoryStatsResponse,
    DatabaseOperationError,
    MicroSliceExportItem,
    MicroSliceRecord,
    PunctuationResult,
    RuleCategory,
)

_BULK_INSERT_BATCH_SIZE: Final[int] = 1000

# ------------------------------------------------------------------------------
# 1. PostgreSQL 雙表 SQLAlchemy Core 靜態映射定義
# ------------------------------------------------------------------------------

METADATA: Final[MetaData] = MetaData()

RULE_CATEGORY_STATS_TABLE: Final[Table] = Table(
    "rule_category_stats",
    METADATA,
    Column("rule_category", String(64), primary_key=True),
    Column("total_count", BigInteger, nullable=False, server_default="0"),
    Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    ),
    CheckConstraint(
        "total_count >= 0",
        name="ck_rule_category_stats_non_negative",
    ),
)

CORRECTION_MICRO_SLICES_TABLE: Final[Table] = Table(
    "correction_micro_slices",
    METADATA,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("rule_id", String(16), nullable=False),
    Column(
        "rule_category",
        String(64),
        ForeignKey(
            "rule_category_stats.rule_category",
            name="fk_micro_slices_rule_category",
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        nullable=False,
    ),
    Column("line_number", Integer, nullable=False),
    Column("global_char_pos", Integer, nullable=False),
    Column("before_context", Text, nullable=False),
    Column("original_span", Text, nullable=False),
    Column("corrected_span", Text, nullable=False),
    Column("after_context", Text, nullable=False),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    ),
    CheckConstraint("line_number >= 1", name="ck_micro_slices_line_positive"),
    CheckConstraint("global_char_pos >= 1", name="ck_micro_slices_pos_positive"),
    Index("idx_micro_slices_category_id", "rule_category", "id"),
)


# ------------------------------------------------------------------------------
# 2. 連線組態解析與引擎工廠 (Fail-Fast)
# ------------------------------------------------------------------------------


def resolve_database_url(explicit_url: str | None = None) -> str:
    """解析本地 PostgreSQL 連線字串，優先採顯式參數，其次讀取環境變數與預設值。"""
    candidate = (
        explicit_url
        if explicit_url is not None
        else os.getenv(DATABASE_URL_ENV_VAR, DEFAULT_DATABASE_URL)
    )
    normalized = candidate.strip()
    if not normalized:
        raise DatabaseOperationError("PostgreSQL 連線字串不可為空白。")
    return normalized


def create_database_engine(database_url: str | None = None) -> Engine:
    """建立具備連線存活偵測之本地 SQLAlchemy 2.0 資料庫引擎。"""
    resolved_url = resolve_database_url(database_url)
    try:
        return create_engine(resolved_url, pool_pre_ping=True)
    except SQLAlchemyError as exc:
        raise DatabaseOperationError(f"無法建立資料庫引擎：{exc}") from exc


# ------------------------------------------------------------------------------
# 3. 邊界校驗與資料列序列化輔助函式 (Pure Functions)
# ------------------------------------------------------------------------------


def _extract_positive_increments(
    category_increments: Mapping[RuleCategory, int],
) -> tuple[tuple[RuleCategory, int], ...]:
    """核驗各類別增量皆為非負整數，並過濾出需要更新之正數增量項目。"""
    positive_items: list[tuple[RuleCategory, int]] = []
    for category, delta in category_increments.items():
        if delta < 0:
            raise DatabaseOperationError(
                f"統計類別 '{category.value}' 出現非法負數增量：{delta}"
            )
        if delta > 0:
            positive_items.append((category, delta))
    return tuple(positive_items)


def _serialize_micro_slice_row(
    record: MicroSliceRecord,
) -> dict[str, str | int]:
    """將不可變微切片契約轉換為資料庫批量寫入列字典。"""
    if record.line_number < 1 or record.global_char_pos < 1:
        raise DatabaseOperationError(
            "微切片座標必須為正整數："
            f"line={record.line_number}, pos={record.global_char_pos}"
        )
    return {
        "rule_id": record.rule_id.value,
        "rule_category": record.rule_category.value,
        "line_number": record.line_number,
        "global_char_pos": record.global_char_pos,
        "before_context": record.before_context,
        "original_span": record.original_span,
        "corrected_span": record.corrected_span,
        "after_context": record.after_context,
    }


def _parse_category_stat_row(
    raw_category: object,
    raw_count: object,
) -> tuple[RuleCategory, int]:
    """將資料庫統計查詢列轉回強型別類別與非負計數。"""
    try:
        category = RuleCategory(str(raw_category))
        total_count = int(str(raw_count))
    except ValueError as exc:
        raise DatabaseOperationError(
            f"統計資料表包含非法紀錄：category={raw_category!r}, count={raw_count!r}"
        ) from exc
    if total_count < 0:
        raise DatabaseOperationError(
            f"統計資料表出現非法負值計數："
            f"category={category.value}, count={total_count}"
        )
    return category, total_count


def _build_category_stats_response(
    ranked_rows: Sequence[tuple[RuleCategory, int]],
) -> CategoryStatsResponse:
    """依排序後之統計列組裝 API 回傳契約，並標記累計最高之類別。"""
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


def _serialize_export_row_to_jsonl(
    raw_row: tuple[object, ...],
) -> str:
    """將單筆查詢結果驗證為標準匯出契約並序列化為無跳脫 UTF-8 JSONL 行。"""
    (
        raw_rule_id,
        raw_category,
        raw_line_number,
        raw_global_char_pos,
        raw_before_context,
        raw_original_span,
        raw_corrected_span,
        raw_after_context,
    ) = raw_row

    try:
        export_item = MicroSliceExportItem(
            rule_id=AtomicRuleId(str(raw_rule_id)),
            rule_category=RuleCategory(str(raw_category)),
            line_number=int(str(raw_line_number)),
            global_char_pos=int(str(raw_global_char_pos)),
            before_context=str(raw_before_context),
            original_span=str(raw_original_span),
            corrected_span=str(raw_corrected_span),
            after_context=str(raw_after_context),
        )
    except ValueError as exc:
        raise DatabaseOperationError(
            f"微切片紀錄格式異常，無法匯出 JSONL：{exc}"
        ) from exc

    return f"{export_item.model_dump_json()}\n"


# ------------------------------------------------------------------------------
# 4. 單一交易內原子寫入步驟 (Private Commands)
# ------------------------------------------------------------------------------


def _apply_category_increments(
    connection: Connection,
    positive_increments: Sequence[tuple[RuleCategory, int]],
) -> None:
    """對七大統計類別表執行資料庫端原子累加，若缺少預建列則立即失敗。"""
    for category, delta in positive_increments:
        statement = (
            update(RULE_CATEGORY_STATS_TABLE)
            .where(RULE_CATEGORY_STATS_TABLE.c.rule_category == category.value)
            .values(
                total_count=RULE_CATEGORY_STATS_TABLE.c.total_count + delta,
                updated_at=func.now(),
            )
        )
        cursor_result = connection.execute(statement)
        if cursor_result.rowcount != 1:
            raise DatabaseOperationError(
                f"統計類別 '{category.value}' 未初始化，請先執行 schema.sql。"
            )


def _bulk_insert_micro_slices(
    connection: Connection,
    micro_slices: Sequence[MicroSliceRecord],
) -> None:
    """將本批次微切片依固定批次上限分批批量寫入，避免巨型單書超出參數上限。"""
    serialized_rows = [_serialize_micro_slice_row(record) for record in micro_slices]
    insert_statement = insert(CORRECTION_MICRO_SLICES_TABLE)

    for offset in range(0, len(serialized_rows), _BULK_INSERT_BATCH_SIZE):
        batch = serialized_rows[offset : offset + _BULK_INSERT_BATCH_SIZE]
        connection.execute(insert_statement, batch)


# ------------------------------------------------------------------------------
# 5. PostgreSQL 雙表存取倉儲 (Strict CQS & Dependency Inversion)
# ------------------------------------------------------------------------------


class CorrectionRepository:
    """封裝 PostgreSQL 極簡雙表之原子寫入、排行查詢與 JSONL 串流匯出。"""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def verify_database_ready(self) -> None:
        """唯讀健康檢查：確認連線正常且七大法定統計類別皆已完成初始化。"""
        statement = select(RULE_CATEGORY_STATS_TABLE.c.rule_category)
        try:
            with self._engine.connect() as connection:
                existing_keys = {str(row[0]) for row in connection.execute(statement)}
        except SQLAlchemyError as exc:
            raise DatabaseOperationError(
                f"無法連線至 PostgreSQL 或尚未建立資料表：{exc}"
            ) from exc

        expected_keys = {category.value for category in RuleCategory}
        missing_keys = sorted(expected_keys - existing_keys)
        if missing_keys:
            missing_summary = ", ".join(missing_keys)
            raise DatabaseOperationError(
                f"rule_category_stats 缺少初始化類別（{missing_summary}），"
                "請先執行 schema.sql。"
            )

    def persist_correction_batch(self, punctuation_result: PunctuationResult) -> None:
        """純指令：於單一原子交易內同步累加七類計數並批量寫入所有微切片。"""
        positive_increments = _extract_positive_increments(
            punctuation_result.category_increments
        )
        micro_slices = punctuation_result.micro_slices
        if not positive_increments and not micro_slices:
            return

        try:
            with self._engine.begin() as connection:
                if positive_increments:
                    _apply_category_increments(connection, positive_increments)
                if micro_slices:
                    _bulk_insert_micro_slices(connection, micro_slices)
        except DatabaseOperationError:
            raise
        except SQLAlchemyError as exc:
            raise DatabaseOperationError(
                f"寫入修正統計與微切片紀錄失敗：{exc}"
            ) from exc

    def fetch_category_ranking(self) -> CategoryStatsResponse:
        """純查詢：依累計修正次數降冪回傳七大統計類別即時排行榜。"""
        statement = select(
            RULE_CATEGORY_STATS_TABLE.c.rule_category,
            RULE_CATEGORY_STATS_TABLE.c.total_count,
        ).order_by(
            RULE_CATEGORY_STATS_TABLE.c.total_count.desc(),
            RULE_CATEGORY_STATS_TABLE.c.rule_category.asc(),
        )

        try:
            with self._engine.connect() as connection:
                raw_rows = connection.execute(statement).all()
        except SQLAlchemyError as exc:
            raise DatabaseOperationError(f"查詢七大統計類別排行榜失敗：{exc}") from exc

        ranked_rows = [
            _parse_category_stat_row(raw_category, raw_count)
            for raw_category, raw_count in raw_rows
        ]
        return _build_category_stats_response(ranked_rows)

    def iter_micro_slices_jsonl(
        self,
        category: RuleCategory | None = None,
    ) -> Iterator[str]:
        """純查詢生成器：以伺服器端分批游標串流輸出標準 UTF-8 JSONL 微切片。"""
        columns = CORRECTION_MICRO_SLICES_TABLE.c
        statement = select(
            columns.rule_id,
            columns.rule_category,
            columns.line_number,
            columns.global_char_pos,
            columns.before_context,
            columns.original_span,
            columns.corrected_span,
            columns.after_context,
        ).order_by(columns.id.asc())

        if category is not None:
            statement = statement.where(columns.rule_category == category.value)

        try:
            with self._engine.connect() as connection:
                stream_connection = connection.execution_options(
                    stream_results=True,
                    yield_per=JSONL_EXPORT_BATCH_SIZE,
                )
                result_proxy = stream_connection.execute(statement)
                for row in result_proxy:
                    yield _serialize_export_row_to_jsonl(tuple(row))
        except DatabaseOperationError:
            raise
        except SQLAlchemyError as exc:
            raise DatabaseOperationError(f"串流匯出微切片 JSONL 失敗：{exc}") from exc

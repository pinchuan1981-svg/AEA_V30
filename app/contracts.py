from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

# ------------------------------------------------------------------------------
# 1. 系統常數、本地路徑與環境組態
# ------------------------------------------------------------------------------

PROJECT_NAME: Final[str] = "AI_Editor_Assistant_V31_Personal"
CONTRACT_VERSION: Final[str] = "31.0.0"

LOCAL_STORAGE_ROOT: Final[Path] = Path("./local_storage")
UPLOADS_DIR: Final[Path] = LOCAL_STORAGE_ROOT / "uploads"
EXPORTS_DIR: Final[Path] = LOCAL_STORAGE_ROOT / "exports"
COLD_DB_DIR: Final[Path] = LOCAL_STORAGE_ROOT / "cold_db"

COLD_DB_DIR_ENV_VAR: Final[str] = "EDITOR_V31_COLD_DB_DIR"
CATEGORY_STATS_FILENAME: Final[str] = "category_stats.json"
COLD_STATS_SCHEMA_VERSION: Final[int] = 1

SERVER_HOST: Final[str] = "127.0.0.1"
SERVER_PORT: Final[int] = 8000

ALLOWED_SOURCE_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".txt", ".md", ".docx", ".epub"}
)
UTF8_DECODING_LADDER: Final[tuple[str, ...]] = ("utf-8-sig", "utf-8")
LEGACY_CJK_ENCODINGS: Final[tuple[str, ...]] = ("big5", "gb18030")

MIN_PURIFIED_CHAR_COUNT: Final[int] = 50
MAX_REPLACEMENT_CHAR_RATIO: Final[float] = 0.002
MAX_CONTROL_CHAR_RATIO: Final[float] = 0.005
MIN_LEGACY_DECODE_SCORE: Final[float] = 0.65

EPUB_IGNORED_TAGS: Final[frozenset[str]] = frozenset(
    {"head", "title", "style", "script", "meta", "link", "noscript"}
)

MICRO_SLICE_CONTEXT_RADIUS: Final[int] = 40
MAX_VERIFIED_BOOK_TITLE_LENGTH: Final[int] = 30

# 使用 Unicode 私用區作為技術語法遮罩邊界，避免與任何正常小說字元衝突
SHIELD_TOKEN_START: Final[str] = "\ue000"
SHIELD_TOKEN_END: Final[str] = "\ue001"
SHIELD_TOKEN_PREFIX: Final[str] = "PTK_"

TARGET_MIDDLE_DOT: Final[str] = "\u00b7"
STANDARD_ELLIPSIS: Final[str] = "\u2026\u2026"

# ------------------------------------------------------------------------------
# 2. 七大統計類別 Enum、冷庫分檔映射與二十四項原子規則註冊表
# ------------------------------------------------------------------------------


class RuleCategory(StrEnum):
    """對應本地冷資料庫儲存池 category_stats.json 之七個法定統計鍵值。"""

    CJK_SANDWICH_PUNCT = "CJK_SANDWICH_PUNCT"
    MIDDLE_DOT_NORM = "MIDDLE_DOT_NORM"
    REC_ELLIPSIS = "REC_ELLIPSIS"
    DUPLICATE_PAUSE_PUNCT = "DUPLICATE_PAUSE_PUNCT"
    REC_CJK_BRACKET = "REC_CJK_BRACKET"
    CORPUS_VERIFIED_BOOK_TITLE = "CORPUS_VERIFIED_BOOK_TITLE"
    REC_CJK_FULLWIDTH_SPACE = "REC_CJK_FULLWIDTH_SPACE"


COLD_SLICE_POOL_FILENAMES: Final[Mapping[RuleCategory, str]] = MappingProxyType(
    {
        RuleCategory.CJK_SANDWICH_PUNCT: (
            "micro_slices_cjk_sandwich_punct.jsonl"
        ),
        RuleCategory.MIDDLE_DOT_NORM: "micro_slices_middle_dot_norm.jsonl",
        RuleCategory.REC_ELLIPSIS: "micro_slices_rec_ellipsis.jsonl",
        RuleCategory.DUPLICATE_PAUSE_PUNCT: (
            "micro_slices_duplicate_pause_punct.jsonl"
        ),
        RuleCategory.REC_CJK_BRACKET: "micro_slices_rec_cjk_bracket.jsonl",
        RuleCategory.CORPUS_VERIFIED_BOOK_TITLE: (
            "micro_slices_corpus_verified_book_title.jsonl"
        ),
        RuleCategory.REC_CJK_FULLWIDTH_SPACE: (
            "micro_slices_rec_cjk_fullwidth_space.jsonl"
        ),
    }
)


class AtomicRuleId(StrEnum):
    """二十四項極細化原子修正規則之唯一識別碼。"""

    A_01 = "A-01"
    A_02 = "A-02"
    A_03 = "A-03"
    A_04 = "A-04"
    A_05 = "A-05"
    A_06 = "A-06"
    B_01 = "B-01"
    B_02 = "B-02"
    B_03 = "B-03"
    C_01 = "C-01"
    C_02 = "C-02"
    C_03 = "C-03"
    C_04 = "C-04"
    D_01 = "D-01"
    D_02 = "D-02"
    D_03 = "D-03"
    D_04 = "D-04"
    D_05 = "D-05"
    E_01 = "E-01"
    E_02 = "E-02"
    F_01 = "F-01"
    F_02 = "F-02"
    G_01 = "G-01"
    G_02 = "G-02"


@dataclass(frozen=True)
class AtomicRuleSpec:
    """單一原子規則之靜態註冊規格。"""

    rule_id: AtomicRuleId
    category: RuleCategory
    description: str
    enabled: bool = True


_RAW_ATOMIC_RULE_SPECS: tuple[AtomicRuleSpec, ...] = (
    AtomicRuleSpec(
        AtomicRuleId.A_01,
        RuleCategory.CJK_SANDWICH_PUNCT,
        "漢字夾心半形逗號轉全形",
    ),
    AtomicRuleSpec(
        AtomicRuleId.A_02,
        RuleCategory.CJK_SANDWICH_PUNCT,
        "漢字夾心半形句號轉全形",
    ),
    AtomicRuleSpec(
        AtomicRuleId.A_03,
        RuleCategory.CJK_SANDWICH_PUNCT,
        "漢字夾心半形問號轉全形",
    ),
    AtomicRuleSpec(
        AtomicRuleId.A_04,
        RuleCategory.CJK_SANDWICH_PUNCT,
        "漢字夾心半形驚嘆號轉全形",
    ),
    AtomicRuleSpec(
        AtomicRuleId.A_05,
        RuleCategory.CJK_SANDWICH_PUNCT,
        "漢字夾心半形冒號轉全形",
    ),
    AtomicRuleSpec(
        AtomicRuleId.A_06,
        RuleCategory.CJK_SANDWICH_PUNCT,
        "漢字夾心半形分號轉全形",
    ),
    AtomicRuleSpec(
        AtomicRuleId.B_01,
        RuleCategory.MIDDLE_DOT_NORM,
        "漢字間日文片假名中點統一",
    ),
    AtomicRuleSpec(
        AtomicRuleId.B_02,
        RuleCategory.MIDDLE_DOT_NORM,
        "漢字間連字點統一",
    ),
    AtomicRuleSpec(
        AtomicRuleId.B_03,
        RuleCategory.MIDDLE_DOT_NORM,
        "漢字間實心圓點統一",
    ),
    AtomicRuleSpec(
        AtomicRuleId.C_01,
        RuleCategory.REC_ELLIPSIS,
        "連續三個以上半形點轉刪節號",
    ),
    AtomicRuleSpec(
        AtomicRuleId.C_02,
        RuleCategory.REC_ELLIPSIS,
        "連續三個以上全形句號轉刪節號",
    ),
    AtomicRuleSpec(
        AtomicRuleId.C_03,
        RuleCategory.REC_ELLIPSIS,
        "連續三個以上刪節號收斂",
    ),
    AtomicRuleSpec(
        AtomicRuleId.C_04,
        RuleCategory.REC_ELLIPSIS,
        "單個孤立刪節號擴充",
    ),
    AtomicRuleSpec(
        AtomicRuleId.D_01,
        RuleCategory.DUPLICATE_PAUSE_PUNCT,
        "連續重複全形逗號收斂",
    ),
    AtomicRuleSpec(
        AtomicRuleId.D_02,
        RuleCategory.DUPLICATE_PAUSE_PUNCT,
        "連續重複全形句號收斂",
    ),
    AtomicRuleSpec(
        AtomicRuleId.D_03,
        RuleCategory.DUPLICATE_PAUSE_PUNCT,
        "連續重複全形頓號收斂",
    ),
    AtomicRuleSpec(
        AtomicRuleId.D_04,
        RuleCategory.DUPLICATE_PAUSE_PUNCT,
        "連續重複全形分號收斂",
    ),
    AtomicRuleSpec(
        AtomicRuleId.D_05,
        RuleCategory.DUPLICATE_PAUSE_PUNCT,
        "連續重複全形冒號收斂",
    ),
    AtomicRuleSpec(
        AtomicRuleId.E_01,
        RuleCategory.REC_CJK_BRACKET,
        "含漢字成對半形圓括號轉全形",
    ),
    AtomicRuleSpec(
        AtomicRuleId.E_02,
        RuleCategory.REC_CJK_BRACKET,
        "含漢字成對半形方括號轉全形",
    ),
    AtomicRuleSpec(
        AtomicRuleId.F_01,
        RuleCategory.CORPUS_VERIFIED_BOOK_TITLE,
        "全書共現書名半形雙尖括號修正",
    ),
    AtomicRuleSpec(
        AtomicRuleId.F_02,
        RuleCategory.CORPUS_VERIFIED_BOOK_TITLE,
        "全書共現書名雙重書名號修正",
    ),
    AtomicRuleSpec(
        AtomicRuleId.G_01,
        RuleCategory.REC_CJK_FULLWIDTH_SPACE,
        "全形標點左側多餘半形空格清理",
    ),
    AtomicRuleSpec(
        AtomicRuleId.G_02,
        RuleCategory.REC_CJK_FULLWIDTH_SPACE,
        "全形標點右側多餘半形空格清理",
    ),
)

ATOMIC_RULE_REGISTRY: Final[Mapping[AtomicRuleId, AtomicRuleSpec]] = MappingProxyType(
    {spec.rule_id: spec for spec in _RAW_ATOMIC_RULE_SPECS}
)

# ------------------------------------------------------------------------------
# 3. 預編譯純符號正則與 Unicode 字元集
# ------------------------------------------------------------------------------

# 涵蓋 CJK 基本區 (U+4E00..U+9FFF)、擴展 A 區 (U+3400..U+4DBF) 與擴展 B 至 I 區
CJK_CHAR_CLASS: Final[str] = r"\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af"
FULLWIDTH_SPACE_PUNCT_CLASS: Final[str] = (
    r"\uff0c\u3002\uff01\uff1f\uff1a\uff1b\uff08\uff09\u3010\u3011"
)
BRACKET_FORBIDDEN_PREFIX_CLASS: Final[str] = (
    r"A-Za-z0-9_\uff10-\uff19\uff21-\uff3a\uff41-\uff5a"
)

ZERO_WIDTH_CHARS_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)
INVALID_CONTROL_CHARS_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"
)

# 獨立純符號分隔行偵測：用於在任何標點規則執行前整行隔離跳過
SEPARATOR_LINE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[ \t\u3000]*[\.\-_=\*#~·・‧•—…\u3002][ \t\u3000\.\-_=\*#~·・‧•—…\u3002]*$"
)

# 純 ASCII 技術語法遮罩（不跨行）：
# 鎖定網址、信箱、IPv4、時間、版本號、數值、英文縮寫與函式呼叫
ASCII_TECH_SHIELD_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"https?://[^\s" + CJK_CHAR_CLASS + r"]+"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?\b"
    r"|\b[vV]\d+(?:\.\d+)+\b"
    r"|\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\b"
    r"|\b\d+\.\d+\b"
    r"|\b(?:[A-Za-z]\.){2,}"
    r"|\b(?:e\.g\.|i\.e\.|Mr\.|Mrs\.|Ms\.|Dr\.|vs\.|etc\.)"
    r"|\b[A-Za-z_][A-Za-z0-9_]*\([^\n()" + CJK_CHAR_CLASS + r"]*\)"
)

SHIELD_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(
    re.escape(SHIELD_TOKEN_START)
    + re.escape(SHIELD_TOKEN_PREFIX)
    + r"\d+"
    + re.escape(SHIELD_TOKEN_END)
)

# 全書已確認標準單層書名號掃描正則，限定長度以防跨句誤配
STANDARD_BOOK_TITLE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\u300a([^\n\u300a\u300b\u3008\u3009\u300c\u300d\u300e\u300f]{1,"
    + str(MAX_VERIFIED_BOOK_TITLE_LENGTH)
    + r"})\u300b"
)

# 二十四項原子規則預編譯正則註冊表
# 注意：D-01 至 D-05 以左側緊鄰漢字為前提，
# 天然排除被左引號或左括號單獨包裹的標點展示範例
ATOMIC_RULE_PATTERNS: Final[Mapping[AtomicRuleId, re.Pattern[str]]] = MappingProxyType(
    {
        AtomicRuleId.A_01: re.compile(
            rf"(?<=[{CJK_CHAR_CLASS}]),(?=[{CJK_CHAR_CLASS}])"
        ),
        AtomicRuleId.A_02: re.compile(
            rf"(?<=[{CJK_CHAR_CLASS}])\.(?=[{CJK_CHAR_CLASS}])"
        ),
        AtomicRuleId.A_03: re.compile(
            rf"(?<=[{CJK_CHAR_CLASS}])\?(?=[{CJK_CHAR_CLASS}])"
        ),
        AtomicRuleId.A_04: re.compile(
            rf"(?<=[{CJK_CHAR_CLASS}])!(?=[{CJK_CHAR_CLASS}])"
        ),
        AtomicRuleId.A_05: re.compile(
            rf"(?<=[{CJK_CHAR_CLASS}]):(?=[{CJK_CHAR_CLASS}])"
        ),
        AtomicRuleId.A_06: re.compile(
            rf"(?<=[{CJK_CHAR_CLASS}]);(?=[{CJK_CHAR_CLASS}])"
        ),
        AtomicRuleId.B_01: re.compile(
            rf"(?<=[{CJK_CHAR_CLASS}])\u30fb(?=[{CJK_CHAR_CLASS}])"
        ),
        AtomicRuleId.B_02: re.compile(
            rf"(?<=[{CJK_CHAR_CLASS}])\u2027(?=[{CJK_CHAR_CLASS}])"
        ),
        AtomicRuleId.B_03: re.compile(
            rf"(?<=[{CJK_CHAR_CLASS}])\u2022(?=[{CJK_CHAR_CLASS}])"
        ),
        AtomicRuleId.C_01: re.compile(r"\.{3,}"),
        AtomicRuleId.C_02: re.compile(r"\u3002{3,}"),
        AtomicRuleId.C_03: re.compile(r"\u2026{3,}"),
        AtomicRuleId.C_04: re.compile(
            rf"(?<=[{CJK_CHAR_CLASS}])(?<!\u2026)\u2026(?!\u2026)"
            rf"|(?<!\u2026)\u2026(?!\u2026)(?=[{CJK_CHAR_CLASS}])"
        ),
        AtomicRuleId.D_01: re.compile(rf"(?<=[{CJK_CHAR_CLASS}])\uff0c{{2,}}"),
        AtomicRuleId.D_02: re.compile(rf"(?<=[{CJK_CHAR_CLASS}])\u3002{{2,}}"),
        AtomicRuleId.D_03: re.compile(rf"(?<=[{CJK_CHAR_CLASS}])\u3001{{2,}}"),
        AtomicRuleId.D_04: re.compile(rf"(?<=[{CJK_CHAR_CLASS}])\uff1b{{2,}}"),
        AtomicRuleId.D_05: re.compile(rf"(?<=[{CJK_CHAR_CLASS}])\uff1a{{2,}}"),
        AtomicRuleId.E_01: re.compile(
            rf"(?<![{BRACKET_FORBIDDEN_PREFIX_CLASS}])"
            rf"\(([^()\n]*[{CJK_CHAR_CLASS}][^()\n]*)\)"
        ),
        AtomicRuleId.E_02: re.compile(
            rf"(?<![{BRACKET_FORBIDDEN_PREFIX_CLASS}])"
            rf"\[([^\[\]\n]*[{CJK_CHAR_CLASS}][^\[\]\n]*)\]"
        ),
        AtomicRuleId.F_01: re.compile(
            r"<<([^<>\n]{1," + str(MAX_VERIFIED_BOOK_TITLE_LENGTH) + r"})>>"
        ),
        AtomicRuleId.F_02: re.compile(
            r"\u300a\u300a([^\n\u300a\u300b]{1,"
            + str(MAX_VERIFIED_BOOK_TITLE_LENGTH)
            + r"})\u300b\u300b"
        ),
        AtomicRuleId.G_01: re.compile(
            rf"(?<=[{CJK_CHAR_CLASS}{FULLWIDTH_SPACE_PUNCT_CLASS}]) +"
            rf"(?=[{FULLWIDTH_SPACE_PUNCT_CLASS}])"
        ),
        AtomicRuleId.G_02: re.compile(
            rf"(?<=[{FULLWIDTH_SPACE_PUNCT_CLASS}]) +"
            rf"(?=[{CJK_CHAR_CLASS}{FULLWIDTH_SPACE_PUNCT_CLASS}])"
        ),
    }
)

# 固定目標替換字串對照表（適用單純 1 對 1 靜態替換之原子規則）
STATIC_RULE_REPLACEMENTS: Final[Mapping[AtomicRuleId, str]] = MappingProxyType(
    {
        AtomicRuleId.A_01: "\uff0c",
        AtomicRuleId.A_02: "\u3002",
        AtomicRuleId.A_03: "\uff1f",
        AtomicRuleId.A_04: "\uff01",
        AtomicRuleId.A_05: "\uff1a",
        AtomicRuleId.A_06: "\uff1b",
        AtomicRuleId.B_01: TARGET_MIDDLE_DOT,
        AtomicRuleId.B_02: TARGET_MIDDLE_DOT,
        AtomicRuleId.B_03: TARGET_MIDDLE_DOT,
        AtomicRuleId.C_01: STANDARD_ELLIPSIS,
        AtomicRuleId.C_02: STANDARD_ELLIPSIS,
        AtomicRuleId.C_03: STANDARD_ELLIPSIS,
        AtomicRuleId.C_04: STANDARD_ELLIPSIS,
        AtomicRuleId.D_01: "\uff0c",
        AtomicRuleId.D_02: "\u3002",
        AtomicRuleId.D_03: "\u3001",
        AtomicRuleId.D_04: "\uff1b",
        AtomicRuleId.D_05: "\uff1a",
        AtomicRuleId.G_01: "",
        AtomicRuleId.G_02: "",
    }
)

# ------------------------------------------------------------------------------
# 4. 階層式領域例外 (Fail-Fast 邊界防禦)
# ------------------------------------------------------------------------------


class EditorPersonalBaseError(RuntimeError):
    """單機個人版自動校正系統所有領域例外之基底類別。"""


class UnsupportedFormatError(EditorPersonalBaseError):
    """來源檔案不存在、非實體檔案或副檔名不在允許白名單內時拋出。"""


class ArchiveCorruptedError(EditorPersonalBaseError):
    """壓縮容器檔案損毀、結構缺失或為偽裝副檔名時拋出。"""


class GarbledTextError(EditorPersonalBaseError):
    """來源文本無法以合法編碼解碼，或替換字元與控制碼比例超標時拋出。"""


class EmptyContentError(EditorPersonalBaseError):
    """解包清洗後文本為空或低於最小合法字數門檻時拋出。"""


class StorageOperationError(EditorPersonalBaseError):
    """本地端上傳暫存或定稿寫出失敗時拋出。"""


class ColdDatabaseError(EditorPersonalBaseError):
    """本地冷資料庫儲存池初始化、格式校驗、讀寫或串流匯出異常時拋出。"""


# ------------------------------------------------------------------------------
# 5. 跨層級不可變資料契約 (Internal Dataclasses & Pydantic API Schemas)
# ------------------------------------------------------------------------------


@dataclass(frozen=True)
class PurifiedDocument:
    """積木 02 輸出契約：完成無損解包與物理清洗後之純淨全文。"""

    source_filename: str
    detected_encoding: str
    purified_text: str
    char_count: int


@dataclass(frozen=True)
class MicroSliceRecord:
    """積木 03 產出契約：單筆標點修正之微切片語境紀錄。"""

    rule_id: AtomicRuleId
    rule_category: RuleCategory
    line_number: int
    global_char_pos: int
    before_context: str
    original_span: str
    corrected_span: str
    after_context: str


@dataclass(frozen=True)
class PunctuationResult:
    """積木 03 輸出契約：全文標點機械校正定稿、七類增量與微切片集合。"""

    corrected_text: str
    category_increments: Mapping[RuleCategory, int]
    micro_slices: tuple[MicroSliceRecord, ...]
    total_corrections: int


@dataclass(frozen=True)
class PipelineExecutionResult:
    """積木 05 內部管線總結契約：單本書處理完成之統計與匯出檔名。"""

    source_filename: str
    exported_filename: str
    slices_filename: str
    detected_encoding: str
    char_count_before: int
    char_count_after: int
    total_corrections: int
    category_increments: Mapping[RuleCategory, int]


class ColdStatsDocument(BaseModel):
    """本地冷資料庫儲存池 category_stats.json 之結構與邊界校驗契約。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = Field(default=COLD_STATS_SCHEMA_VERSION, ge=1)
    updated_at: datetime
    counts: dict[RuleCategory, int]

    @field_validator("schema_version")
    @classmethod
    def validate_schema_version(cls, version: int) -> int:
        if version != COLD_STATS_SCHEMA_VERSION:
            raise ValueError(
                f"不支援的冷資料庫統計檔版本 {version}，"
                f"預期版本為 {COLD_STATS_SCHEMA_VERSION}。"
            )
        return version

    @field_validator("counts")
    @classmethod
    def validate_counts(
        cls,
        counts: dict[RuleCategory, int],
    ) -> dict[RuleCategory, int]:
        expected_categories = set(RuleCategory)
        missing_categories = sorted(
            category.value
            for category in expected_categories - set(counts.keys())
        )
        if missing_categories:
            missing_summary = ", ".join(missing_categories)
            raise ValueError(
                f"冷資料庫統計檔缺少法定類別：{missing_summary}"
            )
        for category, count in counts.items():
            if count < 0:
                raise ValueError(
                    f"冷資料庫統計類別 '{category.value}' 計數不可為負數：{count}"
                )
        return counts


class CategoryStatItem(BaseModel):
    """單一統計類別之累計排行項目契約。"""

    model_config = ConfigDict(frozen=True)

    rule_category: RuleCategory
    total_count: int = Field(ge=0)
    is_top_category: bool = False


class CategoryStatsResponse(BaseModel):
    """七大類別即時排行榜 API 回傳契約。"""

    model_config = ConfigDict(frozen=True)

    total_corrections: int = Field(ge=0)
    categories: list[CategoryStatItem]


class ProcessFileResponse(BaseModel):
    """檔案上傳自動校正 API 回傳契約。"""

    model_config = ConfigDict(frozen=True)

    source_filename: str
    exported_filename: str
    download_url: str
    slices_filename: str
    slices_download_url: str
    detected_encoding: str
    char_count_before: int = Field(ge=0)
    char_count_after: int = Field(ge=0)
    total_corrections: int = Field(ge=0)
    category_increments: dict[RuleCategory, int]


class MicroSliceExportItem(BaseModel):
    """供外部 AI 抽檢之單筆 JSONL 微切片匯出與冷庫落盤共用契約。"""

    model_config = ConfigDict(frozen=True)

    rule_id: AtomicRuleId
    rule_category: RuleCategory
    line_number: int = Field(ge=1)
    global_char_pos: int = Field(ge=1)
    before_context: str
    original_span: str
    corrected_span: str
    after_context: str

from __future__ import annotations

import gc
import json
import re
import shutil
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from typing import Annotated, BinaryIO, Final, Protocol
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.engine import Engine

from app.contracts import (
    ALLOWED_SOURCE_EXTENSIONS,
    CONTRACT_VERSION,
    EXPORTS_DIR,
    PROJECT_NAME,
    SERVER_HOST,
    SERVER_PORT,
    UPLOADS_DIR,
    ArchiveCorruptedError,
    CategoryStatsResponse,
    DatabaseOperationError,
    EditorPersonalBaseError,
    EmptyContentError,
    GarbledTextError,
    MicroSliceExportItem,
    MicroSliceRecord,
    PipelineExecutionResult,
    ProcessFileResponse,
    PunctuationResult,
    RuleCategory,
    StorageOperationError,
    UnsupportedFormatError,
)
from app.punctuator import apply_punctuation_rules
from app.purifier import purify_source_file
from app.repository import CorrectionRepository, create_database_engine

_STATIC_DIR: Final[Path] = Path("./static")
_INDEX_HTML_NAME: Final[str] = "index.html"
_UPLOAD_CHUNK_BYTES: Final[int] = 1024 * 1024
_MAX_STEM_LENGTH: Final[int] = 80
_UNSAFE_FILENAME_CHARS_PATTERN: Final[re.Pattern[str]] = re.compile(
    r'[<>:"/\\|?*\x00-\x1f]+'
)
_EXPORT_FILENAME_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[^/\\\x00]+\.txt$"
)
_SLICES_FILENAME_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[^/\\\x00]+\.jsonl$"
)

_EXCEPTION_STATUS_MAP: Final[dict[type[EditorPersonalBaseError], int]] = {
    UnsupportedFormatError: int(HTTPStatus.BAD_REQUEST),
    ArchiveCorruptedError: int(HTTPStatus.UNPROCESSABLE_ENTITY),
    GarbledTextError: int(HTTPStatus.UNPROCESSABLE_ENTITY),
    EmptyContentError: int(HTTPStatus.UNPROCESSABLE_ENTITY),
    StorageOperationError: int(HTTPStatus.INTERNAL_SERVER_ERROR),
    DatabaseOperationError: int(HTTPStatus.SERVICE_UNAVAILABLE),
}


class CorrectionStore(Protocol):
    """高階管線所依賴之持久化倉儲抽象介面（落實依賴倒置與可測試性）。"""

    def verify_database_ready(self) -> None: ...

    def persist_correction_batch(
        self,
        punctuation_result: PunctuationResult,
    ) -> None: ...

    def fetch_category_ranking(self) -> CategoryStatsResponse: ...

    def iter_micro_slices_jsonl(
        self,
        category: RuleCategory | None = None,
    ) -> Iterator[str]: ...


@dataclass(frozen=True)
class RuntimePaths:
    """本地端執行期目錄組態契約。"""

    uploads_dir: Path = UPLOADS_DIR
    exports_dir: Path = EXPORTS_DIR
    static_dir: Path = _STATIC_DIR


@dataclass(frozen=True)
class UploadedBookTask:
    """待執行自動校正管線之已落地本地來源檔契約。"""

    uploaded_path: Path
    original_filename: str


@dataclass(frozen=True)
class _AppDependencies:
    """FastAPI 應用程式內部唯讀依賴組包。"""

    paths: RuntimePaths
    repository: CorrectionStore
    owned_engine: Engine | None


# ------------------------------------------------------------------------------
# 1. 本地儲存與檔名邊界防護層 (Fail-Fast & Atomic Write)
# ------------------------------------------------------------------------------


def ensure_storage_directories(paths: RuntimePaths) -> None:
    """確保本地端上傳暫存與定稿輸出目錄存在。"""
    try:
        paths.uploads_dir.mkdir(parents=True, exist_ok=True)
        paths.exports_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StorageOperationError(f"無法建立本地儲存目錄：{exc}") from exc


def _extract_validated_upload_name(raw_filename: str | None) -> tuple[str, str]:
    """核驗上傳檔名非空且副檔名符合白名單，回傳清洗後主檔名與小寫副檔名。"""
    if not raw_filename or not raw_filename.strip():
        raise UnsupportedFormatError("上傳檔案缺少有效檔名。")

    base_name = Path(raw_filename).name
    extension = Path(base_name).suffix.lower()
    if extension not in ALLOWED_SOURCE_EXTENSIONS:
        allowed_list = ", ".join(sorted(ALLOWED_SOURCE_EXTENSIONS))
        raise UnsupportedFormatError(
            f"不支援的檔案副檔名 '{extension}'，僅允許：{allowed_list}"
        )

    raw_stem = Path(base_name).stem.strip()
    cleaned_stem = _UNSAFE_FILENAME_CHARS_PATTERN.sub("_", raw_stem).strip(". ")
    safe_stem = (cleaned_stem or "novel")[:_MAX_STEM_LENGTH]
    return safe_stem, extension


def _build_unique_suffix() -> str:
    """產生本地時間戳與短識別碼後綴，避免同名小說反覆上傳互相覆寫。"""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{timestamp}_{uuid4().hex[:6]}"


def save_uploaded_stream(
    source_stream: BinaryIO,
    raw_filename: str | None,
    uploads_dir: Path,
) -> UploadedBookTask:
    """以分塊串流方式將上傳檔案落地至本地暫存目錄並回傳任務契約。"""
    safe_stem, extension = _extract_validated_upload_name(raw_filename)
    target_path = uploads_dir / f"{safe_stem}_{_build_unique_suffix()}{extension}"

    try:
        source_stream.seek(0)
        with target_path.open("wb") as destination:
            shutil.copyfileobj(source_stream, destination, length=_UPLOAD_CHUNK_BYTES)
    except OSError as exc:
        target_path.unlink(missing_ok=True)
        raise StorageOperationError(f"暫存上傳檔案失敗：{exc}") from exc

    original_name = Path(raw_filename).name if raw_filename else target_path.name
    return UploadedBookTask(
        uploaded_path=target_path,
        original_filename=original_name,
    )


def write_exported_text_atomically(
    corrected_text: str,
    source_filename: str,
    exports_dir: Path,
) -> Path:
    """以先寫暫存檔再原子替換方式輸出 UTF-8 校正定稿，避免半殘檔案。"""
    safe_stem, _ = _extract_validated_upload_name(source_filename)
    export_name = f"{safe_stem}_corrected_{_build_unique_suffix()}.txt"
    target_path = exports_dir / export_name
    staging_path = exports_dir / f".{export_name}.tmp"

    try:
        staging_path.write_text(corrected_text, encoding="utf-8", newline="\n")
        staging_path.replace(target_path)
    except OSError as exc:
        staging_path.unlink(missing_ok=True)
        raise StorageOperationError(f"寫出校正定稿失敗：{exc}") from exc

    return target_path


def _serialize_record_to_jsonl(record: MicroSliceRecord) -> str:
    """將單筆微切片紀錄轉為標準 UTF-8 JSONL 行。"""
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
    return f"{export_item.model_dump_json()}\n"


def write_exported_slices_atomically(
    micro_slices: Sequence[MicroSliceRecord],
    source_filename: str,
    exports_dir: Path,
) -> Path:
    """將本次校正產出之微切片原子寫出為獨立 UTF-8 JSONL 檔。"""
    safe_stem, _ = _extract_validated_upload_name(source_filename)
    slices_name = f"{safe_stem}_slices_{_build_unique_suffix()}.jsonl"
    target_path = exports_dir / slices_name
    staging_path = exports_dir / f".{slices_name}.tmp"

    try:
        with staging_path.open("w", encoding="utf-8", newline="\n") as handle:
            for record in micro_slices:
                handle.write(_serialize_record_to_jsonl(record))
        staging_path.replace(target_path)
    except OSError as exc:
        staging_path.unlink(missing_ok=True)
        raise StorageOperationError(f"寫出本次微切片檔失敗：{exc}") from exc

    return target_path


def _resolve_safe_export_file(
    filename: str,
    exports_dir: Path,
    allowed_pattern: re.Pattern[str],
) -> Path:
    """嚴格校驗輸出檔名並防堵路徑穿越，僅允許存取輸出目錄內既有檔案。"""
    if not filename or ".." in filename or allowed_pattern.match(filename) is None:
        raise HTTPException(
            status_code=int(HTTPStatus.BAD_REQUEST),
            detail="非法的下載檔名。",
        )

    resolved_dir = exports_dir.resolve()
    resolved_target = (resolved_dir / filename).resolve()
    if resolved_target.parent != resolved_dir or not resolved_target.is_file():
        raise HTTPException(
            status_code=int(HTTPStatus.NOT_FOUND),
            detail=f"找不到指定的輸出檔案：{filename}",
        )
    return resolved_target


def resolve_export_download_path(filename: str, exports_dir: Path) -> Path:
    """校驗並解析校正定稿 .txt 下載路徑。"""
    return _resolve_safe_export_file(filename, exports_dir, _EXPORT_FILENAME_PATTERN)


def resolve_slices_download_path(filename: str, exports_dir: Path) -> Path:
    """校驗並解析本次校正微切片 .jsonl 下載路徑。"""
    return _resolve_safe_export_file(filename, exports_dir, _SLICES_FILENAME_PATTERN)


def _iter_run_slices_jsonl(
    slices_path: Path,
    category: RuleCategory | None,
) -> Iterator[str]:
    """逐行串流讀取本次校正微切片檔，若指定類別則即時過濾。"""
    try:
        with slices_path.open("r", encoding="utf-8") as handle:
            for raw_line in handle:
                if not raw_line.strip():
                    continue
                if category is None:
                    yield raw_line
                    continue
                try:
                    parsed = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if parsed.get("rule_category") == category.value:
                    yield raw_line
    except OSError as exc:
        raise StorageOperationError(f"讀取本次微切片檔失敗：{exc}") from exc


def _build_content_disposition(filename: str) -> str:
    """組裝支援中文檔名之 RFC 5987 Content-Disposition 標頭。"""
    ascii_stem = (
        Path(filename)
        .stem.encode("ascii", "ignore")
        .decode("ascii")
        .strip("._ ")
    )
    ascii_fallback = f"{ascii_stem or 'micro_slices'}.jsonl"
    encoded_utf8 = quote(filename)
    return (
        f'attachment; filename="{ascii_fallback}"; '
        f"filename*=UTF-8''{encoded_utf8}"
    )


# ------------------------------------------------------------------------------
# 2. 高階管線調度層 (Single Level of Abstraction)
# ------------------------------------------------------------------------------


def execute_correction_pipeline(
    task: UploadedBookTask,
    exports_dir: Path,
    repository: CorrectionStore,
) -> PipelineExecutionResult:
    """串接解包、全文標點機械校正、原子定稿與單次微切片落盤及雙表入庫。"""
    purified_doc = purify_source_file(task.uploaded_path)
    char_count_before = purified_doc.char_count
    detected_encoding = purified_doc.detected_encoding

    punctuation_result = apply_punctuation_rules(purified_doc.purified_text)
    del purified_doc

    exported_path = write_exported_text_atomically(
        punctuation_result.corrected_text,
        task.original_filename,
        exports_dir,
    )
    slices_path = write_exported_slices_atomically(
        punctuation_result.micro_slices,
        task.original_filename,
        exports_dir,
    )
    char_count_after = len(punctuation_result.corrected_text)
    total_corrections = punctuation_result.total_corrections
    category_increments = dict(punctuation_result.category_increments)

    repository.persist_correction_batch(punctuation_result)
    del punctuation_result
    gc.collect()

    return PipelineExecutionResult(
        source_filename=task.original_filename,
        exported_filename=exported_path.name,
        slices_filename=slices_path.name,
        detected_encoding=detected_encoding,
        char_count_before=char_count_before,
        char_count_after=char_count_after,
        total_corrections=total_corrections,
        category_increments=category_increments,
    )


def _to_process_response(result: PipelineExecutionResult) -> ProcessFileResponse:
    """將內部管線總結契約轉換為公開 API 回傳契約。"""
    encoded_export = quote(result.exported_filename)
    encoded_slices = quote(result.slices_filename)
    return ProcessFileResponse(
        source_filename=result.source_filename,
        exported_filename=result.exported_filename,
        download_url=f"/api/download/{encoded_export}",
        slices_filename=result.slices_filename,
        slices_download_url=f"/api/micro-slices/run/{encoded_slices}",
        detected_encoding=result.detected_encoding,
        char_count_before=result.char_count_before,
        char_count_after=result.char_count_after,
        total_corrections=result.total_corrections,
        category_increments=dict(result.category_increments),
    )


def _prime_jsonl_stream(stream: Iterator[str]) -> Iterator[str]:
    """預先推進首筆紀錄，使連線或讀檔錯誤能在送出 HTTP 200 標頭前即時攔截。"""
    try:
        first_line = next(stream)
    except StopIteration:
        return iter(())

    def _chained_lines() -> Iterator[str]:
        yield first_line
        yield from stream

    return _chained_lines()


def _build_export_attachment_name(category: RuleCategory | None) -> str:
    """依匯出篩選條件組裝全庫 JSONL 下載檔名。"""
    suffix = category.value.lower() if category is not None else "all"
    return f"micro_slices_total_{suffix}.jsonl"


def _build_run_attachment_name(
    base_filename: str,
    category: RuleCategory | None,
) -> str:
    """依單次匯出篩選條件組裝本次校正 JSONL 下載檔名。"""
    if category is None:
        return base_filename
    return f"{Path(base_filename).stem}_{category.value.lower()}.jsonl"


# ------------------------------------------------------------------------------
# 3. 例外映射與 FastAPI 應用程式工廠
# ------------------------------------------------------------------------------


def _resolve_http_status(exc: EditorPersonalBaseError) -> int:
    """將領域例外對應至明確之 HTTP 錯誤狀態碼。"""
    for exc_type, status_code in _EXCEPTION_STATUS_MAP.items():
        if isinstance(exc, exc_type):
            return status_code
    return int(HTTPStatus.INTERNAL_SERVER_ERROR)


def _register_exception_handlers(application: FastAPI) -> None:
    """註冊統一領域例外攔截器，避免內部堆疊外洩或靜默失敗。"""

    @application.exception_handler(EditorPersonalBaseError)
    async def handle_domain_error(
        request: Request,
        exc: EditorPersonalBaseError,
    ) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=_resolve_http_status(exc),
            content={
                "error_type": type(exc).__name__,
                "detail": str(exc),
            },
        )


def _register_routes(application: FastAPI, deps: _AppDependencies) -> None:
    """註冊前端首頁入口與核心 RESTful API 端點。"""

    @application.get("/", include_in_schema=False)
    def serve_web_ui() -> FileResponse:
        index_path = deps.paths.static_dir / _INDEX_HTML_NAME
        if not index_path.is_file():
            raise HTTPException(
                status_code=int(HTTPStatus.NOT_FOUND),
                detail="尚未建立前端頁面 static/index.html，請先透過 /docs 測試 API。",
            )
        return FileResponse(path=index_path, media_type="text/html; charset=utf-8")

    @application.post("/api/process", response_model=ProcessFileResponse)
    def process_uploaded_file(
        file: Annotated[UploadFile, File()],
    ) -> ProcessFileResponse:
        ensure_storage_directories(deps.paths)
        try:
            task = save_uploaded_stream(
                file.file,
                file.filename,
                deps.paths.uploads_dir,
            )
        finally:
            file.file.close()

        execution_result = execute_correction_pipeline(
            task=task,
            exports_dir=deps.paths.exports_dir,
            repository=deps.repository,
        )
        return _to_process_response(execution_result)

    @application.get("/api/download/{filename}")
    def download_corrected_file(filename: str) -> FileResponse:
        target_path = resolve_export_download_path(filename, deps.paths.exports_dir)
        return FileResponse(
            path=target_path,
            media_type="text/plain; charset=utf-8",
            filename=target_path.name,
        )

    @application.get("/api/stats/categories", response_model=CategoryStatsResponse)
    def read_category_ranking() -> CategoryStatsResponse:
        return deps.repository.fetch_category_ranking()

    @application.get("/api/micro-slices/export")
    def export_micro_slices_jsonl(
        category: RuleCategory | None = None,
    ) -> StreamingResponse:
        primed_stream = _prime_jsonl_stream(
            deps.repository.iter_micro_slices_jsonl(category)
        )
        attachment_name = _build_export_attachment_name(category)
        headers = {
            "Content-Disposition": _build_content_disposition(attachment_name)
        }
        return StreamingResponse(
            primed_stream,
            media_type="application/x-ndjson; charset=utf-8",
            headers=headers,
        )

    @application.get("/api/micro-slices/run/{filename}")
    def export_current_run_slices_jsonl(
        filename: str,
        category: RuleCategory | None = None,
    ) -> StreamingResponse:
        target_path = resolve_slices_download_path(filename, deps.paths.exports_dir)
        primed_stream = _prime_jsonl_stream(
            _iter_run_slices_jsonl(target_path, category)
        )
        attachment_name = _build_run_attachment_name(target_path.name, category)
        headers = {
            "Content-Disposition": _build_content_disposition(attachment_name)
        }
        return StreamingResponse(
            primed_stream,
            media_type="application/x-ndjson; charset=utf-8",
            headers=headers,
        )


def _resolve_dependencies(
    repository: CorrectionStore | None,
    paths: RuntimePaths | None,
    database_url: str | None,
) -> _AppDependencies:
    """組裝執行期依賴；若未顯式注入倉儲則建立預設本地 PostgreSQL 連線引擎。"""
    runtime_paths = paths or RuntimePaths()
    if repository is not None:
        return _AppDependencies(
            paths=runtime_paths,
            repository=repository,
            owned_engine=None,
        )

    engine = create_database_engine(database_url)
    return _AppDependencies(
        paths=runtime_paths,
        repository=CorrectionRepository(engine),
        owned_engine=engine,
    )


def create_app(
    repository: CorrectionStore | None = None,
    paths: RuntimePaths | None = None,
    database_url: str | None = None,
) -> FastAPI:
    """建立並組裝單機個人版 FastAPI 應用實例，支援完整依賴注入測試。"""
    deps = _resolve_dependencies(repository, paths, database_url)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        del application
        ensure_storage_directories(deps.paths)
        deps.repository.verify_database_ready()
        try:
            yield
        finally:
            if deps.owned_engine is not None:
                deps.owned_engine.dispose()

    application = FastAPI(
        title=PROJECT_NAME,
        version=CONTRACT_VERSION,
        lifespan=lifespan,
    )
    _register_exception_handlers(application)
    _register_routes(application, deps)

    if deps.paths.static_dir.is_dir():
        application.mount(
            "/static",
            StaticFiles(directory=str(deps.paths.static_dir)),
            name="static",
        )

    return application


app: FastAPI = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=SERVER_HOST,
        port=SERVER_PORT,
        reload=False,
    )

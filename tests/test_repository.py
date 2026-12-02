from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.contracts import (
    CATEGORY_STATS_FILENAME,
    COLD_DB_DIR,
    COLD_DB_DIR_ENV_VAR,
    COLD_SLICE_POOL_FILENAMES,
    AtomicRuleId,
    ColdDatabaseError,
    MicroSliceExportItem,
    MicroSliceRecord,
    PunctuationResult,
    RuleCategory,
)
from app.repository import ColdDatabaseRepository, resolve_cold_db_dir


def _build_slice_record(
    rule_id: AtomicRuleId,
    category: RuleCategory,
    line_number: int = 1,
    global_char_pos: int = 10,
    original_span: str = ",",
    corrected_span: str = "，",
) -> MicroSliceRecord:
    """建立供測試複用之不可變微切片契約樣本。"""
    return MicroSliceRecord(
        rule_id=rule_id,
        rule_category=category,
        line_number=line_number,
        global_char_pos=global_char_pos,
        before_context="前文語境",
        original_span=original_span,
        corrected_span=corrected_span,
        after_context="後文語境",
    )


def test_resolve_cold_db_dir_precedence_and_fail_fast(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    explicit_path = tmp_path / "explicit_pool"
    env_path = tmp_path / "env_pool"

    monkeypatch.setenv(COLD_DB_DIR_ENV_VAR, str(env_path))
    assert resolve_cold_db_dir(explicit_path) == explicit_path
    assert resolve_cold_db_dir(f" {explicit_path} ") == explicit_path
    assert resolve_cold_db_dir() == env_path

    with pytest.raises(ColdDatabaseError):
        resolve_cold_db_dir("   ")

    monkeypatch.setenv(COLD_DB_DIR_ENV_VAR, "   ")
    with pytest.raises(ColdDatabaseError):
        resolve_cold_db_dir()

    monkeypatch.delenv(COLD_DB_DIR_ENV_VAR, raising=False)
    assert resolve_cold_db_dir() == COLD_DB_DIR


def test_verify_ready_initializes_lazily_and_respects_cqs(
    tmp_path: Path,
) -> None:
    pool_dir = tmp_path / "cold_db"
    repository = ColdDatabaseRepository(pool_dir)

    with pytest.raises(ColdDatabaseError):
        repository.fetch_category_ranking()
    assert not pool_dir.exists()

    repository.verify_cold_db_ready()
    assert pool_dir.is_dir()
    assert (pool_dir / CATEGORY_STATS_FILENAME).is_file()
    assert list(pool_dir.glob("*.jsonl")) == []

    repository.verify_cold_db_ready()
    ranking = repository.fetch_category_ranking()
    assert ranking.total_corrections == 0
    assert len(ranking.categories) == len(RuleCategory)
    assert all(not item.is_top_category for item in ranking.categories)
    assert list(repository.iter_micro_slices_jsonl()) == []


def test_persist_batch_lazy_pools_utf8_and_ranking(tmp_path: Path) -> None:
    pool_dir = tmp_path / "cold_db"
    repository = ColdDatabaseRepository(pool_dir)
    repository.verify_cold_db_ready()

    empty_batch = PunctuationResult(
        corrected_text="純淨文本",
        category_increments={category: 0 for category in RuleCategory},
        micro_slices=(),
        total_corrections=0,
    )
    repository.persist_correction_batch(empty_batch)
    assert list(pool_dir.glob("*.jsonl")) == []

    slice_cjk = _build_slice_record(
        AtomicRuleId.A_01,
        RuleCategory.CJK_SANDWICH_PUNCT,
        line_number=12,
        global_char_pos=320,
    )
    slice_ellipsis = _build_slice_record(
        AtomicRuleId.C_01,
        RuleCategory.REC_ELLIPSIS,
        line_number=25,
        global_char_pos=640,
        original_span="...",
        corrected_span="……",
    )
    batch = PunctuationResult(
        corrected_text="他說，不要……",
        category_increments={
            RuleCategory.CJK_SANDWICH_PUNCT: 1,
            RuleCategory.REC_ELLIPSIS: 1,
        },
        micro_slices=(slice_cjk, slice_ellipsis),
        total_corrections=2,
    )
    repository.persist_correction_batch(batch)

    created_files = sorted(path.name for path in pool_dir.glob("*.jsonl"))
    assert created_files == sorted(
        [
            COLD_SLICE_POOL_FILENAMES[RuleCategory.CJK_SANDWICH_PUNCT],
            COLD_SLICE_POOL_FILENAMES[RuleCategory.REC_ELLIPSIS],
        ]
    )
    assert list(pool_dir.glob("*.tmp")) == []

    cjk_pool_file = (
        pool_dir / COLD_SLICE_POOL_FILENAMES[RuleCategory.CJK_SANDWICH_PUNCT]
    )
    raw_jsonl = cjk_pool_file.read_text(encoding="utf-8")
    assert "前文語境" in raw_jsonl
    assert "後文語境" in raw_jsonl

    ranking = repository.fetch_category_ranking()
    assert ranking.total_corrections == 2
    top_categories = {
        item.rule_category
        for item in ranking.categories
        if item.is_top_category
    }
    assert top_categories == {
        RuleCategory.CJK_SANDWICH_PUNCT,
        RuleCategory.REC_ELLIPSIS,
    }


def test_persist_fail_fast_before_touching_disk(tmp_path: Path) -> None:
    pool_dir = tmp_path / "cold_db"
    repository = ColdDatabaseRepository(pool_dir)
    repository.verify_cold_db_ready()

    valid_slice = _build_slice_record(
        AtomicRuleId.A_01,
        RuleCategory.CJK_SANDWICH_PUNCT,
    )
    negative_batch = PunctuationResult(
        corrected_text="測試",
        category_increments={RuleCategory.CJK_SANDWICH_PUNCT: -1},
        micro_slices=(valid_slice,),
        total_corrections=0,
    )
    with pytest.raises(ColdDatabaseError):
        repository.persist_correction_batch(negative_batch)
    assert list(pool_dir.glob("*.jsonl")) == []
    assert repository.fetch_category_ranking().total_corrections == 0

    invalid_pos_slice = _build_slice_record(
        AtomicRuleId.A_01,
        RuleCategory.CJK_SANDWICH_PUNCT,
        line_number=0,
        global_char_pos=1,
    )
    invalid_slice_batch = PunctuationResult(
        corrected_text="測試",
        category_increments={RuleCategory.CJK_SANDWICH_PUNCT: 1},
        micro_slices=(invalid_pos_slice,),
        total_corrections=1,
    )
    with pytest.raises(ColdDatabaseError):
        repository.persist_correction_batch(invalid_slice_batch)
    assert list(pool_dir.glob("*.jsonl")) == []
    assert repository.fetch_category_ranking().total_corrections == 0


def test_iter_micro_slices_filter_and_snapshot_isolation(
    tmp_path: Path,
) -> None:
    pool_dir = tmp_path / "cold_db"
    repository = ColdDatabaseRepository(pool_dir)
    repository.verify_cold_db_ready()

    first_batch = PunctuationResult(
        corrected_text="批次一",
        category_increments={
            RuleCategory.CJK_SANDWICH_PUNCT: 1,
            RuleCategory.REC_ELLIPSIS: 1,
        },
        micro_slices=(
            _build_slice_record(
                AtomicRuleId.A_01,
                RuleCategory.CJK_SANDWICH_PUNCT,
                line_number=1,
            ),
            _build_slice_record(
                AtomicRuleId.C_01,
                RuleCategory.REC_ELLIPSIS,
                line_number=2,
                original_span="...",
                corrected_span="……",
            ),
        ),
        total_corrections=2,
    )
    repository.persist_correction_batch(first_batch)

    active_stream = repository.iter_micro_slices_jsonl()
    first_line = next(active_stream)
    assert json.loads(first_line)["rule_category"] == "CJK_SANDWICH_PUNCT"

    second_batch = PunctuationResult(
        corrected_text="批次二",
        category_increments={RuleCategory.CJK_SANDWICH_PUNCT: 1},
        micro_slices=(
            _build_slice_record(
                AtomicRuleId.A_02,
                RuleCategory.CJK_SANDWICH_PUNCT,
                line_number=3,
                original_span=".",
                corrected_span="。",
            ),
        ),
        total_corrections=1,
    )
    repository.persist_correction_batch(second_batch)

    remaining_lines = list(active_stream)
    assert len(remaining_lines) == 1
    assert json.loads(remaining_lines[0])["rule_category"] == "REC_ELLIPSIS"

    fresh_all = list(repository.iter_micro_slices_jsonl())
    assert len(fresh_all) == 3

    filtered_cjk = list(
        repository.iter_micro_slices_jsonl(RuleCategory.CJK_SANDWICH_PUNCT)
    )
    assert len(filtered_cjk) == 2

    empty_category = list(
        repository.iter_micro_slices_jsonl(RuleCategory.MIDDLE_DOT_NORM)
    )
    assert empty_category == []


def test_verify_ready_detects_stats_and_tail_corruptions(
    tmp_path: Path,
) -> None:
    file_as_dir = tmp_path / "not_a_dir"
    file_as_dir.write_text("occupied", encoding="utf-8")
    with pytest.raises(ColdDatabaseError):
        ColdDatabaseRepository(file_as_dir).verify_cold_db_ready()

    pool_dir = tmp_path / "cold_db"
    repository = ColdDatabaseRepository(pool_dir)
    repository.verify_cold_db_ready()
    repository.persist_correction_batch(
        PunctuationResult(
            corrected_text="測試",
            category_increments={RuleCategory.CJK_SANDWICH_PUNCT: 1},
            micro_slices=(
                _build_slice_record(
                    AtomicRuleId.A_01,
                    RuleCategory.CJK_SANDWICH_PUNCT,
                ),
            ),
            total_corrections=1,
        )
    )

    cjk_pool_file = (
        pool_dir / COLD_SLICE_POOL_FILENAMES[RuleCategory.CJK_SANDWICH_PUNCT]
    )
    healthy_pool_bytes = cjk_pool_file.read_bytes()

    cjk_pool_file.write_bytes(healthy_pool_bytes + b'{"rule_id":"A-01"')
    with pytest.raises(ColdDatabaseError):
        repository.verify_cold_db_ready()

    cjk_pool_file.write_bytes(healthy_pool_bytes + b'{"corrupted":true}\n')
    with pytest.raises(ColdDatabaseError):
        repository.verify_cold_db_ready()

    wrong_category_item = MicroSliceExportItem(
        rule_id=AtomicRuleId.C_01,
        rule_category=RuleCategory.REC_ELLIPSIS,
        line_number=1,
        global_char_pos=1,
        before_context="前",
        original_span="...",
        corrected_span="……",
        after_context="後",
    )
    wrong_category_bytes = f"{wrong_category_item.model_dump_json()}\n".encode(
        "utf-8"
    )
    cjk_pool_file.write_bytes(healthy_pool_bytes + wrong_category_bytes)
    with pytest.raises(ColdDatabaseError):
        repository.verify_cold_db_ready()

    cjk_pool_file.write_bytes(healthy_pool_bytes)
    repository.verify_cold_db_ready()

    stats_file = pool_dir / CATEGORY_STATS_FILENAME
    healthy_stats_bytes = stats_file.read_bytes()
    stats_file.write_text('{"schema_version": 99}', encoding="utf-8")
    with pytest.raises(ColdDatabaseError):
        repository.verify_cold_db_ready()

    stats_file.write_bytes(healthy_stats_bytes)
    repository.verify_cold_db_ready()


def test_concurrent_writes_and_reads_remain_consistent(
    tmp_path: Path,
) -> None:
    pool_dir = tmp_path / "concurrent_pool"
    repository = ColdDatabaseRepository(pool_dir)
    repository.verify_cold_db_ready()

    total_workers = 6
    total_tasks = 30

    def _run_batch(index: int) -> None:
        record = _build_slice_record(
            AtomicRuleId.A_01,
            RuleCategory.CJK_SANDWICH_PUNCT,
            line_number=index + 1,
            global_char_pos=index + 10,
        )
        batch = PunctuationResult(
            corrected_text="併發測試",
            category_increments={RuleCategory.CJK_SANDWICH_PUNCT: 1},
            micro_slices=(record,),
            total_corrections=1,
        )
        repository.persist_correction_batch(batch)
        _ = repository.fetch_category_ranking()
        _ = list(repository.iter_micro_slices_jsonl())

    with ThreadPoolExecutor(max_workers=total_workers) as executor:
        list(executor.map(_run_batch, range(total_tasks)))

    final_ranking = repository.fetch_category_ranking()
    assert final_ranking.total_corrections == total_tasks
    exported_lines = list(repository.iter_micro_slices_jsonl())
    assert len(exported_lines) == total_tasks
    repository.verify_cold_db_ready()

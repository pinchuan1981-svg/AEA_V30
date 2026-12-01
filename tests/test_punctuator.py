from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.contracts import (
    AtomicRuleId,
    CategoryStatItem,
    CategoryStatsResponse,
    PunctuationResult,
    RuleCategory,
)
from app.main import RuntimePaths, create_app
from app.punctuator import apply_punctuation_rules


class _FakeCorrectionStore:
    """供整合測試注入之記憶體倉儲，驗證 FastAPI 端點與管線交棒契約。"""

    def __init__(self) -> None:
        self.counts: dict[RuleCategory, int] = {
            category: 0 for category in RuleCategory
        }
        self.jsonl_rows: list[str] = []

    def verify_database_ready(self) -> None:
        return

    def persist_correction_batch(
        self,
        punctuation_result: PunctuationResult,
    ) -> None:
        for category, delta in punctuation_result.category_increments.items():
            self.counts[category] += delta
        for item in punctuation_result.micro_slices:
            row = (
                f'{{"rule_id":"{item.rule_id.value}",'
                f'"rule_category":"{item.rule_category.value}"}}\n'
            )
            self.jsonl_rows.append(row)

    def fetch_category_ranking(self) -> CategoryStatsResponse:
        ordered = sorted(
            self.counts.items(),
            key=lambda pair: (-pair[1], pair[0].value),
        )
        peak = max((count for _, count in ordered), default=0)
        items = [
            CategoryStatItem(
                rule_category=category,
                total_count=count,
                is_top_category=(peak > 0 and count == peak),
            )
            for category, count in ordered
        ]
        return CategoryStatsResponse(
            total_corrections=sum(self.counts.values()),
            categories=items,
        )

    def iter_micro_slices_jsonl(
        self,
        category: RuleCategory | None = None,
    ) -> Iterator[str]:
        for row in self.jsonl_rows:
            if category is None or f'"{category.value}"' in row:
                yield row


@pytest.mark.parametrize(
    ("raw_text", "expected_text", "rule_id", "category"),
    [
        ("他說,不要", "他說，不要", AtomicRuleId.A_01, RuleCategory.CJK_SANDWICH_PUNCT),
        ("結束.離開", "結束。離開", AtomicRuleId.A_02, RuleCategory.CJK_SANDWICH_PUNCT),
        ("真的?不信", "真的？不信", AtomicRuleId.A_03, RuleCategory.CJK_SANDWICH_PUNCT),
        ("小心!危險", "小心！危險", AtomicRuleId.A_04, RuleCategory.CJK_SANDWICH_PUNCT),
        ("條件:如下", "條件：如下", AtomicRuleId.A_05, RuleCategory.CJK_SANDWICH_PUNCT),
        ("前段;後段", "前段；後段", AtomicRuleId.A_06, RuleCategory.CJK_SANDWICH_PUNCT),
        ("馬可・波羅", "馬可·波羅", AtomicRuleId.B_01, RuleCategory.MIDDLE_DOT_NORM),
        ("馬可‧波羅", "馬可·波羅", AtomicRuleId.B_02, RuleCategory.MIDDLE_DOT_NORM),
        ("馬可•波羅", "馬可·波羅", AtomicRuleId.B_03, RuleCategory.MIDDLE_DOT_NORM),
        ("他說...", "他說……", AtomicRuleId.C_01, RuleCategory.REC_ELLIPSIS),
        ("無言。。。", "無言……", AtomicRuleId.C_02, RuleCategory.REC_ELLIPSIS),
        ("沉默………", "沉默……", AtomicRuleId.C_03, RuleCategory.REC_ELLIPSIS),
        ("他…說", "他……說", AtomicRuleId.C_04, RuleCategory.REC_ELLIPSIS),
        (
            "走了，，別追",
            "走了，別追",
            AtomicRuleId.D_01,
            RuleCategory.DUPLICATE_PAUSE_PUNCT,
        ),
        ("結束。。", "結束。", AtomicRuleId.D_02, RuleCategory.DUPLICATE_PAUSE_PUNCT),
        ("風、、雨", "風、雨", AtomicRuleId.D_03, RuleCategory.DUPLICATE_PAUSE_PUNCT),
        ("甲；；乙", "甲；乙", AtomicRuleId.D_04, RuleCategory.DUPLICATE_PAUSE_PUNCT),
        (
            "如下：：明細",
            "如下：明細",
            AtomicRuleId.D_05,
            RuleCategory.DUPLICATE_PAUSE_PUNCT,
        ),
        ("他(低聲)說", "他（低聲）說", AtomicRuleId.E_01, RuleCategory.REC_CJK_BRACKET),
        ("這是[備註]", "這是［備註］", AtomicRuleId.E_02, RuleCategory.REC_CJK_BRACKET),
        (
            "翻開《山海紀行》，又抄寫<<山海紀行>>。",
            "翻開《山海紀行》，又抄寫《山海紀行》。",
            AtomicRuleId.F_01,
            RuleCategory.CORPUS_VERIFIED_BOOK_TITLE,
        ),
        (
            "翻開《山海紀行》，又誤寫《《山海紀行》》。",
            "翻開《山海紀行》，又誤寫《山海紀行》。",
            AtomicRuleId.F_02,
            RuleCategory.CORPUS_VERIFIED_BOOK_TITLE,
        ),
        (
            "你好 ，English",
            "你好，English",
            AtomicRuleId.G_01,
            RuleCategory.REC_CJK_FULLWIDTH_SPACE,
        ),
        (
            "你好， 世界",
            "你好，世界",
            AtomicRuleId.G_02,
            RuleCategory.REC_CJK_FULLWIDTH_SPACE,
        ),
    ],
)
def test_all_24_atomic_rules(
    raw_text: str,
    expected_text: str,
    rule_id: AtomicRuleId,
    category: RuleCategory,
) -> None:
    result = apply_punctuation_rules(raw_text)
    assert result.corrected_text == expected_text
    assert result.category_increments[category] >= 1
    assert any(item.rule_id == rule_id for item in result.micro_slices)


@pytest.mark.parametrize(
    "unchanged_text",
    [
        ".........",
        "。。。。。。",
        "---------",
        "網址 https://example.org/a.b?x=1,2 保留",
        "信箱 test.user@example.org 保留",
        "主機 192.168.1.1 與時間 12:30:45",
        "版本 v2.1.0 與數值 3.14 及 1,000,000",
        "縮寫 e.g. 與 Dr. Lin 保留",
        "呼叫 func(參數) 與 func (參數) 保留",
        "編號 A1(註) 與全形 Ａ(註) 保留",
        "巢狀 (外層(內層漢字)) 保留",
        "引用「，，」與「，。」保留",
        "未曾確認的 <<陌生書名>> 不修正",
        "僅出現雙層的 《《陌生書名》》 不自我認證",
        "中文， English 混排保留單一空格",
        "    （段首縮排保留）",
    ],
)
def test_protected_boundaries_remain_untouched(unchanged_text: str) -> None:
    result = apply_punctuation_rules(unchanged_text)
    assert result.corrected_text == unchanged_text
    assert result.total_corrections == 0
    assert result.micro_slices == ()


def test_micro_slice_has_clean_context_and_valid_coordinates() -> None:
    text = ".........\n網站 https://example.org 旁,他(低聲)說:「不可能。。。」\n"
    result = apply_punctuation_rules(text)
    assert result.corrected_text == (
        ".........\n網站 https://example.org 旁，他（低聲）說:「不可能……」\n"
    )
    for item in result.micro_slices:
        assert "\ue000" not in item.before_context
        assert "\ue001" not in item.after_context
        assert item.line_number == 2
        assert item.global_char_pos >= 1


def test_end_to_end_api_flow_with_fake_store(tmp_path: Path) -> None:
    store = _FakeCorrectionStore()
    paths = RuntimePaths(
        uploads_dir=tmp_path / "uploads",
        exports_dir=tmp_path / "exports",
        static_dir=tmp_path / "static",
    )
    application = create_app(repository=store, paths=paths)
    novel_text = (
        "第一回 啟程\n"
        "林青說,這是一段滿足長度門檻的小說正文，書架上擺著《山海紀行》，"
        "筆記裡卻誤寫成<<山海紀行>>，令人無言。。。\n"
    )

    with TestClient(application) as client:
        proc_res = client.post(
            "/api/process",
            files={
                "file": (
                    "sample_book.txt",
                    novel_text.encode("utf-8"),
                    "text/plain",
                )
            },
        )
        assert proc_res.status_code == 200
        body = proc_res.json()
        assert body["total_corrections"] == 3
        assert body["category_increments"]["CJK_SANDWICH_PUNCT"] == 1
        assert body["category_increments"]["CORPUS_VERIFIED_BOOK_TITLE"] == 1
        assert body["category_increments"]["REC_ELLIPSIS"] == 1

        dl_res = client.get(body["download_url"])
        assert dl_res.status_code == 200
        assert "林青說，這是一段滿足長度門檻的小說正文" in dl_res.text
        assert "誤寫成《山海紀行》，令人無言……" in dl_res.text

        stats_res = client.get("/api/stats/categories")
        assert stats_res.status_code == 200
        assert stats_res.json()["total_corrections"] == 3

        export_res = client.get("/api/micro-slices/export")
        assert export_res.status_code == 200
        jsonl_lines = [line for line in export_res.text.splitlines() if line.strip()]
        assert len(jsonl_lines) == 3

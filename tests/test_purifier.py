from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from app.contracts import (
    ArchiveCorruptedError,
    EmptyContentError,
    GarbledTextError,
    UnsupportedFormatError,
)
from app.purifier import purify_source_file

_SAMPLE_TRADITIONAL: str = (
    "第一回 山谷來信\r\n"
    "林青翻開案頭的筆記本，緩緩唸出那行字跡：「北方渡口今夜封鎖，切勿輕舉妄動。」\r\n"
    "屋外風聲驟起，他將書架上的《山海紀行》收入行囊，轉身推開木門步入夜色。\u200b\r\n"
)

_SAMPLE_CP950: str = (
    "第一回 山谷來信\n"
    "林青站在長廊裏，翻開筆記本低聲詢問馬可‧波羅留下來的地圖該如何解讀。\n"
    "屋外風聲驟起，他收起桌上的《山海紀行》，轉身推開木門步入寒冷的夜色。"
)

_SAMPLE_SIMPLIFIED: str = (
    "第一回 山谷来信\n"
    "林青翻开案头的笔记本，缓缓念出那行字迹：“北方渡口今夜封锁，切勿轻举妄动。”\n"
    "屋外风声骤起，他将书架上的《山海纪行》收入行囊，转身推开木门步入夜色。"
)


def _create_sample_docx(target_path: Path, lines: tuple[str, ...]) -> Path:
    body = "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in lines)
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    xml_payload = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    )
    with zipfile.ZipFile(target_path, mode="w") as archive:
        archive.writestr("word/document.xml", xml_payload)
    return target_path


def _create_sample_epub(target_path: Path) -> Path:
    container_ns = "urn:oasis:names:tc:opendocument:xmlns:container"
    container_xml = (
        f'<container version="1.0" xmlns="{container_ns}">'
        '<rootfiles><rootfile full-path="book/pkg.opf"/></rootfiles>'
        "</container>"
    )
    opf_xml = (
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        "<manifest>"
        '<item id="p1" href="part1.xhtml"/>'
        '<item id="p2" href="part2.xhtml"/>'
        "</manifest>"
        '<spine><itemref idref="p2"/><itemref idref="p1"/></spine>'
        "</package>"
    )
    part2 = (
        "<html><head><meta charset='utf-8'><title>SKIP_META</title>"
        "<style>body{margin:0}</style></head>"
        "<body><script>var skip=1;</script><h1>楔子</h1>"
        "<p>這是依照書脊順序應最先出現的楔子正文，用來確認章節排序正確。</p>"
        "</body></html>"
    )
    part1 = (
        "<html><body><h1>正文開始</h1>"
        "<p>這是排在第二順位的正文段落，確認非正文標籤都已安全移除。</p>"
        "</body></html>"
    )
    with zipfile.ZipFile(target_path, mode="w") as archive:
        archive.writestr("META-INF/container.xml", container_xml)
        archive.writestr("book/pkg.opf", opf_xml)
        archive.writestr("book/part1.xhtml", part1)
        archive.writestr("book/part2.xhtml", part2)
    return target_path


def test_purify_utf8_and_bom_files(tmp_path: Path) -> None:
    txt_path = tmp_path / "story_utf8.txt"
    txt_path.write_bytes(_SAMPLE_TRADITIONAL.encode("utf-8"))
    result_utf8 = purify_source_file(txt_path)

    assert result_utf8.detected_encoding == "utf-8"
    assert "\r" not in result_utf8.purified_text
    assert "\u200b" not in result_utf8.purified_text
    assert result_utf8.char_count == len(result_utf8.purified_text)

    md_path = tmp_path / "story_bom.md"
    md_path.write_bytes(_SAMPLE_TRADITIONAL.encode("utf-8-sig"))
    result_bom = purify_source_file(md_path)

    assert result_bom.detected_encoding == "utf-8-sig"
    assert not result_bom.purified_text.startswith("\ufeff")


def test_purify_legacy_encodings_without_gb18030_collision(tmp_path: Path) -> None:
    big5_path = tmp_path / "legacy_big5.txt"
    big5_path.write_bytes(_SAMPLE_TRADITIONAL.replace("\u200b", "").encode("big5"))
    doc_big5 = purify_source_file(big5_path)
    assert doc_big5.detected_encoding == "big5"
    assert "《山海紀行》" in doc_big5.purified_text

    cp950_path = tmp_path / "legacy_cp950.txt"
    cp950_path.write_bytes(_SAMPLE_CP950.encode("cp950"))
    doc_cp950 = purify_source_file(cp950_path)
    assert doc_cp950.detected_encoding == "cp950"
    assert "長廊裏" in doc_cp950.purified_text

    gb_path = tmp_path / "legacy_gb18030.txt"
    gb_path.write_bytes(_SAMPLE_SIMPLIFIED.encode("gb18030"))
    doc_gb = purify_source_file(gb_path)
    assert doc_gb.detected_encoding == "gb18030"
    assert "《山海纪行》" in doc_gb.purified_text


def test_purify_docx_and_epub_containers(tmp_path: Path) -> None:
    docx_path = _create_sample_docx(
        tmp_path / "draft.docx",
        (
            "第一回 容器解包",
            "這段測試文字用來驗證零外部套件解包引擎能正確還原段落與換行，",
            "並確保解包後的繁體中文正文總字數超過最小門檻五十個字元。",
        ),
    )
    doc_docx = purify_source_file(docx_path)
    assert doc_docx.detected_encoding == "utf-8"
    assert "第一回 容器解包\n這段測試文字" in doc_docx.purified_text

    epub_path = _create_sample_epub(tmp_path / "draft.epub")
    doc_epub = purify_source_file(epub_path)
    assert "SKIP_META" not in doc_epub.purified_text
    assert "margin:0" not in doc_epub.purified_text
    assert "var skip" not in doc_epub.purified_text
    assert doc_epub.purified_text.index("楔子") < doc_epub.purified_text.index(
        "正文開始"
    )


def test_purify_fail_fast_guards(tmp_path: Path) -> None:
    with pytest.raises(UnsupportedFormatError):
        purify_source_file(tmp_path / "absent.txt")

    pdf_path = tmp_path / "manual.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")
    with pytest.raises(UnsupportedFormatError):
        purify_source_file(pdf_path)

    fake_docx = tmp_path / "broken.docx"
    fake_docx.write_text("plain text disguised as docx", encoding="utf-8")
    with pytest.raises(ArchiveCorruptedError):
        purify_source_file(fake_docx)

    bad_bytes = tmp_path / "garbled.txt"
    bad_bytes.write_bytes(bytes(range(128, 256)) * 4)
    with pytest.raises(GarbledTextError):
        purify_source_file(bad_bytes)

    tiny_path = tmp_path / "short.txt"
    tiny_path.write_text("字數不足。", encoding="utf-8")
    with pytest.raises(EmptyContentError):
        purify_source_file(tiny_path)

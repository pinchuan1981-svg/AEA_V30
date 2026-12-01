from __future__ import annotations

import codecs
import posixpath
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Final
from urllib.parse import unquote

from app.contracts import (
    ALLOWED_SOURCE_EXTENSIONS,
    EPUB_IGNORED_TAGS,
    INVALID_CONTROL_CHARS_PATTERN,
    LEGACY_CJK_ENCODINGS,
    MAX_CONTROL_CHAR_RATIO,
    MAX_REPLACEMENT_CHAR_RATIO,
    MIN_LEGACY_DECODE_SCORE,
    MIN_PURIFIED_CHAR_COUNT,
    UTF8_DECODING_LADDER,
    ZERO_WIDTH_CHARS_PATTERN,
    ArchiveCorruptedError,
    EmptyContentError,
    GarbledTextError,
    PurifiedDocument,
    StorageOperationError,
    UnsupportedFormatError,
)

_DOCX_DOCUMENT_MEMBER: Final[str] = "word/document.xml"
_EPUB_CONTAINER_MEMBER: Final[str] = "META-INF/container.xml"
_REPLACEMENT_CHAR: Final[str] = "\ufffd"

# HTML5 空元素無結尾標籤，必須獨立略過以免破壞非正文忽略層數計數器
_EPUB_VOID_IGNORED_TAGS: Final[frozenset[str]] = frozenset({"meta", "link"})
_EPUB_VOID_LINEBREAK_TAGS: Final[frozenset[str]] = frozenset({"br", "hr"})
_EPUB_BLOCK_TAGS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tr",
        "ul",
    }
)

_COMMON_CJK_PUNCT_CHARS: Final[frozenset[str]] = frozenset(
    "\u2014\u2018\u2019\u201c\u201d\u2026\u00b7\u2027"
)
_GARBLED_UNICODE_CATEGORIES: Final[frozenset[str]] = frozenset({"Co", "Cn", "Cs", "Cc"})


@dataclass(frozen=True)
class _DecodedPayload:
    """內部不可變解碼結果契約。"""

    encoding: str
    text: str


@dataclass(frozen=True)
class _LegacyCandidate:
    """傳統東亞編碼競速評分候選結果。"""

    encoding: str
    text: str
    score: float


# ------------------------------------------------------------------------------
# 1. 入口邊界核驗 (Fail-Fast)
# ------------------------------------------------------------------------------


def validate_source_file_path(source_path: Path) -> Path:
    """驗證來源檔案存在性、實體檔案屬性與副檔名白名單。"""
    if not source_path.exists():
        raise UnsupportedFormatError(f"來源檔案不存在：{source_path}")
    if not source_path.is_file():
        raise UnsupportedFormatError(f"來源路徑非實體檔案：{source_path}")

    extension = source_path.suffix.lower()
    if extension not in ALLOWED_SOURCE_EXTENSIONS:
        allowed_list = ", ".join(sorted(ALLOWED_SOURCE_EXTENSIONS))
        raise UnsupportedFormatError(
            f"不支援的檔案副檔名 '{extension}'，僅允許：{allowed_list}"
        )
    return source_path


def _validate_zip_container(source_path: Path) -> None:
    """在開啟壓縮容器前先核驗魔數，攔截損毀檔或改名偽裝之舊版格式。"""
    if not zipfile.is_zipfile(source_path):
        raise ArchiveCorruptedError(
            f"檔案非有效 ZIP 容器，可能已損毀或為偽裝副檔名：{source_path.name}"
        )


def _read_source_bytes(source_path: Path) -> bytes:
    """讀取本地來源檔案原始位元組，將底層 I/O 錯誤轉為領域例外。"""
    try:
        return source_path.read_bytes()
    except OSError as exc:
        raise StorageOperationError(
            f"無法讀取來源檔案 '{source_path.name}'：{exc}"
        ) from exc


# ------------------------------------------------------------------------------
# 2. 智慧編碼階梯與防 gb18030 吞噬 big5 演算法
# ------------------------------------------------------------------------------


def _score_decoded_readability(text: str) -> float:
    """依據 Unicode 區塊與字元類別計算解碼可讀性分數，不依賴任何中文字庫。"""
    if not text:
        return 0.0

    good_score = 0.0
    penalty = 0.0

    for char in text:
        code_point = ord(char)
        if char in "\n\r\t " or 0x4E00 <= code_point <= 0x9FFF:
            good_score += 1.0
        elif (
            0x3000 <= code_point <= 0x303F
            or 0xFF01 <= code_point <= 0xFF5E
            or char in _COMMON_CJK_PUNCT_CHARS
        ):
            good_score += 1.2
        elif 0x20 <= code_point <= 0x7E:
            good_score += 0.9
        elif char == _REPLACEMENT_CHAR:
            penalty += 5.0
        else:
            category = unicodedata.category(char)
            if category in _GARBLED_UNICODE_CATEGORIES:
                penalty += 4.0
            elif 0x3400 <= code_point <= 0x4DBF or 0x20000 <= code_point <= 0x323AF:
                good_score += 0.25
            else:
                penalty += 1.5

    raw_ratio = (good_score - penalty) / len(text)
    return min(1.0, max(0.0, raw_ratio))


def _try_decode_utf8(raw_bytes: bytes) -> _DecodedPayload | None:
    """優先嘗試嚴格 UTF-8 解碼，並依 BOM 標記精準區分 utf-8-sig 與 utf-8。"""
    has_bom = raw_bytes.startswith(codecs.BOM_UTF8)
    ordered_encodings = (
        UTF8_DECODING_LADDER
        if has_bom
        else tuple(enc for enc in UTF8_DECODING_LADDER if enc != "utf-8-sig")
    )

    for encoding in ordered_encodings:
        try:
            decoded_text = raw_bytes.decode(encoding, errors="strict")
            return _DecodedPayload(encoding=encoding, text=decoded_text)
        except UnicodeDecodeError:
            continue
    return None


def _expand_legacy_encoding_candidates() -> tuple[str, ...]:
    """展開傳統東亞編碼清單，於 big5 後緊接補入 cp950 以相容台灣常見擴充字元。"""
    expanded: list[str] = []
    for encoding in LEGACY_CJK_ENCODINGS:
        expanded.append(encoding)
        if encoding.lower() == "big5" and "cp950" not in LEGACY_CJK_ENCODINGS:
            expanded.append("cp950")
    return tuple(expanded)


def _evaluate_legacy_encoding(
    raw_bytes: bytes,
    encoding: str,
) -> _LegacyCandidate | None:
    """評估單一傳統編碼之解碼品質；嚴格解碼失敗時僅於替換率安全內允許降級評分。"""
    try:
        decoded_text = raw_bytes.decode(encoding, errors="strict")
    except UnicodeDecodeError:
        decoded_text = raw_bytes.decode(encoding, errors="replace")
        if not decoded_text:
            return None
        replacement_ratio = decoded_text.count(_REPLACEMENT_CHAR) / len(decoded_text)
        if replacement_ratio > MAX_REPLACEMENT_CHAR_RATIO:
            return None

    score = _score_decoded_readability(decoded_text)
    if score < MIN_LEGACY_DECODE_SCORE:
        return None
    return _LegacyCandidate(encoding=encoding, text=decoded_text, score=score)


def decode_text_bytes(raw_bytes: bytes) -> _DecodedPayload:
    """執行智慧編碼階梯解碼，透過可讀性競速防止 gb18030 吞噬 big5。"""
    if not raw_bytes:
        return _DecodedPayload(encoding="utf-8", text="")

    utf8_payload = _try_decode_utf8(raw_bytes)
    if utf8_payload is not None:
        return utf8_payload

    # gb18030 為超集編碼，幾乎能對任意 Big5 位元組嚴格解碼成私用區亂碼，
    # 故必須並行評分所有傳統候選編碼，取可讀性最高者而非先成功者。
    candidates: list[_LegacyCandidate] = []
    for encoding in _expand_legacy_encoding_candidates():
        candidate = _evaluate_legacy_encoding(raw_bytes, encoding)
        if candidate is not None:
            candidates.append(candidate)

    if not candidates:
        raise GarbledTextError("無法以合法 UTF-8 或繁簡中文編碼解碼來源文本。")

    best_candidate = max(candidates, key=lambda item: item.score)
    return _DecodedPayload(encoding=best_candidate.encoding, text=best_candidate.text)


# ------------------------------------------------------------------------------
# 3. 多格式零外部套件無損解包層 (.txt / .md / .docx / .epub)
# ------------------------------------------------------------------------------


def extract_plain_text(source_path: Path) -> _DecodedPayload:
    """解包純文字或 Markdown 來源檔案。"""
    raw_bytes = _read_source_bytes(source_path)
    return decode_text_bytes(raw_bytes)


def _local_xml_tag(tag_name: str) -> str:
    """剝除 ElementTree 節點名稱中之 XML 命名空間前綴。"""
    if "}" in tag_name:
        return tag_name.rsplit("}", maxsplit=1)[1]
    return tag_name


def _extract_docx_paragraph_text(paragraph_element: ET.Element) -> str:
    """依文件原始節點順序抽取單一 Word 段落之文字、製表符與軟換行。"""
    fragments: list[str] = []
    for element in paragraph_element.iter():
        local_name = _local_xml_tag(element.tag)
        if local_name == "t" and element.text:
            fragments.append(element.text)
        elif local_name == "tab":
            fragments.append("\t")
        elif local_name in {"br", "cr"}:
            fragments.append("\n")
    return "".join(fragments)


def extract_docx_text(source_path: Path) -> _DecodedPayload:
    """零外部套件解包 .docx 壓縮容器內之 word/document.xml 正文。"""
    _validate_zip_container(source_path)

    try:
        with zipfile.ZipFile(source_path, mode="r") as archive:
            if _DOCX_DOCUMENT_MEMBER not in archive.namelist():
                raise ArchiveCorruptedError(
                    f"DOCX 缺少核心正文檔 {_DOCX_DOCUMENT_MEMBER}：{source_path.name}"
                )
            xml_bytes = archive.read(_DOCX_DOCUMENT_MEMBER)
    except zipfile.BadZipFile as exc:
        raise ArchiveCorruptedError(f"DOCX 壓縮結構損毀：{source_path.name}") from exc
    except OSError as exc:
        raise StorageOperationError(
            f"讀取 DOCX 檔案失敗 '{source_path.name}'：{exc}"
        ) from exc

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ArchiveCorruptedError(
            f"DOCX 正文 XML 語法損毀：{source_path.name}"
        ) from exc

    paragraphs = [
        _extract_docx_paragraph_text(element)
        for element in root.iter()
        if _local_xml_tag(element.tag) == "p"
    ]
    return _DecodedPayload(encoding="utf-8", text="\n".join(paragraphs))


class _EpubHtmlTextExtractor(HTMLParser):
    """純標準庫 EPUB XHTML 文本抽取器，自動略過非正文標籤並保留區塊換行。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignored_depth: int = 0
        self._segments: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        del attrs
        normalized_tag = tag.lower()
        if normalized_tag in _EPUB_VOID_IGNORED_TAGS:
            return
        if normalized_tag in EPUB_IGNORED_TAGS:
            self._ignored_depth += 1
            return
        if self._ignored_depth == 0 and normalized_tag in _EPUB_VOID_LINEBREAK_TAGS:
            self._segments.append("\n")

    def handle_endtag(self, tag: str) -> None:
        normalized_tag = tag.lower()
        if normalized_tag in _EPUB_VOID_IGNORED_TAGS:
            return
        if normalized_tag in EPUB_IGNORED_TAGS:
            if self._ignored_depth > 0:
                self._ignored_depth -= 1
            return
        if self._ignored_depth == 0 and normalized_tag in _EPUB_BLOCK_TAGS:
            self._segments.append("\n")

    def handle_data(self, data: str) -> None:
        if self._ignored_depth == 0 and data:
            self._segments.append(data)

    def extract_text(self) -> str:
        """回傳組裝完成之章節純文本。"""
        return "".join(self._segments)


def _extract_epub_opf_path(archive: zipfile.ZipFile, filename: str) -> str:
    """解析 EPUB 之 META-INF/container.xml 並定位 OPF 封裝清單路徑。"""
    if _EPUB_CONTAINER_MEMBER not in archive.namelist():
        raise ArchiveCorruptedError(f"EPUB 缺少 {_EPUB_CONTAINER_MEMBER}：{filename}")

    try:
        container_root = ET.fromstring(archive.read(_EPUB_CONTAINER_MEMBER))
    except ET.ParseError as exc:
        raise ArchiveCorruptedError(f"EPUB 容器設定 XML 損毀：{filename}") from exc

    for element in container_root.iter():
        if _local_xml_tag(element.tag) == "rootfile":
            full_path = element.attrib.get("full-path", "").strip()
            if full_path:
                return posixpath.normpath(unquote(full_path))

    raise ArchiveCorruptedError(f"EPUB 容器未宣告有效 OPF 路徑：{filename}")


def _resolve_epub_member_path(opf_dir: str, relative_href: str) -> str:
    """將 OPF 內之相對章節路徑正規化為 ZIP 成員路徑。"""
    decoded_href = unquote(relative_href).split("#", maxsplit=1)[0]
    joined_path = posixpath.join(opf_dir, decoded_href) if opf_dir else decoded_href
    return posixpath.normpath(joined_path).lstrip("/")


def _extract_epub_spine_members(
    archive: zipfile.ZipFile,
    opf_path: str,
    filename: str,
) -> tuple[str, ...]:
    """依 OPF 之 manifest 與 spine 宣告順序解析全書閱讀章節清單。"""
    available_members = set(archive.namelist())
    if opf_path not in available_members:
        raise ArchiveCorruptedError(
            f"EPUB 缺少宣告之 OPF 檔案 '{opf_path}'：{filename}"
        )

    try:
        opf_root = ET.fromstring(archive.read(opf_path))
    except ET.ParseError as exc:
        raise ArchiveCorruptedError(f"EPUB OPF XML 損毀：{filename}") from exc

    manifest_map: dict[str, str] = {}
    spine_idrefs: list[str] = []

    for element in opf_root.iter():
        local_name = _local_xml_tag(element.tag)
        if local_name == "item":
            item_id = element.attrib.get("id", "").strip()
            item_href = element.attrib.get("href", "").strip()
            if item_id and item_href:
                manifest_map[item_id] = item_href
        elif local_name == "itemref":
            idref = element.attrib.get("idref", "").strip()
            if idref:
                spine_idrefs.append(idref)

    opf_dir = posixpath.dirname(opf_path)
    resolved_members: list[str] = []
    for idref in spine_idrefs:
        href = manifest_map.get(idref)
        if not href:
            continue
        member_path = _resolve_epub_member_path(opf_dir, href)
        if member_path in available_members:
            resolved_members.append(member_path)

    if not resolved_members:
        raise ArchiveCorruptedError(f"EPUB spine 未對應任何可讀取之正文檔：{filename}")
    return tuple(resolved_members)


def _extract_xhtml_chapter_text(chapter_bytes: bytes) -> str:
    """解碼單一 EPUB XHTML 章節並剝離標籤與非正文區段。"""
    decoded_chapter = decode_text_bytes(chapter_bytes)
    parser = _EpubHtmlTextExtractor()
    parser.feed(decoded_chapter.text)
    parser.close()
    return parser.extract_text()


def extract_epub_text(source_path: Path) -> _DecodedPayload:
    """零外部套件依 spine 順序無損解包 .epub 電子書全文。"""
    _validate_zip_container(source_path)

    try:
        with zipfile.ZipFile(source_path, mode="r") as archive:
            opf_path = _extract_epub_opf_path(archive, source_path.name)
            spine_members = _extract_epub_spine_members(
                archive,
                opf_path,
                source_path.name,
            )
            chapter_texts = [
                _extract_xhtml_chapter_text(archive.read(member))
                for member in spine_members
            ]
    except zipfile.BadZipFile as exc:
        raise ArchiveCorruptedError(f"EPUB 壓縮結構損毀：{source_path.name}") from exc
    except OSError as exc:
        raise StorageOperationError(
            f"讀取 EPUB 檔案失敗 '{source_path.name}'：{exc}"
        ) from exc

    return _DecodedPayload(encoding="utf-8", text="\n\n".join(chapter_texts))


def _dispatch_format_extraction(source_path: Path) -> _DecodedPayload:
    """依已驗證副檔名分派對應之無損解包函式。"""
    extension = source_path.suffix.lower()
    if extension in {".txt", ".md"}:
        return extract_plain_text(source_path)
    if extension == ".docx":
        return extract_docx_text(source_path)
    if extension == ".epub":
        return extract_epub_text(source_path)
    raise UnsupportedFormatError(f"未註冊解包器之副檔名：{extension}")


# ------------------------------------------------------------------------------
# 4. 純物理清洗與亂碼熔斷層 (Pure Functions)
# ------------------------------------------------------------------------------


def _validate_garble_thresholds(raw_text: str) -> None:
    """檢查替換字元與非法控制碼比例，超標時立即觸發亂碼熔斷。"""
    if not raw_text:
        return

    total_length = len(raw_text)
    replacement_ratio = raw_text.count(_REPLACEMENT_CHAR) / total_length
    if replacement_ratio > MAX_REPLACEMENT_CHAR_RATIO:
        raise GarbledTextError(
            f"替換字元比例 {replacement_ratio:.4%} 超過安全門檻 "
            f"{MAX_REPLACEMENT_CHAR_RATIO:.4%}，已熔斷處理。"
        )

    control_char_count = len(INVALID_CONTROL_CHARS_PATTERN.findall(raw_text))
    control_ratio = control_char_count / total_length
    if control_ratio > MAX_CONTROL_CHAR_RATIO:
        raise GarbledTextError(
            f"非法控制碼比例 {control_ratio:.4%} 超過安全門檻 "
            f"{MAX_CONTROL_CHAR_RATIO:.4%}，已熔斷處理。"
        )


def normalize_physical_text(raw_text: str) -> str:
    """執行純物理字元清洗：亂碼核驗、UTF-8 NFC、統一換行與零寬度控制碼移除。"""
    _validate_garble_thresholds(raw_text)
    normalized = unicodedata.normalize("NFC", raw_text)
    unified_newlines = normalized.replace("\r\n", "\n").replace("\r", "\n")
    without_zero_width = ZERO_WIDTH_CHARS_PATTERN.sub("", unified_newlines)
    return INVALID_CONTROL_CHARS_PATTERN.sub("", without_zero_width)


def _validate_minimum_content(purified_text: str) -> None:
    """確認純淨化後有效字元數達最小門檻，阻擋空白或無效殘檔進入引擎。"""
    effective_length = len(purified_text.strip())
    if effective_length < MIN_PURIFIED_CHAR_COUNT:
        raise EmptyContentError(
            f"解包純淨化後有效字數僅 {effective_length} 字，"
            f"低於最小合法門檻 {MIN_PURIFIED_CHAR_COUNT} 字。"
        )


# ------------------------------------------------------------------------------
# 5. 高階調度入口 (Single Level of Abstraction)
# ------------------------------------------------------------------------------


def purify_source_file(source_path: Path | str) -> PurifiedDocument:
    """高階入口：執行邊界核驗、多格式無損解包、純物理清洗並封裝不可變契約。"""
    validated_path = validate_source_file_path(Path(source_path))
    decoded_payload = _dispatch_format_extraction(validated_path)
    purified_text = normalize_physical_text(decoded_payload.text)
    _validate_minimum_content(purified_text)

    return PurifiedDocument(
        source_filename=validated_path.name,
        detected_encoding=decoded_payload.encoding,
        purified_text=purified_text,
        char_count=len(purified_text),
    )

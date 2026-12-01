# AI使用聲明
本專案從code到README.md都是依靠Gemini 4 Neon跟Gemin 4 hydrogen完成，敝人只負責提供落地用的基礎概念與使用邊界等非程式碼的設計。如果有任何與程式碼相關的問題，請恕本人只能依靠AI來協助回答。

另外，敝人無法保證資安方面的防護設計，如果是在敝人帳號(pinchuan1981-svg)外的github帳號看到或者在其他網站看到，請盡量不要
下載，敝人無法對不在敝人github帳號外的來源的程式資安防護背書。

# AI 小說純機械標號校正系統 V30（單機個人版）

本地端執行的繁體中文小說標點自動校正工具。採用**零 LLM、零人工介入、全文無切塊**的純機械確定性規則引擎，支援多格式無損解包、7 大標點錯誤統計排行，以及前後語境微切片 JSONL 匯出。

> **適用範圍提醒**：本系統專為**現代繁體中文小說正文**設計。請勿用於程式碼檔案、CSV 表格或純技術手冊，以免觸發標點誤判。
> 
> **非完全校正聲明**：本系統只能做到部分校正，需要人工判斷的複雜標點符號規則無法透過本系統完成，使用本系統校正後的文稿依然需要人工校正

---

## 核心特色

* **多格式零外部套件解包**：僅依賴 Python 標準庫支援 `.txt`、`.md`、`.docx` 與 `.epub`（依書脊 `spine` 順序還原正文並過濾樣式與腳本）[cite: 2, 7]。
* **智慧編碼階梯與防亂碼熔斷**：自動識別 `UTF-8`、`UTF-8-SIG`、`Big5`、`CP950` 與 `GB18030`，透過字元可讀性評分防止 `GB18030` 誤吞 `Big5` 繁體文本，並在偵測到損毀或亂碼時立即熔斷[cite: 2, 7]。
* **24 項原子標點規則與語法遮罩**：行級隔離分隔線、遮罩網址/Email/版本號/程式碼括號後，依序執行 7 大類別共 24 項確定性標點修正（含全書共現書名號驗證）[cite: 2, 3]。
* **全本地 Web UI 與微切片抽檢**：提供單頁操作介面一鍵上傳與下載 UTF-8 定稿，並將修正統計與前後各 40 字語境微切片存入本地 PostgreSQL，支援依類別匯出 `.jsonl` 供外部 AI 抽檢[cite: 2, 4]。

---

## 專案結構

```text
AEA_V30/
├── app/
│   ├── __init__.py
│   ├── contracts.py      # 組態常數、7 類 Enum、24 規則註冊表與不可變資料契約
│   ├── purifier.py       # 多格式無損解包、編碼階梯與純物理清洗引擎
│   ├── punctuator.py     # 無切塊 24 原子規則標點引擎與微切片抽取器
│   ├── repository.py     # PostgreSQL 雙表存取層（原子累加、排行查詢、JSONL 串流）
│   └── main.py           # FastAPI 管線調度、RESTful API 與靜態頁面託管
├── static/
│   └── index.html        # 單機版 Local Web UI
├── tests/
│   ├── test_purifier.py  # 解包、編碼與異常熔斷回歸測試
│   └── test_punctuator.py# 24 項原子規則與邊界反例參數化測試
├── schema.sql            # PostgreSQL 雙表建置與 7 類初始化 DDL
├── pyproject.toml        # ruff / mypy / pytest 品管設定
├── requirements.txt      # Python 依賴套件清單
└── .env.example          # 資料庫連線環境變數範本
```

---

## 快速啟動

### 1. 建立虛擬環境並安裝套件（需 Python 3.11+）
```bash
python -m venv .venv
# Windows PowerShell 啟動虛擬環境：
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

### 2. 初始化 PostgreSQL 資料庫
建立名為 `ai_editor_v30` 的資料庫並匯入建表腳本：
```bash
psql -U postgres -d ai_editor_v30 -f schema.sql
```
系統預設連線字串為 `postgresql+psycopg://postgres:postgres@127.0.0.1:5432/ai_editor_v30`[cite: 6]。若本機使用自訂帳號密碼，請設定環境變數覆寫：
```bash
# Windows PowerShell 範例：
$env:EDITOR_V30_DATABASE_URL="postgresql+psycopg://postgres:your_password@127.0.0.1:5432/ai_editor_v30"
```

### 3. 啟動本地服務
```bash
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```
啟動後在瀏覽器開啟 `http://127.0.0.1:8000/` 即可使用操作介面（Swagger API 文件位於 `http://127.0.0.1:8000/docs`）[cite: 2, 4]。

---

## 品管與自動化測試

```bash
python -m ruff check app/ tests/
python -m mypy app/ tests/
python -m pytest -v
```

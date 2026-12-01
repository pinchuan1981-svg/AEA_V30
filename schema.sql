-- AI_Editor_Assistant_V30_Personal PostgreSQL Schema DDL
-- 僅維護兩張核心資料表：七大類別累計統計表與微切片修正紀錄表（絕不儲存小說全文）

CREATE TABLE IF NOT EXISTS rule_category_stats (
    rule_category VARCHAR(64) PRIMARY KEY,
    total_count BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ck_rule_category_stats_non_negative CHECK (total_count >= 0)
);

CREATE TABLE IF NOT EXISTS correction_micro_slices (
    id BIGSERIAL PRIMARY KEY,
    rule_id VARCHAR(16) NOT NULL,
    rule_category VARCHAR(64) NOT NULL,
    line_number INTEGER NOT NULL,
    global_char_pos INTEGER NOT NULL,
    before_context TEXT NOT NULL,
    original_span TEXT NOT NULL,
    corrected_span TEXT NOT NULL,
    after_context TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT fk_micro_slices_rule_category
        FOREIGN KEY (rule_category)
        REFERENCES rule_category_stats (rule_category)
        ON UPDATE RESTRICT
        ON DELETE RESTRICT,
    CONSTRAINT ck_micro_slices_line_positive CHECK (line_number >= 1),
    CONSTRAINT ck_micro_slices_pos_positive CHECK (global_char_pos >= 1)
);

CREATE INDEX IF NOT EXISTS idx_micro_slices_category_id
    ON correction_micro_slices (rule_category, id);

INSERT INTO rule_category_stats (rule_category, total_count)
VALUES
    ('CJK_SANDWICH_PUNCT', 0),
    ('MIDDLE_DOT_NORM', 0),
    ('REC_ELLIPSIS', 0),
    ('DUPLICATE_PAUSE_PUNCT', 0),
    ('REC_CJK_BRACKET', 0),
    ('CORPUS_VERIFIED_BOOK_TITLE', 0),
    ('REC_CJK_FULLWIDTH_SPACE', 0)
ON CONFLICT (rule_category) DO NOTHING;
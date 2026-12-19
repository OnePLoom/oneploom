-- 범위에 동의하면 기록을 만들고, 첫 원고 제출 뒤에는 같은 판본에서 검토를 이어 간다.
CREATE TABLE requirement_analyses (
    analysis_id INTEGER PRIMARY KEY,
    recheck_of INTEGER REFERENCES requirement_analyses(analysis_id)
        CHECK (recheck_of IS NULL OR (recheck_of > 0 AND recheck_of < analysis_id)),
    input_ref TEXT UNIQUE NOT NULL CHECK (length(input_ref) = 64),
    source_ref TEXT NOT NULL CHECK (length(source_ref) = 64),
    model_id TEXT NOT NULL CHECK (length(model_id) > 0),
    model_name TEXT NOT NULL CHECK (length(model_name) > 0),
    effort TEXT,
    attempts INTEGER NOT NULL DEFAULT 1 CHECK (attempts > 0),
    approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    workspace TEXT CHECK (workspace IS NULL OR length(workspace) = 64),
    pending_scope TEXT,
    scope_sha256 TEXT CHECK (scope_sha256 IS NULL OR length(scope_sha256) = 64),
    documents_requested INTEGER NOT NULL DEFAULT 0 CHECK (documents_requested IN (0, 1)),
    review_open INTEGER NOT NULL DEFAULT 0 CHECK (review_open IN (0, 1)),
    candidate TEXT,
    result_sha256 TEXT,
    received_at TEXT,
    review_revision INTEGER NOT NULL DEFAULT 0 CHECK (review_revision >= 0),
    feedback TEXT,
    review_ref TEXT,
    CHECK ((pending_scope IS NULL AND scope_sha256 IS NULL)
        OR (pending_scope IS NOT NULL AND scope_sha256 IS NOT NULL AND workspace IS NOT NULL AND candidate IS NULL)),
    CHECK ((review_revision = 0 AND feedback IS NULL AND review_ref IS NULL)
        OR (review_revision > 0 AND candidate IS NOT NULL AND feedback IS NOT NULL
            AND review_ref IS NOT NULL AND length(review_ref) = 64)),
    CHECK ((candidate IS NULL AND result_sha256 IS NULL AND received_at IS NULL)
        OR (candidate IS NOT NULL AND result_sha256 IS NOT NULL AND length(result_sha256) = 64 AND received_at IS NOT NULL))
);

CREATE INDEX requirement_reviews ON requirement_analyses(workspace, review_open, analysis_id);
CREATE INDEX requirement_analyses_by_source ON requirement_analyses(source_ref);

-- 직접 선택한 결정 문서와 커밋 설명의 위치를 한 번만 전달한다. 선택한 원문은 기록하지 않는다.
CREATE TABLE document_analyses (
    analysis_id INTEGER NOT NULL REFERENCES requirement_analyses(analysis_id),
    unit INTEGER NOT NULL CHECK (unit > 0),
    input_ref TEXT NOT NULL CHECK (length(input_ref) = 64),
    candidate TEXT NOT NULL,
    result_sha256 TEXT NOT NULL CHECK (length(result_sha256) = 64),
    received_at TEXT NOT NULL,
    PRIMARY KEY (analysis_id, unit)
);

-- 연결이나 대화가 바뀌면 이전 동의를 사용하지 않는다. 모델은 Codex에서 확인한다.
CREATE TABLE reconstruction_chats (
    thread_key TEXT PRIMARY KEY NOT NULL CHECK (length(thread_key) = 64),
    revision INTEGER NOT NULL CHECK (revision >= 0),
    approved_policy TEXT NOT NULL CHECK (length(approved_policy) = 64)
);

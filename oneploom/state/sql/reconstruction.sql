-- 같은 동의에 대한 중복 전송을 막는다. 응답을 확인하기 전에는 실행 여부를 단정할 수 없다.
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

-- 0은 문서 선별이다. 양수는 선별 결과를 원문 경로별로 합친 문서의 첫 대상 번호다.
CREATE TABLE document_analyses (
    analysis_id INTEGER NOT NULL REFERENCES requirement_analyses(analysis_id),
    unit INTEGER NOT NULL CHECK (unit >= 0),
    input_ref TEXT NOT NULL CHECK (length(input_ref) = 64),
    attempts INTEGER NOT NULL DEFAULT 1 CHECK (attempts > 0),
    approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    candidate TEXT,
    result_sha256 TEXT,
    received_at TEXT,
    document_count INTEGER CHECK (document_count IS NULL OR (unit = 0 AND document_count >= 0)),
    PRIMARY KEY (analysis_id, unit),
    CHECK ((unit = 0 AND candidate IS NOT NULL) = (document_count IS NOT NULL)),
    CHECK ((candidate IS NULL AND result_sha256 IS NULL AND received_at IS NULL)
        OR (candidate IS NOT NULL AND result_sha256 IS NOT NULL AND length(result_sha256) = 64 AND received_at IS NOT NULL))
);

-- 큰 요청의 검증된 조각만 임시 보관한다. 부모 후보가 확정되는 트랜잭션에서 함께 정리한다.
CREATE TABLE reconstruction_parts (
    analysis_id INTEGER NOT NULL REFERENCES requirement_analyses(analysis_id),
    unit INTEGER NOT NULL CHECK (unit >= -1),
    part INTEGER NOT NULL CHECK (part >= 1),
    total INTEGER NOT NULL CHECK (total >= part AND total > 1),
    input_ref TEXT NOT NULL CHECK (length(input_ref) = 64),
    result TEXT,
    result_sha256 TEXT,
    pause_requested INTEGER NOT NULL DEFAULT 0 CHECK (pause_requested IN (0, 1)),
    PRIMARY KEY (analysis_id, unit, part),
    CHECK ((result IS NULL AND result_sha256 IS NULL)
        OR (result IS NOT NULL AND result_sha256 IS NOT NULL AND length(result_sha256) = 64))
);

-- 로컬 연결이 바뀌면 이전 대화의 모델과 동의를 사용하지 않는다.
CREATE TABLE reconstruction_chats (
    thread_key TEXT PRIMARY KEY NOT NULL CHECK (length(thread_key) = 64),
    revision INTEGER NOT NULL CHECK (revision >= 0),
    model_id TEXT,
    model TEXT,
    effort TEXT,
    approved_policy TEXT CHECK (approved_policy IS NULL OR length(approved_policy) = 64),
    CHECK ((model_id IS NULL AND model IS NULL AND effort IS NULL)
        OR (model_id IS NOT NULL AND length(model_id) > 0 AND model IS NOT NULL AND length(model) > 0))
);

-- 같은 동의에 대한 중복 전송을 막는다. 응답을 확인하기 전에는 실행 여부를 단정할 수 없다.
CREATE TABLE requirement_analyses (
    input_ref TEXT PRIMARY KEY NOT NULL CHECK (length(input_ref) = 64),
    approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    candidate TEXT,
    result_sha256 TEXT,
    received_at TEXT,
    CHECK ((candidate IS NULL AND result_sha256 IS NULL AND received_at IS NULL)
        OR (candidate IS NOT NULL AND result_sha256 IS NOT NULL AND length(result_sha256) = 64 AND received_at IS NOT NULL))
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

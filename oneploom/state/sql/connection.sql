-- 기존 상태 DB 안의 현용 연결. DB 전체의 생성/갱신 스크립트가 아니다.
-- metadata는 공통 DB 식별 관계이며 변경 이력과 승인은 기존 기록 관계가 소유한다.
CREATE TABLE current_connection (
    singleton INTEGER NOT NULL PRIMARY KEY CHECK (singleton = 1),
    project_id TEXT NOT NULL CHECK (typeof(project_id) = 'text' AND length(trim(project_id)) > 0),
    project_root TEXT NOT NULL CHECK (typeof(project_root) = 'text' AND length(trim(project_root)) > 0),
    revision INTEGER NOT NULL CHECK (typeof(revision) = 'integer' AND revision >= 0),
    wiki_path TEXT CHECK (wiki_path IS NULL OR (typeof(wiki_path) = 'text' AND length(trim(wiki_path)) > 0)),
    codex_path TEXT CHECK (codex_path IS NULL OR (typeof(codex_path) = 'text' AND length(trim(codex_path)) > 0)),
    launch_args TEXT CHECK (launch_args IS NULL OR typeof(launch_args) = 'text'),
    launch_context TEXT CHECK (launch_context IS NULL OR
        (typeof(launch_context) = 'text' AND length(launch_context) = 64 AND launch_context NOT GLOB '*[^0-9a-f]*')),
    project_identity TEXT NOT NULL CHECK (typeof(project_identity) = 'text' AND
        length(project_identity) = 64 AND project_identity NOT GLOB '*[^0-9a-f]*'),
    CHECK ((launch_args IS NULL) = (launch_context IS NULL)),
    FOREIGN KEY (singleton) REFERENCES metadata(singleton)
);

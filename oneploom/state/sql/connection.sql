-- 기존 상태 DB 안의 현용 연결. DB 전체의 생성/갱신 스크립트가 아니다.
-- metadata는 공통 DB 식별 관계이며 변경 이력과 승인은 기존 기록 관계가 소유한다.
CREATE TABLE current_connection (
    singleton INTEGER NOT NULL PRIMARY KEY CHECK (singleton = 1),
    project_id TEXT NOT NULL CHECK (typeof(project_id) = 'text' AND length(trim(project_id)) > 0),
    project_root TEXT NOT NULL CHECK (typeof(project_root) = 'text' AND length(trim(project_root)) > 0),
    revision INTEGER NOT NULL CHECK (typeof(revision) = 'integer' AND revision >= 0),
    wiki_path TEXT CHECK (wiki_path IS NULL OR (typeof(wiki_path) = 'text' AND length(trim(wiki_path)) > 0)),
    codex_path TEXT CHECK (codex_path IS NULL OR (typeof(codex_path) = 'text' AND length(trim(codex_path)) > 0)),
    project_identity TEXT NOT NULL CHECK (typeof(project_identity) = 'text' AND
        length(project_identity) = 64 AND project_identity NOT GLOB '*[^0-9a-f]*'),
    FOREIGN KEY (singleton) REFERENCES metadata(singleton)
);

-- 최초 인계 영수증은 그때의 위치에 그대로 둔다. 확인한 이동만 현용 연결과 함께 기록한다.
CREATE TABLE project_moves (
    revision INTEGER PRIMARY KEY REFERENCES attempt_connections(after_revision) CHECK (revision > 0),
    state_path TEXT NOT NULL CHECK (length(state_path) > 0),
    catalog_pending INTEGER NOT NULL CHECK (catalog_pending IN (0, 1))
);

-- 없던 WIKI는 계획에 부모만 기록할 수 있다. 생성한 폴더의 식별은 해당 승인에만 연결한다.
CREATE TABLE wiki_creations (
    plan_id TEXT PRIMARY KEY NOT NULL,
    decision_id TEXT NOT NULL,
    wiki_identity TEXT NOT NULL CHECK (typeof(wiki_identity) = 'text' AND
        length(wiki_identity) = 64 AND wiki_identity NOT GLOB '*[^0-9a-f]*'),
    FOREIGN KEY (plan_id, decision_id) REFERENCES plan_decisions(plan_id, id)
);
CREATE TRIGGER wiki_creations_immutable BEFORE UPDATE ON wiki_creations BEGIN
    SELECT RAISE(ABORT, 'WIKI 생성 기록은 변경할 수 없습니다');
END;
CREATE TRIGGER wiki_creations_preserve BEFORE DELETE ON wiki_creations BEGIN
    SELECT RAISE(ABORT, 'WIKI 생성 기록은 삭제할 수 없습니다');
END;

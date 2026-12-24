-- 프로젝트 자산 준비의 수명. 후보/확인/파일별 관측은 기존 계획과 저장 기록이 소유한다.
CREATE TABLE harness_installations (
    task_id TEXT NOT NULL PRIMARY KEY REFERENCES tasks(id),
    plan_id TEXT NOT NULL UNIQUE REFERENCES plans(id),
    completed_at TEXT,
    -- 최초 준비 때의 등록 결과만 보존한다. 현재 목록의 포함 여부는 여기서 판정하지 않는다.
    catalog_registered INTEGER CHECK (catalog_registered IN (0, 1)),
    FOREIGN KEY (task_id,plan_id) REFERENCES plans(task_id,id)
);
CREATE TRIGGER harness_installations_owner BEFORE INSERT ON harness_installations BEGIN
    SELECT CASE WHEN NEW.completed_at IS NOT NULL OR NEW.catalog_registered IS NOT NULL OR NOT EXISTS (
        SELECT 1 FROM tasks t JOIN plans p ON p.id=NEW.plan_id AND p.task_id=t.id
        WHERE t.id=NEW.task_id AND t.current_change_plan_id=p.id
        AND json_extract(t.request_json,'$.operation')='project.install'
        AND json_extract(t.request_json,'$.component')='harness')
        THEN RAISE(ABORT, '현재 하네스 변경 계획의 준비만 등록할 수 있습니다') END;
END;
CREATE TRIGGER harness_installations_complete BEFORE UPDATE ON harness_installations BEGIN
    SELECT CASE WHEN NEW.task_id<>OLD.task_id OR NEW.plan_id<>OLD.plan_id
        OR OLD.completed_at IS NOT NULL
        OR NEW.completed_at IS NULL
        OR (NEW.catalog_registered IS NOT NULL) <> EXISTS (
            SELECT 1 FROM tasks WHERE id=NEW.task_id AND json_extract(request_json,'$.register_project')=1)
        OR EXISTS (SELECT 1 FROM changes c WHERE c.plan_id=NEW.plan_id AND NOT EXISTS (
            SELECT 1 FROM attempts a JOIN file_edits f ON f.attempt_id=a.id
            WHERE a.plan_id=c.plan_id AND f.change_id=c.change_id
            AND json_extract(f.result_json,'$.status')='applied'))
        THEN RAISE(ABORT, '하네스 자산의 실제 저장 관측을 확인해야 합니다') END;
END;
CREATE TRIGGER harness_installations_preserve BEFORE DELETE ON harness_installations BEGIN
    SELECT RAISE(ABORT, '설치 기준과 복구 기록을 보존해야 합니다');
END;

-- 팀에서 공유하는 스킬과 이 작업 사본의 사용 선택은 서로 독립적이다.
CREATE TABLE git_settings (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1))
);

-- 이 작업 사본에서 공유하지 않을 역할만 기록한다. 원격이나 자동화 선택을 바꿔도 유지한다.
CREATE TABLE git_local_only (
    role TEXT NOT NULL PRIMARY KEY CHECK (role IN ('code', 'wiki'))
);

-- PR 초안이나 인증 정보는 저장하지 않는다. 원격 호출 전에 대상 버전을 먼저 고정한다.
CREATE TABLE pr_work (
    id INTEGER PRIMARY KEY,
    targets TEXT NOT NULL UNIQUE CHECK (json_valid(targets) AND json_type(targets) = 'object'),
    issue_ref TEXT CHECK (issue_ref IS NULL OR (json_valid(issue_ref) AND json_type(issue_ref) = 'object')),
    code_number INTEGER CHECK (code_number > 0),
    wiki_number INTEGER CHECK (wiki_number > 0)
);

-- 같은 제출을 단독으로 요청해도 이전에 보낸 작업에서 결과를 먼저 확인한다.
CREATE TABLE pr_requests (
    fingerprint TEXT NOT NULL PRIMARY KEY CHECK (length(fingerprint) = 64),
    work_id INTEGER NOT NULL REFERENCES pr_work(id)
);

-- 본문과 인증 정보는 보관하지 않는다. 번호가 비어 있으면 원격 결과 확인이 먼저다.
CREATE TABLE issue_requests (
    fingerprint TEXT NOT NULL PRIMARY KEY CHECK (length(fingerprint) = 64),
    number INTEGER CHECK (number > 0)
);

-- 현재 배포 기준에는 공식 입력만 남긴다. 사용자 편집이 들어간 직전 사본은 진행 중에만 보관한다.
CREATE TABLE harness_release (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
    version TEXT NOT NULL,
    source_json TEXT NOT NULL CHECK (json_valid(source_json)),
    sha256 TEXT NOT NULL CHECK (length(sha256)=64)
);

-- 미완료 요청은 사본 하나에 하나다. 전환 중에는 직전의 기준이 계속 유효하다.
CREATE TABLE harness_updates (
    task_id TEXT NOT NULL PRIMARY KEY REFERENCES tasks(id),
    outcome TEXT CHECK (outcome IN ('applied','restored'))
);
CREATE UNIQUE INDEX one_harness_update ON harness_updates((1)) WHERE outcome IS NULL;

-- 해제가 확정된 설치만 다시 사용하지 않는다. 설치 승인, 저장 관측과 연결 이력은 남긴다.
CREATE TABLE harness_detachments (
    installation_id TEXT PRIMARY KEY NOT NULL REFERENCES harness_installations(task_id),
    task_id TEXT NOT NULL REFERENCES harness_updates(task_id)
);

CREATE TABLE harness_images (
    task_id TEXT NOT NULL REFERENCES harness_updates(task_id),
    path TEXT NOT NULL,
    original BLOB NOT NULL CHECK (typeof(original)='blob'),
    PRIMARY KEY (task_id, path)
);

CREATE TABLE harness_events (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES harness_updates(task_id),
    event TEXT NOT NULL CHECK (event IN ('apply','retry','restore','writing','written','undoing','undone',
                                      'verified','failed','cleaning','applied','restored')),
    details TEXT NOT NULL CHECK (json_valid(details) AND json_type(details)='object'),
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX harness_event_order ON harness_events(task_id,id);

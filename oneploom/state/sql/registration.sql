-- 프로젝트가 없어도 기존 tasks/plans/attempts를 사용한다. PATH를 파일로 위장하지 않는다.
CREATE TABLE command_registrations (
    task_id TEXT NOT NULL PRIMARY KEY REFERENCES tasks(id),
    plan_id TEXT NOT NULL REFERENCES plans(id),
    operation TEXT NOT NULL CHECK (operation IN ('install', 'update', 'repair', 'remove')),
    registration_root TEXT NOT NULL CHECK (length(registration_root) > 0),
    completed_at TEXT,
    detached_at TEXT,
    CHECK (detached_at IS NULL OR completed_at IS NOT NULL)
);

CREATE TABLE command_effects (
    id TEXT NOT NULL PRIMARY KEY CHECK (length(id) > 0),
    task_id TEXT NOT NULL REFERENCES command_registrations(task_id),
    attempt_id TEXT NOT NULL REFERENCES attempts(id),
    position INTEGER NOT NULL CHECK (typeof(position) = 'integer' AND position > 0),
    kind TEXT NOT NULL CHECK (kind IN ('directory', 'environment', 'file', 'path', 'cleanup', 'verification', 'detach')),
    subject TEXT NOT NULL CHECK (length(subject) > 0),
    intent_json TEXT NOT NULL CHECK (json_valid(intent_json) AND json_type(intent_json) = 'object'),
    progress_json TEXT CHECK (progress_json IS NULL OR (json_valid(progress_json) AND json_type(progress_json) = 'object')),
    result_json TEXT CHECK (result_json IS NULL OR (json_valid(result_json) AND json_type(result_json) = 'object')),
    recorded_at TEXT NOT NULL,
    UNIQUE (task_id, position),
    FOREIGN KEY (task_id, attempt_id) REFERENCES attempts(task_id, id)
);

CREATE TABLE command_path_effects (
    effect_id TEXT NOT NULL PRIMARY KEY REFERENCES command_effects(id),
    before_value TEXT,
    before_type INTEGER CHECK (before_type IS NULL OR before_type IN (1, 2)), -- winreg.REG_SZ / REG_EXPAND_SZ
    after_value TEXT,
    after_type INTEGER CHECK (after_type IS NULL OR after_type IN (1, 2)),
    CHECK ((before_value IS NULL) = (before_type IS NULL)),
    CHECK ((after_value IS NULL) = (after_type IS NULL)),
    CHECK (before_value IS NULL OR typeof(before_value) = 'text'),
    CHECK (after_value IS NULL OR typeof(after_value) = 'text')
);

-- 완료된 내부 등록 자료의 수명 종료 관측. 사용자 삭제 승인 기록과 구분한다.
CREATE TABLE command_cleanup_observations (
    id INTEGER PRIMARY KEY,
    effect_id TEXT NOT NULL REFERENCES command_effects(id),
    part TEXT NOT NULL CHECK (part IN ('before', 'environment')),
    state TEXT NOT NULL CHECK (state IN ('removed', 'retained')),
    reason TEXT,
    recorded_at TEXT NOT NULL,
    CHECK ((state='removed' AND reason IS NULL) OR (state='retained' AND reason IS NOT NULL AND length(reason)>0))
);
CREATE INDEX command_cleanup_latest ON command_cleanup_observations(effect_id,part,id);
CREATE TRIGGER command_cleanup_insert BEFORE INSERT ON command_cleanup_observations BEGIN
    SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM command_effects e JOIN command_registrations r ON r.task_id=e.task_id
        WHERE e.id=NEW.effect_id AND e.result_json IS NOT NULL AND r.detached_at IS NOT NULL
        AND ((NEW.part='before' AND e.kind IN ('file','detach')) OR (NEW.part='environment' AND e.kind='environment')))
        THEN RAISE(ABORT, '완료한 등록의 내부 자료만 정리합니다') END;
    SELECT CASE WHEN EXISTS (SELECT 1 FROM command_cleanup_observations
        WHERE effect_id=NEW.effect_id AND part=NEW.part AND state='removed')
        THEN RAISE(ABORT, '정리가 끝난 경로를 다시 정리하지 않습니다') END;
END;
CREATE TRIGGER command_cleanup_update BEFORE UPDATE ON command_cleanup_observations BEGIN
    SELECT RAISE(ABORT, '정리 관측은 새 결과로 이어 기록합니다');
END;
CREATE TRIGGER command_cleanup_preserve BEFORE DELETE ON command_cleanup_observations BEGIN
    SELECT RAISE(ABORT, '정리 관측을 삭제하지 않습니다');
END;

CREATE TRIGGER command_registration_plan BEFORE INSERT ON command_registrations BEGIN
    SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM tasks t JOIN plans p ON p.task_id=t.id
        JOIN changes c ON c.plan_id=p.id WHERE t.id=NEW.task_id AND p.id=NEW.plan_id
        AND p.kind='change' AND c.target='registration'
        AND json_extract(t.target_json,'$.kind')='command_registration'
        AND json_extract(t.target_json,'$.registration_root')=NEW.registration_root
        AND json_extract(t.request_json,'$.operation')='command.'||NEW.operation)
        THEN RAISE(ABORT, '등록 대상과 변경 계획이 다릅니다') END;
END;
CREATE TRIGGER command_registration_update BEFORE UPDATE ON command_registrations BEGIN
    SELECT CASE WHEN NEW.task_id<>OLD.task_id OR NEW.plan_id<>OLD.plan_id OR NEW.operation<>OLD.operation
        OR NEW.registration_root<>OLD.registration_root
        OR (OLD.completed_at IS NOT NULL AND NEW.completed_at IS NOT OLD.completed_at)
        OR (OLD.detached_at IS NOT NULL AND NEW.detached_at IS NOT OLD.detached_at)
        THEN RAISE(ABORT, '등록 대상과 완료 사실을 바꾸지 않습니다') END;
    SELECT CASE WHEN NEW.completed_at IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM attempts a WHERE a.task_id=NEW.task_id AND a.plan_id=NEW.plan_id
        AND a.kind='apply' AND a.state='ended' AND a.unresolved_reason IS NULL)
        THEN RAISE(ABORT, '등록 시도의 종료 확인이 필요합니다') END;
    SELECT CASE WHEN NEW.completed_at IS NOT NULL AND (
        EXISTS (SELECT 1 FROM command_effects e WHERE e.task_id=NEW.task_id AND e.kind<>'detach' AND e.result_json IS NULL)
        OR NOT EXISTS (SELECT 1 FROM command_effects e WHERE e.task_id=NEW.task_id AND e.kind='verification' AND e.result_json IS NOT NULL))
        THEN RAISE(ABORT, '필수 관측이 끝나지 않았습니다') END;
    SELECT CASE WHEN NEW.detached_at IS NOT NULL AND EXISTS (
        SELECT 1 FROM command_effects e WHERE e.task_id=NEW.task_id AND e.result_json IS NULL)
        THEN RAISE(ABORT, 'pending 해제의 관측이 필요합니다') END;
END;
CREATE TRIGGER command_effect_insert BEFORE INSERT ON command_effects BEGIN
    SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM command_registrations r JOIN attempts a ON a.task_id=r.task_id
        WHERE r.task_id=NEW.task_id AND r.completed_at IS NULL AND a.id=NEW.attempt_id
        AND a.kind='apply' AND a.plan_id=r.plan_id AND a.state IN ('prepared','running'))
        THEN RAISE(ABORT, '진행 중인 등록 시도가 필요합니다') END;
END;
CREATE TRIGGER command_effect_update BEFORE UPDATE ON command_effects BEGIN
    SELECT CASE WHEN NEW.id<>OLD.id OR NEW.task_id<>OLD.task_id OR NEW.attempt_id<>OLD.attempt_id
        OR NEW.position<>OLD.position OR NEW.kind<>OLD.kind OR NEW.subject<>OLD.subject
        OR NEW.intent_json<>OLD.intent_json OR NEW.recorded_at<>OLD.recorded_at
        OR (OLD.result_json IS NOT NULL AND (NEW.result_json IS NOT OLD.result_json OR NEW.progress_json IS NOT OLD.progress_json))
        OR (NEW.kind<>'detach' AND EXISTS (SELECT 1 FROM command_registrations WHERE task_id=OLD.task_id AND completed_at IS NOT NULL))
        THEN RAISE(ABORT, '준비한 효과나 완료 관측을 바꾸지 않습니다') END;
    SELECT CASE WHEN NEW.kind='path' AND NEW.result_json IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM command_path_effects WHERE effect_id=NEW.id)
        THEN RAISE(ABORT, 'PATH 값과 형식 기록이 필요합니다') END;
END;
CREATE TRIGGER command_path_insert BEFORE INSERT ON command_path_effects BEGIN
    SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM command_effects WHERE id=NEW.effect_id AND kind='path' AND result_json IS NULL)
        THEN RAISE(ABORT, '미완료 PATH 효과에만 원래 값과 예정 값을 기록합니다') END;
END;
CREATE TRIGGER command_path_update BEFORE UPDATE ON command_path_effects BEGIN
    SELECT RAISE(ABORT, '준비한 PATH 기준은 변경하지 않습니다');
END;
CREATE TRIGGER command_registration_preserve BEFORE DELETE ON command_registrations BEGIN
    SELECT RAISE(ABORT, '등록 기록은 명시적인 기록 정리가 필요합니다');
END;
CREATE TRIGGER command_effect_preserve BEFORE DELETE ON command_effects BEGIN
    SELECT RAISE(ABORT, '등록 관측은 명시적인 기록 정리가 필요합니다');
END;
CREATE TRIGGER command_path_preserve BEFORE DELETE ON command_path_effects BEGIN
    SELECT RAISE(ABORT, 'PATH 관측은 명시적인 기록 정리가 필요합니다');
END;
-- 등록 참조가 남은 DB를 인계/이동해 pending이 다른 위치를 가리키게 하지 않는다.
CREATE TRIGGER command_handoff_pending BEFORE INSERT ON handoffs BEGIN
    SELECT CASE WHEN EXISTS (SELECT 1 FROM command_registrations r WHERE r.detached_at IS NULL
        AND EXISTS (SELECT 1 FROM command_effects e WHERE e.task_id=r.task_id))
        THEN RAISE(ABORT, '기기 등록과 pending 해제를 먼저 완료해야 합니다') END;
END;
CREATE TRIGGER command_unit_complete BEFORE INSERT ON unit_outcomes BEGIN
    SELECT CASE WHEN EXISTS (SELECT 1 FROM attempts a JOIN changes c ON c.plan_id=a.plan_id AND c.unit_id=a.unit_id
        WHERE a.id=NEW.attempt_id AND c.target='registration')
        AND NOT EXISTS (SELECT 1 FROM command_registrations r JOIN attempts a ON a.task_id=r.task_id
        WHERE a.id=NEW.attempt_id AND r.completed_at IS NOT NULL)
        THEN RAISE(ABORT, '명령 등록의 실제 완료 근거가 필요합니다') END;
END;

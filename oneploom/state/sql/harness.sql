-- 프로젝트 자산 준비의 수명. 후보/확인/파일별 관측은 기존 계획과 저장 기록이 소유한다.
CREATE TABLE harness_installations (
    task_id TEXT NOT NULL PRIMARY KEY REFERENCES tasks(id),
    plan_id TEXT NOT NULL UNIQUE REFERENCES plans(id),
    completed_at TEXT,
    FOREIGN KEY (task_id,plan_id) REFERENCES plans(task_id,id)
);
CREATE TRIGGER harness_installations_owner BEFORE INSERT ON harness_installations BEGIN
    SELECT CASE WHEN NEW.completed_at IS NOT NULL OR NOT EXISTS (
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
        OR EXISTS (SELECT 1 FROM changes c WHERE c.plan_id=NEW.plan_id AND NOT EXISTS (
            SELECT 1 FROM attempts a JOIN file_edits f ON f.attempt_id=a.id
            WHERE a.plan_id=c.plan_id AND f.change_id=c.change_id
            AND json_extract(f.result_json,'$.status')='applied'))
        THEN RAISE(ABORT, '하네스 자산의 실제 저장 관측을 확인해야 합니다') END;
END;
CREATE TRIGGER harness_installations_preserve BEFORE DELETE ON harness_installations BEGIN
    SELECT RAISE(ABORT, '설치 기준과 복구 기록을 보존해야 합니다');
END;

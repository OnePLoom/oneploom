-- 활성화한 대상에 남기는 외부 최초 사본의 자동 정리 목록과 관측.
CREATE TABLE handoff_cleanup (
    handoff_id TEXT PRIMARY KEY REFERENCES handoffs(attempt_id),
    manifest_json TEXT NOT NULL CHECK (json_valid(manifest_json) AND json_type(manifest_json)='object'),
    completed_at TEXT
);
CREATE TABLE handoff_cleanup_observations (
    id INTEGER PRIMARY KEY,
    handoff_id TEXT NOT NULL REFERENCES handoff_cleanup(handoff_id),
    path TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('removed', 'retained')),
    reason TEXT,
    CHECK ((state='removed' AND reason IS NULL) OR (state='retained' AND reason IS NOT NULL AND length(reason)>0))
);
CREATE INDEX handoff_cleanup_latest ON handoff_cleanup_observations(handoff_id,path,id);
CREATE TRIGGER handoff_cleanup_insert BEFORE INSERT ON handoff_cleanup BEGIN
    SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM handoffs WHERE attempt_id=NEW.handoff_id AND state='active')
        OR NEW.completed_at IS NOT NULL THEN RAISE(ABORT, '활성화한 인계의 중복 자료만 정리합니다') END;
END;
CREATE TRIGGER handoff_cleanup_update BEFORE UPDATE ON handoff_cleanup BEGIN
    SELECT CASE WHEN NEW.handoff_id IS NOT OLD.handoff_id OR NEW.manifest_json IS NOT OLD.manifest_json
        OR OLD.completed_at IS NOT NULL OR NEW.completed_at IS NULL
        THEN RAISE(ABORT, '정리 목록은 보존하고 완료만 기록합니다') END;
    SELECT CASE WHEN EXISTS (SELECT 1 FROM json_each(OLD.manifest_json, '$.entries') e
        WHERE NOT EXISTS (SELECT 1 FROM handoff_cleanup_observations o
            WHERE o.handoff_id=OLD.handoff_id AND o.path=e.key AND o.state='removed'))
        THEN RAISE(ABORT, '남은 정리 대상을 완료로 표시하지 않습니다') END;
END;
CREATE TRIGGER handoff_cleanup_observe BEFORE INSERT ON handoff_cleanup_observations BEGIN
    SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM handoff_cleanup c, json_each(c.manifest_json, '$.entries') e
        WHERE c.handoff_id=NEW.handoff_id AND c.completed_at IS NULL AND e.key=NEW.path)
        OR EXISTS (SELECT 1 FROM handoff_cleanup_observations WHERE handoff_id=NEW.handoff_id AND path=NEW.path AND state='removed')
        THEN RAISE(ABORT, '현재 정리 목록의 미완료 대상만 관측합니다') END;
END;
CREATE TRIGGER handoff_cleanup_preserve BEFORE DELETE ON handoff_cleanup BEGIN
    SELECT RAISE(ABORT, '정리 목록을 삭제하지 않습니다');
END;
CREATE TRIGGER handoff_cleanup_observation_update BEFORE UPDATE ON handoff_cleanup_observations BEGIN
    SELECT RAISE(ABORT, '정리 관측은 새 결과로 이어 기록합니다');
END;
CREATE TRIGGER handoff_cleanup_observation_delete BEFORE DELETE ON handoff_cleanup_observations BEGIN
    SELECT RAISE(ABORT, '정리 관측을 삭제하지 않습니다');
END;

-- 프로젝트 자산의 같은 파일 저장. 계획/확인/시도와 실제 파일 관측은 기존 관계를 사용한다.
CREATE TABLE file_edits (
    attempt_id TEXT NOT NULL,
    change_id TEXT NOT NULL,
    intent_json TEXT NOT NULL CHECK (json_valid(intent_json) AND json_type(intent_json) = 'object'),
    progress_json TEXT NOT NULL CHECK (json_valid(progress_json) AND json_type(progress_json) = 'object'
        AND coalesce(json_extract(progress_json,'$.phase') IN ('preparing','ready','writing','restoring','applied','restored'),0)),
    result_json TEXT CHECK (result_json IS NULL OR (json_valid(result_json) AND json_type(result_json) = 'object'
        AND coalesce(json_extract(result_json,'$.status') IN ('applied','restored'),0)
        AND json_extract(result_json,'$.status')=json_extract(progress_json,'$.phase'))),
    PRIMARY KEY (attempt_id, change_id),
    FOREIGN KEY (attempt_id, change_id) REFERENCES attempt_changes(attempt_id, change_id)
);

-- 완료된 저장 중 작업용 완성본의 정리가 남은 항목만 다음 관리 작업에서 찾는다.
CREATE INDEX file_edits_pending_copies ON file_edits(json_extract(intent_json,'$.target'))
    WHERE result_json IS NOT NULL AND json_type(progress_json,'$.after')='object'
    AND json_type(progress_json,'$.after_removed') IS NULL;

CREATE TRIGGER file_edits_owner BEFORE INSERT ON file_edits BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM attempts a JOIN changes c ON c.plan_id=a.plan_id AND c.unit_id=a.unit_id
        WHERE a.id=NEW.attempt_id AND c.change_id=NEW.change_id
        AND a.kind='apply' AND a.state='prepared' AND c.target='file' AND c.action IN ('create','modify'))
        THEN RAISE(ABORT, '승인한 파일 생성 또는 수정의 적용 준비가 필요합니다') END;
END;
CREATE TRIGGER file_edits_immutable BEFORE UPDATE ON file_edits BEGIN
    SELECT CASE WHEN NEW.attempt_id<>OLD.attempt_id OR NEW.change_id<>OLD.change_id
        OR NEW.intent_json<>OLD.intent_json OR (OLD.result_json IS NOT NULL AND NEW.result_json IS NOT OLD.result_json)
        OR (OLD.result_json IS NOT NULL AND json_remove(NEW.progress_json,'$.after_removed','$.cleanup_reason')
            <>json_remove(OLD.progress_json,'$.after_removed','$.cleanup_reason'))
        OR (json_type(OLD.progress_json,'$.after_removed') IS NOT NULL AND NEW.progress_json<>OLD.progress_json)
        THEN RAISE(ABORT, '파일 저장의 입력과 확정 결과를 바꿀 수 없습니다') END;
END;
CREATE TRIGGER file_edits_preserve BEFORE DELETE ON file_edits BEGIN
    SELECT RAISE(ABORT, '파일 저장의 복구 기록을 삭제할 수 없습니다');
END;

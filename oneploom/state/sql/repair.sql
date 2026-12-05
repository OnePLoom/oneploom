-- 유실된 백업 사본의 복구 준비와 후보 관측. 새 DB 생성에만 적용한다.
CREATE TABLE backup_repairs (
    attempt_id TEXT NOT NULL PRIMARY KEY REFERENCES attempts(id),
    backup_id TEXT NOT NULL REFERENCES backups(id),
    source_backup_id TEXT NOT NULL REFERENCES backups(id),
    request_json TEXT NOT NULL CHECK (json_valid(request_json) AND json_type(request_json) = 'object'),
    created_at TEXT NOT NULL CHECK (length(created_at) > 0)
);

CREATE TABLE repair_candidates (
    id TEXT NOT NULL PRIMARY KEY CHECK (length(trim(id)) > 0),
    attempt_id TEXT NOT NULL REFERENCES backup_repairs(attempt_id),
    sequence INTEGER NOT NULL CHECK (typeof(sequence) = 'integer' AND sequence > 0),
    path TEXT NOT NULL CHECK (length(path) > 0),
    created_at TEXT NOT NULL CHECK (length(created_at) > 0),
    UNIQUE (attempt_id, sequence),
    UNIQUE (attempt_id, path)
);

CREATE TABLE repair_observations (
    id TEXT NOT NULL PRIMARY KEY CHECK (length(trim(id)) > 0),
    candidate_id TEXT NOT NULL REFERENCES repair_candidates(id),
    previous_id TEXT UNIQUE CHECK (previous_id IS NULL OR previous_id <> id),
    phase TEXT NOT NULL CHECK (phase IN ('created', 'verified', 'placed', 'retained')),
    file_json TEXT NOT NULL CHECK (json_valid(file_json) AND json_type(file_json) = 'object'),
    observed_at TEXT NOT NULL CHECK (length(observed_at) > 0),
    UNIQUE (candidate_id, id),
    FOREIGN KEY (candidate_id, previous_id) REFERENCES repair_observations(candidate_id, id)
);
CREATE UNIQUE INDEX repair_observations_first ON repair_observations(candidate_id) WHERE previous_id IS NULL;

CREATE TRIGGER backup_repairs_insert BEFORE INSERT ON backup_repairs BEGIN
    SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM attempts WHERE id = NEW.attempt_id
        AND kind = 'repair' AND state = 'prepared' AND cancel_requested_at IS NULL)
        THEN RAISE(ABORT, '복구 준비 시도가 필요합니다') END;
    SELECT CASE WHEN EXISTS (SELECT 1 FROM retired_backups WHERE id IN (NEW.backup_id, NEW.source_backup_id))
        THEN RAISE(ABORT, '정리 확정된 백업은 새 복구에 사용할 수 없습니다') END;
END;

CREATE TRIGGER repair_candidates_insert BEFORE INSERT ON repair_candidates BEGIN
    SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM attempts WHERE id = NEW.attempt_id
        AND kind = 'repair' AND state IN ('prepared', 'running') AND cancel_requested_at IS NULL)
        THEN RAISE(ABORT, '진행 가능한 복구 시도가 필요합니다') END;
    SELECT CASE WHEN NEW.sequence <> (SELECT coalesce(max(sequence), 0) + 1
        FROM repair_candidates WHERE attempt_id = NEW.attempt_id)
        THEN RAISE(ABORT, '후보 순서는 마지막 기록 다음이어야 합니다') END;
    SELECT CASE WHEN EXISTS (SELECT 1 FROM repair_candidates c WHERE c.attempt_id = NEW.attempt_id
        AND NOT EXISTS (SELECT 1 FROM repair_observations o WHERE o.candidate_id = c.id AND o.phase = 'retained'))
        THEN RAISE(ABORT, '앞선 후보의 보존 확인이 필요합니다') END;
END;

CREATE TRIGGER repair_observations_insert BEFORE INSERT ON repair_observations BEGIN
    SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM repair_candidates c JOIN attempts a ON a.id = c.attempt_id
        WHERE c.id = NEW.candidate_id AND a.kind = 'repair' AND a.state IN ('prepared', 'running')
        AND a.cancel_requested_at IS NULL)
        THEN RAISE(ABORT, '진행 가능한 복구 후보가 필요합니다') END;
    SELECT CASE WHEN (NEW.phase = 'created') <> (NEW.previous_id IS NULL)
        THEN RAISE(ABORT, '후보의 생성 관측이 처음이어야 합니다') END;
    SELECT CASE WHEN NEW.phase = 'verified' AND NOT EXISTS (
        SELECT 1 FROM repair_observations WHERE id = NEW.previous_id AND phase = 'created')
        THEN RAISE(ABORT, '본문 확인은 생성 관측 뒤여야 합니다') END;
    SELECT CASE WHEN NEW.phase = 'placed' AND NOT EXISTS (
        SELECT 1 FROM repair_observations WHERE id = NEW.previous_id AND phase = 'verified')
        THEN RAISE(ABORT, '배치 관측에는 본문 확인이 필요합니다') END;
    SELECT CASE WHEN NEW.phase = 'retained' AND NOT EXISTS (
        SELECT 1 FROM repair_observations WHERE id = NEW.previous_id AND phase IN ('created', 'verified'))
        THEN RAISE(ABORT, '보존할 이전 후보 관측이 필요합니다') END;
    SELECT CASE WHEN NEW.previous_id IS NOT NULL AND EXISTS (
        SELECT 1 FROM repair_observations WHERE previous_id = NEW.previous_id)
        THEN RAISE(ABORT, '이전 관측에서 여러 단계로 분기할 수 없습니다') END;
END;

CREATE TRIGGER repair_attempt_end BEFORE UPDATE ON attempts WHEN NEW.kind = 'repair' BEGIN
    SELECT CASE WHEN OLD.state = 'ended' AND NEW.state <> 'ended'
        THEN RAISE(ABORT, '종료한 복구는 새 시도로 진행해야 합니다') END;
    SELECT CASE WHEN NEW.state = 'ended' AND NEW.unresolved_reason IS NULL AND NOT EXISTS (
        SELECT 1 FROM repair_candidates c JOIN repair_observations o ON o.candidate_id = c.id
        WHERE c.attempt_id = NEW.id AND o.phase = 'placed')
        THEN RAISE(ABORT, '복구 완료에는 실제 배치 관측이 필요합니다') END;
END;

CREATE TRIGGER backup_repairs_immutable BEFORE UPDATE ON backup_repairs BEGIN SELECT RAISE(ABORT, '복구 준비 원본은 변경할 수 없습니다'); END;
CREATE TRIGGER backup_repairs_preserve BEFORE DELETE ON backup_repairs BEGIN SELECT RAISE(ABORT, '복구 준비 이력은 보존합니다'); END;
CREATE TRIGGER repair_candidates_immutable BEFORE UPDATE ON repair_candidates BEGIN SELECT RAISE(ABORT, '후보 준비 원본은 변경할 수 없습니다'); END;
CREATE TRIGGER repair_candidates_preserve BEFORE DELETE ON repair_candidates BEGIN SELECT RAISE(ABORT, '후보 준비 이력은 보존합니다'); END;
CREATE TRIGGER repair_observations_immutable BEFORE UPDATE ON repair_observations BEGIN SELECT RAISE(ABORT, '관측 원본은 변경할 수 없습니다'); END;
CREATE TRIGGER repair_observations_preserve BEFORE DELETE ON repair_observations BEGIN SELECT RAISE(ABORT, '복구 관측 이력은 보존합니다'); END;

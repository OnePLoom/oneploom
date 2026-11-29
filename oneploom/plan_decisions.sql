-- 기존 공통 plans에 연결하는 확인 이력이다. DB 생성/이전 스크립트는 아니다.
CREATE TABLE plan_decisions (
    id TEXT NOT NULL PRIMARY KEY CHECK (typeof(id) = 'text' AND length(trim(id)) > 0),
    plan_id TEXT NOT NULL REFERENCES plans(id),
    previous_id TEXT CHECK (previous_id IS NULL OR previous_id <> id),
    decision TEXT NOT NULL CHECK (decision IN ('approved', 'cancelled')),
    scope_hash TEXT NOT NULL CHECK (typeof(scope_hash) = 'text' AND length(scope_hash) = 64
                                    AND scope_hash NOT GLOB '*[^0-9a-f]*'),
    evidence_json TEXT NOT NULL CHECK (typeof(evidence_json) = 'text' AND length(evidence_json) > 0),
    created_at TEXT NOT NULL CHECK (typeof(created_at) = 'text' AND length(created_at) > 0),
    UNIQUE (plan_id, id),
    FOREIGN KEY (plan_id, previous_id) REFERENCES plan_decisions(plan_id, id)
);

-- NULL은 일반 UNIQUE에서 서로 다른 값이므로 첫 기록도 별도로 하나만 허용한다.
CREATE UNIQUE INDEX plan_decisions_first ON plan_decisions(plan_id) WHERE previous_id IS NULL;
CREATE UNIQUE INDEX plan_decisions_next ON plan_decisions(plan_id, previous_id) WHERE previous_id IS NOT NULL;

CREATE TRIGGER plan_decisions_kind BEFORE INSERT ON plan_decisions BEGIN
    SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM plans WHERE id = NEW.plan_id AND kind = 'change')
        THEN RAISE(ABORT, '변경 계획의 확인만 기록할 수 있습니다') END;
END;
CREATE TRIGGER plan_decisions_immutable BEFORE UPDATE ON plan_decisions BEGIN
    SELECT RAISE(ABORT, '확인 이력은 새 기록으로 보충해야 합니다');
END;
CREATE TRIGGER plan_decisions_preserve BEFORE DELETE ON plan_decisions BEGIN
    SELECT RAISE(ABORT, '확인 이력 정리는 별도 참조 검사가 필요합니다');
END;

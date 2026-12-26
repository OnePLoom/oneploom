-- 설치 계획(tasks)과 별개인, 현재 사본에서 미완료인 개발 작업만 보관한다.
CREATE TABLE followup_tasks (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(id)=32 AND id NOT GLOB '*[^0-9a-f]*'),
    title TEXT NOT NULL CHECK (length(trim(title))>0),
    status TEXT NOT NULL CHECK (status IN ('open','waiting','paused')),
    at_root INTEGER NOT NULL CHECK (at_root IN (0,1)),
    revision TEXT NOT NULL,
    wiki_identity TEXT,
    files_json TEXT NOT NULL CHECK (json_valid(files_json) AND json_type(files_json)='object'),
    keep INTEGER NOT NULL CHECK (keep IN (0,1))
) STRICT;
CREATE UNIQUE INDEX followup_main ON followup_tasks(at_root) WHERE at_root=1;

-- 같은 작업으로 되돌아와도 visit은 다르다. 원문이나 과거 선택 이력은 남기지 않는다.
CREATE TABLE followup_sessions (
    session_key TEXT PRIMARY KEY NOT NULL,
    task_id TEXT NOT NULL REFERENCES followup_tasks(id) ON DELETE CASCADE,
    visit TEXT NOT NULL,
    selected_ms INTEGER NOT NULL
) STRICT;
CREATE INDEX followup_selected ON followup_sessions(task_id);

-- 파일과 DB의 반영 사이에 중단되면 이 한 건으로 대조한다. 메모 본문과 승인 내용은 넣지 않는다.
CREATE TABLE followup_registry (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    revision TEXT NOT NULL,
    latest TEXT REFERENCES followup_tasks(id) ON DELETE SET NULL,
    index_stamp TEXT,
    pending TEXT CHECK (pending IS NULL OR (json_valid(pending) AND json_type(pending)='object'))
) STRICT;

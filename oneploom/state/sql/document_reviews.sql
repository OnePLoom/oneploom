-- 검토한 범위별 마지막 비교 기준만 유지한다. 원문과 파일명, 브랜치 이름은 저장하지 않는다.
CREATE TABLE document_reviews (
    selection TEXT PRIMARY KEY NOT NULL CHECK (length(selection) = 64),
    context_hash TEXT NOT NULL CHECK (length(context_hash) = 64),
    head_oid TEXT CHECK (length(head_oid) IN (40, 64) AND head_oid NOT GLOB '*[^0-9a-f]*'),
    pending_hash TEXT NOT NULL CHECK (length(pending_hash) = 64),
    documents_hash TEXT NOT NULL CHECK (length(documents_hash) = 64)
) STRICT;

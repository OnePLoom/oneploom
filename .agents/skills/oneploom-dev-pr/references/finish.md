# 병합 확인과 마감

1. 이슈의 원래 범위와 승인된 변경에서 필요한 저장소 목록을 먼저 정한다. PR이 아직 없다는 이유로 한쪽을 빼지 않는다. 실제 최신 head와 검사, 검토와 미해결 대화를 확인한다. 사람의 코드 PR, WIKI PR 순서 Rebase and merge를 기다린다.
2. 다음 요청에서 원본의 실제 상태를 읽는다. 닫힘, 승인과 일부 병합은 전체 반영이 아니다. 각 PR의 main 병합, 최종 SHA가 최신 main에 포함됐는지, 필요한 검사 성공과 이슈 조건을 확인한다. 충돌 해결이나 기준 변경으로 달라진 결과는 다시 검증한다. 마감 전에는 [아래 검사](#결과-대조)로 조합을 확인한다.
3. 조회만 맡겼거나 미완료라면 결과와 남은 대상을 알린다. 마감까지 위임받고 모두 충족한 경우에만 공통 이슈를 완료로 닫고 [Project](../../oneploom-dev-issue/SKILL.md)를 Done으로 옮긴다. 결과를 각각 재조회한다. 이슈만 닫혔으면 보드부터 이어간다. 필요한 권한이 없으면 관리자에게 전달할 결과와 남은 조치를 알려 준다.
4. 별도로 허용받은 로컬 정리만 수행한다. 작업 폴더와 index가 깨끗하고 main의 분기가 없을 때만 최신 원본으로 fast-forward한다. 전체 마감, 원격 브랜치 부재, 로컬 끝과 PR head 일치, 다른 작업 트리와 의존 작업 부재를 다시 확인한다. 일반 삭제가 막히면 보존한다. rebase로 SHA가 달라졌다면 최종 트리 동일성과 main 포함을 확인하고 강제 삭제까지 명시적으로 허용된 경우에만 해당 브랜치 하나를 정리한다.

## 결과 대조

[검사기](../scripts/check_close.py)는 입력으로 받은 조회 결과만 읽는다. 로그인이나 원격 변경을 수행하지 않는다. 공개 가능한 정보만 메모리에서 JSON으로 조합해 `python -B .agents/skills/oneploom-dev-pr/scripts/check_close.py`의 표준 입력으로 전달한다.

- `issue`는 실제 이슈 URL, `pulls`는 필요한 저장소별 PR URL이다. 키는 `Code` 또는 `Wiki`다. 둘 다 필요하면 두 키 모두 넣는다. PR이 없으면 마감을 보류한다.
- `targets`는 각 PR에 대해 `pr`과 `run`을 담은 배열이다. `pr`은 `gh pr view --json url,state,baseRefName,mergeCommit,closingIssuesReferences`, `run`은 `gh run view --json url,headSha,headBranch,event,status,conclusion,workflowName` 결과다. 해당 원본과 번호를 명시한다. 현재 코드의 Windows verification과 WIKI의 Document verification을 확인한다.
- 코드에서 main 실행이 경로 조건상 제외될 때만 실제 워크플로와 변경 전체를 확인한다. 이 경우 `run`을 null로 두고 `checks`에 해당 PR의 `gh pr checks --required --json name,state` 결과를 넣는다. `sameTree`에는 검토한 최종 head와 병합 커밋의 트리 비교, `excluded`에는 main 실행 제외를 직접 확인한 결과를 넣는다. 조회 실패와 실행 대기를 제외로 처리하지 않는다.
- 신뢰한 검사기를 실행할 수 없으면 같은 조건을 직접 대조하고 미실행을 알린다. 실행 성공만으로 실제 조회의 최신성, 필요 저장소 누락이나 별도 필수 검사를 보증하지 않는다.

## 댓글

기본은 댓글 없이 마감한다. 모든 확인 뒤 독자가 알아야 할 동작 차이, 조치나 검증 한계가 있어 댓글도 맡았을 때만 `body`에 초안을 넣어 함께 검사한다. 병합 사실, PR 목록, 통과 수만 반복하지 않는다.

```markdown
<!-- oneploom:work -->
### 결과를 찾을 수 있는 제목
- **반영 결과** 사용자가 확인할 수 있는 변화
- **확인 근거** 최종 파일이나 실제 main 검사로 가는 링크
- **사용 시 주의** 필요한 조치가 있을 때만 포함
```

이슈, 작성자, 표식과 기존 ID, 본문, 수정 시각을 대조해 같은 자동 댓글 한 건만 관리한다. 다른 댓글을 고치지 않는다. 중단되면 먼저 재조회하고 적용 여부가 불분명한 동안 추가 게시하지 않는다.

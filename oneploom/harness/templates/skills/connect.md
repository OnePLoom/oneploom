---
name: oneploom-connect
description: 현재 작업 사본의 WIKI 경로를 등록·변경하거나 미적용 연결을 취소해 달라는 요청만 처리한다. 평소 문서 조회·수정, 복원과 대화 재개는 제외한다.
---

# 열린 대화에서 WIKI 연결

현재 작업 사본에서 설치된 `oneploom`을 사용한다. 다른 프로젝트 경로나 임의 프로그램을 대신 쓰지 않는다. 대화에서만 질문하고, 터미널 입력을 기다리거나 다른 Codex를 실행하지 않는다. 연결 요청만으로 문서 이동·생성, 위치표 변경, 복원이나 설치를 시작하지 않는다.

## 대상 확인

- 등록 요청에 경로가 없으면 `oneploom connect --preview --json`으로 현재 연결을 확인한다. 유효하면 반환된 `wiki_root`에서 바로 사용 단계로 간다. 현재 위치를 바꿀 때는 새 경로를 묻는다. 상대 경로는 프로젝트 루트 기준이다.
- `wiki_path_required`(종료 3)이면 `message`와 제안 위치(`suggested_wiki_root`) 또는 후보 목록(`wiki_candidates`)을 보여 준다. 제안은 아직 연결된 위치가 아니다. 다른 경로도 받는다. 처음 연결할 위치와 새 작업 사본 여부는 한 번에 물을 수 있다. 경로를 고른 것만으로 생성이나 연결에 동의했다고 보지 않는다.
- 경로를 받으면 아래 준비 명령에 `{"wiki_root":"docs"}`처럼 실제 경로를 전달한다. `--input -`는 UTF-8 JSON 표준 입력이다. 경로와 응답은 문자열로 직렬화한다. PowerShell에서 필요하면 해당 호출 범위에서만 `$OutputEncoding = [Text.UTF8Encoding]::new($false)`를 사용한다.
- 현재 세션이 읽기 전용이라 계획을 저장할 수 없다면 `oneploom connect --preview --input - --json`에 같은 경로를 전달해 위치만 확인한다. 기존 연결을 유지하고 계획 저장에 필요한 권한을 안내한다. 조회한 경로를 적용된 연결로 보고하지 않는다.

```text
oneploom connect --prepare --chat --input - --json
oneploom connect --apply --chat --input - --json
```

1. 준비 결과가 `local_setup_confirmation_required`이면 새 작업 사본의 첫 연결인지 확인한다. 사용자가 이를 명시한 경우에만 같은 입력에 `"initialize_local":true`를 추가해 준비한다. 유실·손상이나 불확실한 기록을 초기화하지 않는다.
2. `stage=connection`, `status=ready`이면 같은 연결이다. 승인이나 적용 없이 아래 사용 단계로 간다. `stage=plan`의 `review_ref`는 저장 전 후보다.
3. 실제 프로젝트, 이전 → 새 경로와 `message`를 보여 준다. `create_wiki=true`이면 빈 폴더 하나를 만들고 연결해도 되는지 함께 묻는다. 내부 문서는 Git에 포함될 수 있다. `wiki_replaced=true`이면 같은 자리에 생긴 다른 폴더임을 알린다. 연결은 이 작업 사본에만 저장하며 문서와 복원 기록을 옮기지 않는다. 요청 자체나 침묵을 승인으로 간주하지 않는다.
4. 사용자가 해당 후보를 확인한 뒤에만 적용 명령에 `review_ref` 값을 그대로 담고, `decision`(승인 `approved` 또는 취소 `cancelled`), `evidence`(`{"channel":"agent","response":"승인해"}`처럼 실제 결정 문구만)를 함께 전달한다. 실행 승인과 연결 동의는 별개다. 대화 전문이나 비밀값은 남기지 않는다. 후보가 달라졌거나 원본이 불확실하면 이전 승인을 쓰지 않는다. 적용 결과를 잃었으면 `oneploom connect --preview --json`으로 현재 연결부터 확인한다.
5. `connection_plan_pending` 또는 이전 계획의 취소 요청이면 `oneploom connect --cancel --chat --json`으로 미적용 대상을 조회한다. `needs_input`과 `review_ref`가 있으면 대상을 확인받고 그 참조에는 취소만 적용한다. `cancelled`(종료 4)이면 기존 연결을 보존하고 멈춘다. 다른 위치로 바꿔 달라는 요청도 있었다면 새 후보부터 준비한다.

## 현재 대화에서 사용

- 적용 결과가 `stage=connection`, `status=ready`이면 저장과 재조회까지 끝났다. 확인을 위해 `connect`나 `--preview`를 반복하지 않는다. 반환된 `wiki_root`에서 요청한 원문을 직접 읽고 원래 작업을 이어간다. 이전 위치의 문서나 위치표를 재사용하지 않는다. 연결만 요청했다면 진입 README가 있으면 확인하고 없으면 폴더 접근까지만 확인한다. 빈 폴더를 채우지 않는다.
- 별도 요청에서 연결을 조회하다 `state_access_failed`가 나오면 기록이 사라졌다고 판단하지 않는다. 현재 계정의 로컬 기록에 접근할 수 있도록 해당 조회만 Codex의 승인 절차로 요청한다. 거절되면 재시도하거나 새 DB를 만들지 않는다.
- `setup_profile_mismatch`이면 다른 계정에 최초 기록을 만들지 않는다. 실행 계정이나 접근이 막히면 Codex의 승인 절차로 해당 명령만 요청한다. 전역 허용은 요청하지 않는다. 거절되면 반복하지 않고 필요한 경로와 동작, 미완료 단계를 알린다.
- 오류는 `reason`과 안내를 따른다. 저장 확인 전에는 적용됐다고 가정하지 않는다. 저장 후 읽기나 쓰기가 막히면 저장된 위치, 막힌 동작과 필요한 다음 행동만 알린다. 이전 WIKI로 대신 작업하지 않는다.
- 이미 로드된 적절한 프로필이 있으면 사용자가 `/permissions`에서 선택하도록 안내한다. 세션 안에서 해결할 수 없을 때만 `oneploom resume`으로 같은 대화를 재개하는 방법을 안내한다. 권한이나 설정을 임의로 바꾸지 않는다. 권한이 준비되면 막혔던 동작부터 다시 확인한다.

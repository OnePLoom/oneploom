# OnepLoom

작업에 필요한 지침과 검증을 선택하고, 프로젝트의 로컬 WIKI를 개발 흐름에 연결하는 조건부 하네스다. 기존 프로젝트에는 코드와 Git 이력을 근거로 WIKI를 생성하거나 보강하는 기능을 제공할 계획이다.

## 현재 상태

프로젝트 발견, 개인 WIKI 연결과 현재 Codex로 시작/재개하는 개발 작업본이다. 사용자별 명령 설치·복구·제거, 문서 위치 조회와 프로젝트 하네스의 최초 준비도 제공한다. 공통 프로그램은 사용자 프로그램 영역에 설치하며 소비 프로젝트에 실행기나 공유 연결 설정을 복사하지 않는다. 조건부 지침과 skill/hook의 파일 준비를 제공하며, 실제 Codex에서 외부 문서 기반 구현, 수동 문맥 압축 후 작업 복구, 내부 문서 수정과 단순 질문의 도구 미호출을 확인했다. 상세 WIKI 생성과 최종 배포 검증은 아직 완료 전이다.

`connect`는 기존 연결 변경과 명시적으로 허용한 새 작업 사본의 첫 준비를 처리한다. 변경할 경로를 확인받고, 같은 DB에 승인과 적용 기록을 남긴다. 최초 외부 보존 기록은 프로젝트의 `.oneploom/state/state.db`로 인계하며 원본을 보존한다. 이미 적용된 요청은 이후 변경을 덮지 않는다. 미리보기는 기록을 만들지 않고, 취소와 입력 종료는 기존 연결을 유지한다.

연결 저장과 Codex의 실행 준비는 구분한다. 내부·외부 WIKI 모두 처음 선택한 실제 경로를 개인 DB에 저장하고 이후 재사용한다. 문서가 있는 폴더와 새 빈 폴더를 연결할 수 있지만 연결 과정에서 문서나 위치표를 생성·수정하지 않는다. DB 오류나 유실을 새 설치로 추정해 초기화하지 않는다.

상태 저장의 기반에는 짧은 SQLite 트랜잭션, 계획과 확인 범위 대조, 백업 진단/복구, 기록된 DB와 일반 파일의 최초 인계가 있다. 일반 사용자 파일과 OnepLoom 내부 상태의 보존 책임은 구분하며, 기존 파일 교체의 모든 보안 속성이나 제품 전체 설치/복구를 완료한 것은 아니다. 세부 계약과 검증 한계는 [개발 WIKI의 저장 설계](https://github.com/OnePLoom/oneploom-wiki/blob/main/design/workflow/storage.md)와 검사 기록을 따른다.

현재 설치된 Codex의 공식 npm 진입과 Windows 실행 파일을 발견하는 내부 함수도 제공한다. npm은 선택한 `codex.cmd` 위치의 패키지 `bin`에 등록된 Node 진입 파일을 실행하며, cmd 본문이나 그곳에 사용자가 추가한 명령은 실행하지 않는다. 사용자 모델과 Codex 전역 설정을 변경하지 않으며, 발견 결과를 실제 실행 성공으로 표시하지 않는다.

## 개발 작업본 실행

최초 하네스 통합에서는 현재 설치된 Codex가 기존 규칙을 분석한다. 사용자 방식으로 필수 동작을 수행할 수 있으면 그 규칙을 유지하고 OnepLoom의 연결을 맞춘다. 표현이나 테스트 도구가 다르거나 코드 검사가 더 엄격하다는 이유로 바꾸지 않는다. 부족한 연결만 추가하며, 예를 들어 “매번 모든 문서를 읽기”가 조건부 읽기를 막으면 해당 문장의 변경 전후와 영향을 보여 주고 허용한 범위만 적용한다. 코딩 스타일과 무관한 규칙은 보존한다. 거절하면 이번 적용을 취소하며, 필수 동작의 미확인이나 충돌을 남긴 채 설치 완료로 표시하지 않는다.

이 분석은 AI 사용량이 발생하며 분석 단계의 셸은 읽기 전용이다. Codex의 모델/프로필과 인증을 사용하고 전역 설정을 변경하지 않는다. 이후 일반 Codex 실행의 권한은 원래 사용자 설정을 따른다. 준비한 같은 후보는 재사용하고 이미 설치한 프로젝트에서는 분석을 반복하지 않는다. Windows 코드 검사와 실제 Codex의 대표 사례에서 기존 규칙 재사용, 필수 충돌의 변경 후보와 승인 적용, 원문 보존 및 추가 AI 없는 재사용을 확인했다. 모든 사용자 하네스의 의미 호환성이나 설치 후 모든 모델 행동을 검증한 것은 아니다.

Windows에서 sqlite3를 포함한 Python과 Git을 준비한 뒤 이 코드 저장소 루트에서 실행한다. 현재 개발 검증 조합은 Windows 11/Python 3.13.9와 Windows CI/Python 3.13.17이다. 새 패키지 후보의 Python 요구는 3.13 이상이며 실제 설치 검사는 3.13.9에서 진행했다. 다른 버전의 지원은 배포 검사로 확인한다. 아래 개발 실행에는 별도 Python 패키지 설치가 필요하지 않다.

```powershell
py -3 -B -m oneploom.cli --help
py -3 -B -m oneploom.cli projects list --json
```

`projects list`는 등록된 경로만 읽으며 목록 파일이 없으면 빈 목록을 반환한다. 프로젝트나 WIKI를 만들지 않는다. 현재 조회 코드는 Windows 11, Python 3.13.9와 Git 2.52.0.windows.1에서 검증했으며, 다른 버전의 지원 범위는 배포 검증에서 정한다.

Git 작업 사본에서 내부·외부 WIKI를 연결하려면 다음 명령을 사용한다. 프로젝트 폴더를 만드는 명령이나 공식 설치기의 대체 방법은 아니다.

```powershell
py -3 -B -m oneploom.cli connect --project "C:\Projects\sample"
```

WIKI 경로와 연결 변경 내용을 확인한다. 공유 `project.json`이나 프로젝트의 `oneploom/cli.py`는 필요하지 않다. 로컬 DB가 없으면 새 작업 사본인지 확인한 뒤에만 준비한다. 이전 기록이 유실됐다면 기존 자료를 보존해 복구 상태를 확인한다. AI/자동화에서는 `--input FILE|- --prepare --json`의 `plan_ref`를 실제 사용자 응답과 함께 `--apply --input FILE|- --json`으로 전달한다. 입력 형식은 [연결 준비의 입력과 확인 전달](https://github.com/OnePLoom/oneploom-wiki/blob/main/design/runtime/entry.md#연결-준비의-입력과-확인-전달)을 따른다.

`start`와 `resume`은 승인된 미완료 연결을 확인한 뒤 내부/외부 WIKI의 위치를 조회한다. `--preview`는 재개/저장 없이 조회한다. 현재 설치된 Codex에 프로젝트와 외부 WIKI를 전달하며, 모델과 설정의 기본값을 상속한다. `resume`의 ID/이름이 없으면 Codex의 해당 프로젝트 선택 화면을 사용하고, 명시했으면 대화 위치를 먼저 확인한다. 준비 결과를 실제 WIKI 접근 성공으로 표시하지 않는다. 공통 프로그램은 사용자 설치 영역에서 실행한다. 연결되지 않은 프로젝트는 같은 실행에서 WIKI 경로를 입력받고, 적용할 하네스 파일 범위를 확인한 뒤 Codex로 인계한다. 완료된 적용본은 사용자 편집을 보존해 재사용한다. 상세 WIKI 생성은 아직 별도 미완료 기능이다.

```powershell
py -3 -B -m oneploom.cli start --project "C:\Projects\sample" --preview --json
py -3 -B -m oneploom.cli start --project "C:\Projects\sample"
py -3 -B -m oneploom.cli resume --project "C:\Projects\sample"
```

Codex 옵션은 `--` 뒤에 긴 이름으로 전달하며, 값은 `--model=NAME`처럼 같은 인자에 붙인다. 별도 단어인 값, 짧은 옵션과 초기 요청문은 이 전달 경로에서 받지 않는다. OnepLoom 자체의 `--project PATH` 같은 문법은 그대로다. 예를 들어 이번 실행에서 Workspace 권한을 선택하려면 `start --project "C:\Projects\sample" -- --sandbox=workspace-write`를 사용한다. Windows의 Codex 샌드박스 준비도 필요하며 OnepLoom이 계정이나 전역 설정을 자동 변경하지 않는다. 이미 준비된 권한은 상속하고, 부족한 권한을 더 넓은 모드로 자동 재시도하지 않는다. 다른 공식 설치를 선택하려면 `--codex "C:\Programs\Codex\codex.exe"`를 사용한다.

서로 다른 작업 경로와 다른 프로젝트의 대화, 전달 문법 위반은 OnepLoom이 실행 전에 안내한다. 일반 Codex 옵션의 이름이나 값이 잘못되면 현재 Codex가 원래 오류와 종료 코드를 반환한다. 미리보기 성공은 Codex 옵션의 유효성이나 실제 실행 성공을 뜻하지 않는다. 권한/승인/모델/config 옵션의 값과 우선순위는 Codex가 해석한다. 명시한 설정 프로필을 유지한 대화 조회가 현재 Codex에서 지원되지 않으면 같은 프로필로 ID 없는 `resume`의 선택 화면을 사용할 수 있다. 권한 선택을 OnepLoom DB에 저장하거나 다음 실행에 덧붙이지 않는다. 사용자가 Codex에서 바꾼 설정을 그대로 따르며 지속 여부는 Codex의 설정 방식에 따른다. 인증 화면이나 프로세스 종료 검증을 인증 이후 대화/파일 편집 성공으로 계산하지 않는다.

구현 검사는 [CONTRIBUTING.md의 검사와 문서](CONTRIBUTING.md#검사와-문서)를 따른다.

확인 전에 중단한 계획을 버리고 다른 WIKI를 연결하려면 다음 명령으로 저장된 계획을 확인한 뒤 `y`를 입력한다. 예전 출력이나 WIKI 폴더가 없어도 계획을 조회할 수 있다. 취소 후 `connect`를 다시 실행하면 새 경로를 준비한다. 기존 연결, 기록과 문서는 삭제하지 않는다.

```powershell
py -3 -B -m oneploom.cli connect --project "C:\Projects\sample" --cancel
```

확인 문구의 선택지는 소문자 `y/n`으로 통일하며 실제 입력은 대소문자를 구분하지 않는다. 일반 연결의 적용 확인은 `[y/n, Enter=진행]`이며 Enter로 표시한 연결을 적용한다. 기록이 없는 작업 사본의 최초 준비 여부와 `--cancel`의 계획 취소 확인은 `[y/n, Enter=취소]`로, Enter 또는 `n`은 해당 요청을 중단한다. 현재 유효한 WIKI 경로는 Enter로 재사용한다. 기본값이 없는 경로와 프로젝트 번호는 직접 입력해야 하며 `n`/`N`, `q` 또는 Ctrl+C로 중단할 수 있다.

`--cancel --json`은 쓰기 없이 `plan_ref`를 반환하며 실제 확인은 기존 `--apply` 입력으로 전달한다. EOF(입력 종료)와 창 닫기는 승인이 아니다. 이미 저장한 변경은 자동으로 되돌리지 않으며, 다시 실행하면 기록과 실제 상태를 대조한다. 이미 승인했거나 인계 중인 작업은 `--cancel`로 취소하지 않고 `start`로 재개한다. 손상되거나 소유를 확인할 수 없는 DB는 자동 복구/초기화하지 않으며 원본을 보존한다.

연결 실패 안내에는 다음에 확인할 파일이나 실행할 명령을 함께 표시한다. 예를 들어 외부 WIKI를 옮겼다면 `connect`로 현재 경로를 등록한다. 문서 조회에서 위치표가 없다고 나오면 연결된 WIKI의 `map.json`과 실제 문서의 연결을 확인한다. 내부 오류는 완료 여부를 추정하지 않고 중단하며, 문의할 때 개인 경로와 입력 원문, 비밀값을 포함하지 않는다.

### 역할별 문서 찾기

연결된 WIKI의 `map.json`에서 필요한 문서 위치를 찾는다. 설치된 명령에서는 아래 `py -3 -B -m oneploom.cli`를 `oneploom`으로 바꿔 사용한다.

```powershell
py -3 -B -m oneploom.cli docs --project "C:\Projects\sample" --list
py -3 -B -m oneploom.cli docs --project "C:\Projects\sample" --role requirements --role contract --scope checkout --json
```

`--scope`를 생략하면 공통 범위만 조회하고, 지정하면 공통 문서와 선택 범위를 함께 반환한다. 원문 본문은 복제하지 않는다. Codex는 반환된 파일을 직접 읽고 `section`이 있으면 실제 제목과 필요한 범위를 확인한다. 제목의 존재와 유일성을 이 명령이 검증했다고 해석하지 않는다.

위치표가 없거나 연결이 잘못됐으면 종료 코드 3과 `issues`로 알린다. 빈 표나 문서를 자동 생성하지 않으며 성공한 부분만으로 전체 조회를 완료 처리하지 않는다. 형식과 책임은 [WIKI 위치표](https://github.com/OnePLoom/oneploom-wiki/blob/main/design/knowledge/map.md)의 「명령으로 문서 위치 조회」를 따른다.

## 사용자 명령의 개발 후보

[배포 자료의 개발 빌드](CONTRIBUTING.md#배포-자료의-개발-빌드)로 만든 `oneploom-<version>.zip`을 새 폴더에 풀고 그 위치에서 실행한다. 아직 공개 릴리스나 전체 프로젝트 설치 안내는 아니다.

```powershell
py -3 -B .\oneploom.py command install
py -3 -B .\oneploom.py command repair
py -3 -B .\oneploom.py command remove
```

처음 설치하면 Windows가 알려주는 현재 사용자 프로그램 폴더 아래에 전용 Python 환경과 `oneploom` 명령을 준비하고 사용자 PATH에 명령 위치를 추가한다. 정상 등록은 재사용한다. 설치 확인은 `[y/n, Enter=진행]`, 손상 복구와 제거 확인은 `[y/n, Enter=취소]`다. 제거에는 `y` 또는 `yes`를 직접 입력해야 하며, 프로젝트와 WIKI는 보존한다. 사용 중이거나 사용자가 변경한 실행 환경도 보존하고 남은 위치를 안내한다.

중단되면 같은 관리 명령으로 상태를 다시 확인한다. 새 PATH를 받지 못한 터미널에서는 새 창을 열거나 완료 안내의 명령 전체 경로를 사용한다. 관리 도구는 Codex의 모델/권한이나 전역 설정을 변경하지 않는다. `--preview`로 기록 없이 현재 상태를 확인할 수 있으며, 자동화의 준비/확인/적용 입력과 남은 검증은 [명령 관리](https://github.com/OnePLoom/oneploom-wiki/blob/main/design/runtime/management.md)를 따른다.

명령 설치 후 Git 프로젝트에서 `oneploom`을 실행하면 자기 WIKI 연결과 하네스 준비를 안내한다. 내부 WIKI는 `docs` 같은 프로젝트 기준 경로를, 외부 WIKI는 실제 폴더 경로를 입력한다. 팀에서 clone한 경우도 같은 방법이다.

```powershell
cd C:\Projects\sample
oneploom
```

`oneploom`은 `oneploom start`와 같다. 처음 준비한 개인 연결은 Git에서 제외한 `.oneploom/state/state.db`에 저장한다. `oneploom connect`로 다른 내부·외부 WIKI를 선택할 수 있으며 이 명령이 문서 폴더를 이동하거나 Git에 공개하지는 않는다.

## 프로젝트 하네스 준비

Codex를 열기 전에 파일 준비만 진행하려면 `oneploom init`을 사용한다. 기존 AGENTS의 본문과 사용자 설정을 보존하면서 조건부 작업 안내, 작업별 스킬과 세 복구 이벤트의 연결을 준비한다. 처음 적용할 파일 범위를 보여 주며 `[y/n, Enter=취소]`에서 직접 y/yes를 입력해야 진행한다.

`init --preview --json`은 조회만, `init --prepare --json`은 확인할 계획 저장까지 수행한다. 자동화의 적용 입력과 실제 파일 위치는 [최초 하네스 준비 명령](https://github.com/OnePLoom/oneploom-wiki/blob/main/design/runtime/install.md#최초-하네스-준비-명령)을 따른다.

계획을 준비한 뒤 사용자 파일이 바뀌었고 아직 적용을 시작하지 않았다면 `init --cancel`로 계획만 취소한 뒤 다시 준비한다. 이미 쓰기를 시작한 계획은 이 명령으로 버리지 않고 같은 `init`으로 재개한다. 파일 준비 중에는 실제 재읽기와 작업 사본 정리가 끝난 파일 수를 표시한다. 이 표시의 100%는 파일 준비 단계이며 Codex/AI 검증의 완료를 뜻하지 않는다.

저장 중 끊겼다면 같은 `init`으로 남은 상태를 확인한다. 완성된 저장은 재사용하고, 부분 본문이나 이후 사용자 편집 가능성이 있으면 경로와 복구 방법을 안내한다. 확인받은 현재 본문은 로컬에 보존한 뒤 다시 저장하며, 확인 뒤 바뀐 파일은 덮지 않는다. 이미 완료된 적용본은 다시 생성하지 않는다.

Codex의 프로젝트 신뢰와 `/hooks`의 실제 적용 상태는 사용자가 확인한다. OnepLoom이 전역 설정이나 비활성화된 기능을 바꾸지는 않는다. 긴 작업의 복구는 `.oneploom/followup/active.md` 하나와 필요한 파일 범위를 사용하며 `oneploom followup mark/status`로 확인한다. 전체 WIKI나 대화를 매 요청마다 읽는 기능이 아니다. 첫 파일 준비와 실제 AI의 사용 성공은 구분한다.

WIKI의 문서 위치표가 없다면 첫 문서 준비/개발 요청에서 Codex가 실제 원문을 확인해 연결한다. `oneploom-docs`는 현재 프로젝트의 역할과 상대 경로로 표를 작성하고 다시 조회하도록 안내한다. 단순 조회에서는 표를 만들지 않으며, 빈 WIKI의 내용은 실제 사용자 요구가 있을 때 작성한다. 파일 준비만으로 문서 의미까지 분석되었다고 표시하지 않는다.

## WIKI 복원 미리보기

연결한 프로젝트에서 `oneploom reconstruct --preview --scope src --summary`를 실행하면 코드와 WIKI의 자료 수, 제외와 접근 실패를 확인할 수 있다. `src`는 현재 위치 기준의 예시 경로다. `--summary`를 빼면 전체 목록을 표시한다. `oneploom reconstruct --models`는 현재 Codex의 모델 목록을 조회한다.

`oneploom reconstruct`는 사용 예시를 안내한다. 기존 위치표에 결제 기능이 `payment`로 등록된 프로젝트라면 다음처럼 범위를 확인할 수 있다. 문서 경로는 첫 명령에 표시된 WIKI 상대 경로를 사용한다.

```powershell
oneploom reconstruct --choices --feature payment
oneploom reconstruct --preview --scope src/payment --feature payment --document "금액 계약.md" --max-documents 1
```

경로 후보는 이름이 일치하는 위치다. 실제 분석할 코드 범위는 `--scope`로 지정한다. `--document`를 생략하면 요구사항 검토 뒤 범위에 필요한 핵심 문서 전체가 목표다. `--max-documents`는 이번에 시작할 문서 수만 제한한다. 위치표가 없는 프로젝트도 코드 경로만으로 규모를 확인할 수 있다.

새 하네스를 적용한 Codex 대화에서는 `/skills`에서 `oneploom-reconstruct`를 선택하거나 `$oneploom-reconstruct src 폴더에서 private 폴더는 빼고 규모만 보여 줘`처럼 요청한다. 미리보기와 모델 조회는 별도 AI 분석을 시작하지 않는다. 대화 자체는 Codex 사용량에 포함될 수 있다.

### 본문과 이력 점검

미리보기에서 정한 범위를 `--inspect`로 지정하면 현재 파일과 연결된 WIKI의 내용을 로컬에서 검사한다. 문서 조건을 생략하면 연결된 WIKI 전체가 점검 대상이다. 아래 두 번째 예시는 결제 계약 문서로 한정하고, 코드의 현재 경로에서 관련 커밋을 최대 5개까지 확인한다.

```powershell
oneploom reconstruct --inspect --scope src/payment --exclude src/payment/private
oneploom reconstruct --inspect --scope src/payment --exclude src/payment/private --feature payment --document "금액 계약.md" --history 5 --summary
```

`--exclude`는 현재 위치 기준의 경로나 절대 경로를 받는다. 프로젝트와 연결된 WIKI 안에서만 사용할 수 있다. 예를 들어 바로 옆 `wiki` 폴더를 연결했다면 `--exclude ../wiki/drafts`로 초안을 뺄 수 있다. 파일을 직접 선택하거나 Git에서 이미 추적 중이어도 제외 규칙이 우선한다. Git 저장소가 없는 WIKI에서도 `.gitignore`를 적용한다.

`--history`를 생략하면 과거 본문을 읽지 않는다. 본문, 커밋 메시지와 의심값은 출력하지 않는다. 의심 자료, 읽기 실패나 남은 이력이 있으면 안내와 종료 코드 3을 확인한다. 점검은 비밀값이 없다는 보장이나 AI 전송 승인을 뜻하지 않는다. 이 명령으로 WIKI를 변경하지 않는다.

`--feature`나 `--document`로 고른 문서에 위치표의 `section`이 있으면 `--inspect`와 `--plan`에서 Markdown 제목을 대조한다. 예를 들어 결제 절 안에 환불 전용 절이 있으면 그 구간을 뺀다. 제목이 없거나 중복되면 위치표와 문서를 확인한 뒤 다시 점검한다. `--summary`를 빼면 선택 구간이나 중복 후보의 줄 번호를 확인할 수 있다. 파일 전체를 공통으로 등록해도 다른 기능 전용 절은 제외한다. 기능별 요구사항과 계약의 직접 연결을 구분하며, 미확인 수는 새로 만들어야 할 문서 수를 뜻하지 않는다.

### 모델과 작업량 확인

```powershell
oneploom reconstruct --plan --scope src/payment --exclude src/payment/private --max-documents 1
```

위 명령은 결제 범위를 로컬에서 점검한다. 터미널에서는 Codex 실행 설정과 기본값을 사용한다. 유효한 조합을 확인할 수 없으면 목록에서 선택한다. 계획 확인은 분석이나 저장을 시작하지 않는다.

### 복원 모델을 바꾸려면

**Codex 대화**에서 `$oneploom-reconstruct 복원 모델 목록 보여줘`를 입력한다. 현재 모델과 강도를 확인하고, 방금 본 목록에서 2번을 골랐다면 다음처럼 말한다.

| 원하는 동작 | 같은 채팅에 입력할 예시 |
| --- | --- |
| 이번에만 변경 | 이번 결제 복원만 2번으로 해줘 |
| 이 대화의 다음 복원에도 사용 | 앞으로 이 대화에서는 2번으로 복원해줘 |
| Codex 설정을 다시 적용 | 복원 모델을 Codex 설정에 다시 맞춰줘 |

모델 이름과 목록에 나온 추론 강도를 직접 말해도 된다. 일반 개발에 사용하는 Codex 모델은 그대로 유지된다. 같은 프로젝트와 계정으로 같은 대화를 재개하면 저장한 선택을 이어 쓴다. 새 대화는 해당 대화의 설정으로 시작한다. 현재 설정을 확인할 수 없어 마지막으로 저장된 값을 사용하면 출처도 함께 표시한다.

**터미널**에서 `oneploom reconstruct --models`로 ID와 강도를 확인한다. 원래 명령 끝에 `--model-id 모델ID --effort 강도`를 추가한다. 강도 선택이 없는 모델은 `--effort`를 생략한다. 이 선택은 해당 명령에만 적용된다.

`oneploom reconstruct --requirements --scope src/payment`로 요구사항 후보를 만들 수 있다. 모델과 강도에 따라 품질과 토큰 사용량이 달라지고 한도에 도달하면 중단될 수 있다. 터미널에서 원문 전송 확인에 빈 Enter를 누르면 취소한다. 채팅에서 첫 분석에 동의하면 같은 대화에서 직접 복원을 요청한 다음 범위도 모델과 대상을 알린 뒤 분석한다. 조회와 설정 변경은 분석 동의가 아니다. 후보를 검토한 후의 상세 복원과 WIKI 저장은 아직 개발 중이다.

자동화에서 `--json`을 쓸 때는 종료 코드와 `required`를 함께 확인한다. `model_id` 또는 `effort`가 필요하면 같은 범위에 선택한 모델과 강도를 지정한다. `model_catalog`이면 일반 터미널에서 기존 설정으로 `oneploom reconstruct --models`를 확인한 뒤 같은 계획 명령을 실행한다. `analysis_consent`이면 원문 전송 동의를 기다린다. 파일만 점검하려면 모델 선택 없이 `--inspect`를 사용한다.

Windows에서 `required`가 `user_context`이면 현재 명령이 평소와 다른 사용자 폴더를 보고 있다. 별도로 로그인하거나 DB를 옮길 필요가 없다. Codex가 실행 승인을 요청하면 조회인지, 이 대화의 복원 모델 저장 또는 복귀인지 확인한다. 변경을 거절하면 기존 설정을 유지한다. 조회와 설정 변경은 원문 전송을 허용하지 않는다. 대화에서 설정을 저장할 수 없으면 일반 터미널에서 `--chat` 없이 `--model-id ID`와 필요한 `--effort LEVEL`을 지정해 이번 복원에만 적용할 수 있다.

### 이전 후보를 확인하거나 중단된 분석을 다시 시도하려면

결제 코드를 분석할 때 `--scope src/payment --exclude src/payment/private`를 사용했다면 같은 범위로 아래 명령을 실행한다. 기능이나 문서를 지정했다면 그 조건도 유지한다.

```powershell
oneploom reconstruct --review --scope src/payment --exclude src/payment/private
```

채팅에서는 “방금 분석한 결제 후보 다시 보여줘”라고 요청하면 된다. `--review`는 Codex를 실행하지 않고 현재 원문과 로컬 기록을 대조한다. 예전에 쓴 모델이 사라져도 당시 모델과 후보를 볼 수 있다. 여러 건이면 목록에서 선택한 번호를 `--review 2`처럼 붙인다. 원문이나 연결이 바뀌면 기존 후보를 현재 결과로 표시하지 않는다.

이미 받은 후보의 누락이나 오판을 다시 분석하려면 기준으로 삼을 **기록 번호**를 고른다. 예를 들어 기록 2가 결제 취소 조건을 빠뜨렸다면 다음처럼 요청한다.

```powershell
oneploom reconstruct --requirements --recheck 2 --scope src/payment --exclude src/payment/private
```

채팅에서는 “결제 기록 2에서 빠진 조건이 있는지 다시 분석해 줘”라고 요청한다. 같은 범위의 원문 전체와 이전에 인용하지 않은 자료 번호로 새 후보를 만든다. 기존 답변과 검토 의견은 보내지 않는다. 새 분석에는 토큰이 들며 기존 기록과 별개로 검토한다. 같은 조건으로 같은 기록을 다시 지정하면 추가 분석 결과를 재사용한다.

응답이 확인되지 않으면 이전 작업이 끝났는지, 토큰이 이미 사용됐는지 먼저 확인한다. 다시 보내려면 그때 사용한 `--requirements` 명령에 `--retry`를 붙인다. 추가 검토 중 끊겼다면 `--recheck 2`도 유지한다. 추가 사용량 안내를 확인하고 동의하면 한 번 전송한다. Enter를 누르면 취소한다. 같은 범위의 작업이 아직 진행 중이거나 결과가 이미 있으면 재전송하지 않는다.

응답의 근거가 원문과 일치하지 않으면 `analysis_rejected`와 함께 사유와 확인된 토큰 사용량을 표시한다. 후보나 WIKI는 저장하지 않는다. `--review`에서 기록을 확인한 뒤 필요한 경우에만 위 절차로 재시도한다.

### 후보에 정정이나 보류를 남기려면

`oneploom reconstruct --review --edit --scope src/delivery`로 배송 범위의 후보를 열어 번호를 확인한다. 여러 기록이 있으면 `--review 2 --edit`처럼 기록을 고른다. 아래는 1번에 배송비 기준 충돌, 2번에 도서산간 요금이 있는 경우의 예다.

```text
정정 1 15,000원부터 무료 배송
보류 2
나머지 확인
보기
저장
```

`확인 3 4`는 지정한 항목만, `나머지 확인`은 미검토인 기존 문서와 관찰만 확인한다. 추정·미확인·충돌은 기대 동작을 직접 적거나 보류한다. 빠진 내용은 `추가 반품 배송비는 별도 계산`처럼 입력한다. `저장` 전에는 `취소`나 `n`으로 이번 입력을 버릴 수 있다. 개인 경로나 비밀값은 입력하지 않는다.

채팅에서는 “무료 배송은 15,000원부터가 맞아. 도서산간은 보류하고 나머지는 맞아”처럼 말한다. 터미널에서는 저장 전 `보기`, 저장 후 같은 범위의 `--review`로 다음 사항을 확인한다.

- 무료 배송 기준은 정정한 15,000원이다. 현재 코드의 25,000원과 같은 줄에 적힌 기본 배송비 2,500원은 충돌 항목과 함께 대조할 수 있다. `나머지 확인`으로 두 기준이 동시에 채택되지 않는다.
- 보류한 도서산간 요금은 채택한 요구에서 빠진다. 아직 연결하지 못한 자료나 판단하지 못한 조건은 따로 표시한다.
- 테스트 정의나 실행 결과가 없으면 검증 미확인으로 표시한다. 이미 확인한 배송 정책을 다시 입력할 필요는 없다.

의견만 프로젝트 로컬에 저장하며 코드와 WIKI를 수정하거나 추가 분석을 실행하지 않는다.

### 남은 질문에 답하려면

Codex 대화에서 질문 주제와 답을 함께 적는다. 새 대화에서도 같은 프로젝트와 WIKI에 연결되어 있으면 원래 경로나 번호를 다시 입력할 필요가 없다.

```text
$oneploom-reconstruct --resume 주문액이 15,000원 이상이면 무료 배송이야. 도서산간 요금은 보류해 줘.
$oneploom-reconstruct --resume 17 1번은 주문액 15,000원 이상부터 무료 배송이야.
```

두 줄은 각각 독립된 예시다. 두 번째의 17은 기록 번호, 1은 그 안의 질문 번호다. 무료 배송 기준과 도서산간 요금이 모두 남은 상태에서 “3,000원이야”라고만 하면 어느 금액인지 먼저 묻는다.

터미널에서는 `oneploom reconstruct --resume`으로 대기 목록을 보고 `oneploom reconstruct --resume 17`처럼 기록을 연다. 미검토·보류 항목을 편집한 후 `저장`을 입력한다. 원문이나 다른 창의 의견이 달라지면 이전 답을 그대로 적용하지 않는다. 재개할 범위가 기록되지 않았거나 이미 확정한 의견을 바꾸려면 원래 조건으로 `--review --edit`을 사용한다.

현재 재개는 검토 의견을 저장하고 남은 질문과 근거를 확인하는 단계까지 지원한다. 대화 자체에는 토큰이 든다. 미답변이 없어도 관련 문서의 복원과 WIKI 반영이 끝난 것은 아니다.

## 개발 문서

- 작업 규칙과 검토: [CONTRIBUTING.md](CONTRIBUTING.md)
- AI 작업 진입 규칙: [AGENTS.md](AGENTS.md)
- 제품 요구와 설계: [OnepLoom 개발 WIKI](https://github.com/OnePLoom/oneploom-wiki)의 README.md와 REQUIREMENTS.md

코드와 WIKI는 OnePLoom Organization 아래의 독립 저장소다. 제품 소스는 [oneploom](https://github.com/OnePLoom/oneploom), 개발 지식은 위 WIKI에서 관리한다. 로컬에서는 같은 작업 공간의 코드 폴더와 wiki 폴더로 나누어 사용할 수 있다.

## 구현 순서

1. 명령 해석, 도움말, 프로젝트 발견과 설정 읽기.
2. WIKI 연결 계획/저장, 현재 Codex로 시작과 선택적 재개.
3. 공식 배포 자료를 이용한 설치, 사용자별 짧은 명령 준비와 복구.
4. 조건부 검증, 상세 WIKI 복원, 작업 재개와 코드/WIKI PR 연계의 완성 및 실제 Windows 검증.

첫 단계만 끝낸 결과를 전체 제품 완료로 배포하지 않는다. 실행 안내는 실제 구현과 검증된 명령이 생기면 준비물 → 설치 → 기기별 연결 → 평소 사용 → 실패 대응 순서로 제공한다.

## 배포 상태

GitHub 저장소 주소와 MIT 라이선스를 준비했으며, 릴리스는 아직이다. 저장소 준비를 실행 가능한 제품의 배포로 보지 않는다. 외부 코드나 배포 파일을 편입하기 전에 해당 출처와 이용 조건을 확인한다.

## 라이선스

OnepLoom의 코드와 문서는 [MIT License](LICENSE)를 따른다. 저작권 고지와 허가문을 유지하는 조건으로 사용, 수정과 재배포를 허용한다.

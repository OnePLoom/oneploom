# OnepLoom

작업에 필요한 지침과 검증을 선택하고, 프로젝트의 로컬 WIKI를 개발 흐름에 연결하는 조건부 하네스다. 기존 프로젝트에는 코드와 Git 이력을 근거로 WIKI를 생성하거나 보강하는 기능을 제공할 계획이다.

## 현재 상태

프로젝트 발견과 설정 조회, 외부 WIKI 연결의 준비/확인/저장 및 중단 재개, 현재 Codex로 시작하는 실행 인계를 제공하는 개발 작업본이다. 사용자 명령의 wheel과 프로젝트 실행 ZIP을 만들고, 외부 관리 도구로 사용자별 명령/PATH 설치, 복구와 제거를 처리한다. 프로젝트에 조건부 하네스를 처음 이식하는 전체 설치기는 아직 구현 중이다.

`connect`는 기존 연결 변경과 명시적으로 허용한 새 작업 사본의 첫 준비를 처리한다. 변경할 경로를 확인받고, 같은 DB에 승인과 적용 기록을 남긴다. 최초 외부 보존 기록은 프로젝트의 `.oneploom/state/state.db`로 인계하며 원본을 보존한다. 이미 적용된 요청은 이후 변경을 덮지 않는다. 미리보기는 기록을 만들지 않고, 취소와 입력 종료는 기존 연결을 유지한다.

연결 저장과 Codex의 실행 준비는 구분한다. 내부 WIKI의 첫 로컬 준비도 `connect`로 진행한다. 공유 설정의 상대 경로를 그대로 쓰므로 WIKI 경로를 다시 입력하지 않는다. `connect`의 경로 변경은 외부 WIKI가 대상이며, 내부/외부 전환은 후속이다. 두 공식 설치 형태에서 외부 WIKI의 실제 읽기/수정과 같은 대화 재개를 확인했다. DB 오류나 유실을 새 설치로 추정해 초기화하지 않는다.

상태 저장의 기반에는 짧은 SQLite 트랜잭션, 계획과 확인 범위 대조, 백업 진단/복구, 기록된 DB와 일반 파일의 최초 인계가 있다. 일반 사용자 파일과 OnepLoom 내부 상태의 보존 책임은 구분하며, 기존 파일 교체의 모든 보안 속성이나 제품 전체 설치/복구를 완료한 것은 아니다. 세부 계약과 검증 한계는 [개발 WIKI의 저장 설계](https://github.com/OnePLoom/oneploom-wiki/blob/main/design/workflow/storage.md)와 검사 기록을 따른다.

현재 설치된 Codex의 공식 npm 진입과 Windows 실행 파일을 발견하는 내부 함수도 제공한다. npm은 선택한 `codex.cmd` 위치의 패키지 `bin`에 등록된 Node 진입 파일을 실행하며, cmd 본문이나 그곳에 사용자가 추가한 명령은 실행하지 않는다. 사용자 모델과 Codex 전역 설정을 변경하지 않으며, 발견 결과를 실제 실행 성공으로 표시하지 않는다.

## 개발 작업본 실행

Windows에서 sqlite3를 포함한 Python과 Git을 준비한 뒤 이 코드 저장소 루트에서 실행한다. 현재 개발 검증 조합은 Windows 11/Python 3.13.9와 Windows CI/Python 3.13.17이다. 새 패키지 후보의 Python 요구는 3.13 이상이며 실제 설치 검사는 3.13.9에서 진행했다. 다른 버전의 지원은 배포 검사로 확인한다. 아래 개발 실행에는 별도 Python 패키지 설치가 필요하지 않다.

```powershell
py -3 -B -m oneploom.cli --help
py -3 -B -m oneploom.cli projects list --json
```

`projects list`는 등록된 경로만 읽으며 목록 파일이 없으면 빈 목록을 반환한다. 프로젝트나 WIKI를 만들지 않는다. 현재 조회 코드는 Windows 11, Python 3.13.9와 Git 2.52.0.windows.1에서 검증했으며, 다른 버전의 지원 범위는 배포 검증에서 정한다.

기존에 OnepLoom 설치 설정이 있는 작업 사본에서 내부 WIKI의 첫 준비 또는 외부 WIKI 연결을 진행하려면 다음 명령을 사용한다. 프로젝트 폴더를 만드는 명령이나 공식 설치기의 대체 방법은 아니다.

```powershell
py -3 -B -m oneploom.cli connect --project "C:\Projects\sample"
```

외부 WIKI는 경로와 변경 내용을 확인하고, 내부 WIKI는 공유 위치를 보여준 뒤 개인 기록의 첫 준비만 확인한다. 공유 문서와 설정을 다시 생성하지 않는다. 로컬 DB가 없으면 새 작업 사본인지 확인한 뒤에만 준비한다. 이전 기록이 유실된 경우에는 새로 준비하지 말고 기존 기록을 보존해 복구 상태를 확인한다. AI/자동화에서는 `--input FILE|- --prepare --json`의 `plan_ref`를 실제 사용자 응답과 함께 `--apply --input FILE|- --json`으로 전달한다. 입력 형식과 예시는 [연결 준비의 입력과 확인 전달](https://github.com/OnePLoom/oneploom-wiki/blob/main/design/runtime/entry.md#연결-준비의-입력과-확인-전달)을 따른다.

`start`와 `resume`은 승인된 미완료 연결을 확인한 뒤 내부/외부 WIKI의 위치를 조회한다. `--preview`는 재개/저장 없이 조회한다. 현재 설치된 Codex에 프로젝트와 외부 WIKI를 전달하며, 모델과 설정의 기본값을 상속한다. `resume`의 ID/이름이 없으면 Codex의 해당 프로젝트 선택 화면을 사용하고, 명시했으면 대화 위치를 먼저 확인한다. 준비 결과를 실제 WIKI 접근 성공으로 표시하지 않는다. 이번 소스를 사용자 프로젝트에 복사하는 설치 방법은 아직 제공하지 않는다.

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

연결 실패 안내에는 다음에 확인할 파일이나 실행할 명령을 함께 표시한다. 예를 들어 외부 WIKI를 옮겼다면 `connect`로 현재 경로를 등록하고, 위치표가 없으면 공유 설정의 `wiki.map`과 WIKI 사본을 확인한다. 내부 오류는 완료 여부를 추정하지 않고 중단하며, 문의할 때 개인 경로와 입력 원문, 비밀값을 포함하지 않는다.

## 사용자 명령의 개발 후보

[배포 자료의 개발 빌드](CONTRIBUTING.md#배포-자료의-개발-빌드)로 만든 `oneploom-<version>.zip`을 새 폴더에 풀고 그 위치에서 실행한다. 아직 공개 릴리스나 전체 프로젝트 설치 안내는 아니다.

```powershell
py -3 -B .\oneploom.py command install
py -3 -B .\oneploom.py command repair
py -3 -B .\oneploom.py command remove
```

처음 설치하면 Windows가 알려주는 현재 사용자 프로그램 폴더 아래에 전용 Python 환경과 `oneploom` 명령을 준비하고 사용자 PATH에 명령 위치를 추가한다. 정상 등록은 재사용한다. 설치 확인은 `[y/n, Enter=진행]`, 손상 복구와 제거 확인은 `[y/n, Enter=취소]`다. 제거에는 `y` 또는 `yes`를 직접 입력해야 하며, 프로젝트와 WIKI는 보존한다. 사용 중이거나 사용자가 변경한 실행 환경도 보존하고 남은 위치를 안내한다.

중단되면 같은 관리 명령으로 상태를 다시 확인한다. 새 PATH를 받지 못한 터미널에서는 새 창을 열거나 완료 안내의 명령 전체 경로를 사용한다. 관리 도구는 Codex의 모델/권한이나 전역 설정을 변경하지 않는다. `--preview`로 기록 없이 현재 상태를 확인할 수 있으며, 자동화의 준비/확인/적용 입력과 남은 검증은 [명령 관리](https://github.com/OnePLoom/oneploom-wiki/blob/main/design/runtime/management.md)를 따른다.

팀에서 받은 프로젝트의 설치 위치가 기본 `oneploom/`이면 `oneploom connect`로 첫 연결을 준비한다. 다른 위치에 설치했다면 처음 한 번은 팀 안내의 실제 진입 파일을 실행한다. 예를 들어 `tools/oneploom/`에 설치된 프로젝트에서는 다음과 같다.

```powershell
py -3 .\tools\oneploom\cli.py connect
```

새 작업 사본임을 확인하면 실행한 위치를 Git에서 제외한 로컬 기록에 저장한다. 이후에는 프로젝트 안에서 `oneploom` 명령을 사용할 수 있다. 기존 DB가 있는데 위치 기록만 사라졌다면 새 연결로 초기화하지 않고 백업 확인을 안내한다. 이 명령은 설치 폴더 이동이나 프로젝트 전체 설치를 수행하지 않는다.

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

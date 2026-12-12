# Engram

[English](README.en.md)

**여러 AI 에이전트가 기억을 잃거나 덮어쓰지 않고 함께 쓰는 로컬 우선, Git 기반, 단일 작성자 메모리 시스템이에요.**

어제 한 에이전트와 정한 내용을 오늘 다른 에이전트가 바로 찾아볼 수 있어요. 중요한 기록은 모두 내 컴퓨터에 일반 마크다운 파일로 남고 Git으로 변경 이력을 투명하게 관리해요.

- **로컬 Git 정본**: 사람이 직접 읽고 수정하며 변경 이력을 비교하거나 되돌릴 수 있는 마크다운 저장소예요.
- **정본 덮어쓰기 없는 다중 에이전트 협업**: 여러 에이전트는 새 기록만 쌓고 전담 작성자 한 명이 정본에 정리해요.
- **외부 패키지 없는 실행**: 설치를 마친 뒤 실행 단계에서는 외부 파이썬 패키지 없이 Python 표준 라이브러리와 Git, SQLite만으로 동작해요.

## Engram은 무엇인가요?

AI 에이전트를 업무나 개인 프로젝트에 꾸준히 쓰다 보면 세 가지 불편이 반복돼요.

- **세션마다 끊기는 기억**: 어제 분명히 합의한 작업 규칙이나 취향을 새 대화를 열자마자 AI가 잊고 처음부터 다시 물어봐요.
- **여러 AI 사이의 기억 충돌**: 코딩 도우미, 리서치 에이전트, 일정 정리 에이전트를 함께 쓰면 각자 다른 내용을 기억하거나 같은 메모 파일을 동시에 고치다 앞선 기록을 덮어써 버려요.
- **서비스에 묶인 메모리**: 플랫폼 내장 메모리는 서비스마다 열람, 수정, 내보내기 방식이 다르고 어떤 근거로 무엇이 저장됐는지 추적하거나 다른 도구로 옮기기 어려워요.

**AI 메모리 시스템**은 여러 AI가 일을 시작하기 전에 먼저 찾아보고 나중에도 쓸 결정과 사실을 남겨 두는 공용 노트예요. **Engram**은 여기서 역할을 깔끔하게 나눴어요. 여러 에이전트는 작업 중에 새 메모를 추가 전용 폴더에 남기기만 하고 지정된 전담 작성자 한 명이 근거를 확인해 **정본**(모든 에이전트가 기준으로 삼는 최종 마크다운 문서)에 반영해요.

## 어떻게 동작하나요?

Engram은 **읽기와 쓰기 경로를 분리한 세 단계**(CQRS)로 동작해요.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-ko-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-ko-light.svg">
  <img alt="Engram에서 여러 에이전트가 새 기록을 추가하고 정본과 함께 검색합니다. 전담 작성자는 근거를 검증해 정본에 반영하거나 확인을 기다립니다. 긴 원문은 이어 읽을 수 있고 선택형 백업은 복원 시험을 거칩니다." src="docs/assets/architecture-ko-light.svg" width="100%">
</picture>

### 쓰기와 정리 라이프사이클

1. **작업 중 추가 전용 기록 (`traces/fresh/`)**: 에이전트가 새 사실을 남기면 기존 정본을 건드리지 않고 `traces/fresh/`에 메모 한 건당 JSON 파일 하나를 추가해요. 여러 에이전트가 동시에 기록해도 서로의 파일을 덮어쓸 걱정을 덜 수 있어요.
2. **정리 전 즉시 로컬 검색 (`.index/engram.db`)**: Engram은 새 기록을 저장하자마자 로컬 전문 검색 색인에 반영해 `reindex`나 야간 정리 전에도 단어와 관련 구절로 바로 찾을 수 있게 해요. 새 기록의 의미 검색용 임베딩은 나중에 `reindex`를 실행할 때 만들어요. 색인 갱신이 지연되면 기록 결과의 `index_error`에서 원인을 확인할 수 있어요.
3. **전담 작성자 1명의 야간 정리 (Dreaming)**: 지정된 작성자 한 명이 정해 둔 시간에 쌓인 기록의 근거를 확인해 주제별 기억(`memories/`)과 판단 기준을 담은 **렌즈**(`lenses/`)에 반영해요. 반영을 마친 기록은 `traces/settled/`로 옮겨 함께 Git에 커밋해요. 더 이상 쓰지 않는 정본은 `dormant/`에 보관해요. 추가 전용 수집과 야간 압축을 분리한 구조(LSM-Tree Compaction)예요. 작성자와 실행 일정은 아래 템플릿으로 직접 설정해요.

### 필요한 맥락만 단계별로 읽기 (`mem_context`)

저장소의 모든 노트를 한꺼번에 AI에게 넘기면 불필요한 정보가 섞여 정작 중요한 맥락이 묻혀 버려요. Engram의 MCP 도구 `mem_context`는 **한 번에 기본 9,000바이트**까지 응답해요. `max_bytes`로 한도를 2,000바이트에서 32,000바이트까지 조절할 수 있어요. 요약으로 후보를 추리고 필요한 원문만 골라 읽으세요. 한도를 넘는 긴 글은 이어서 읽을 수 있어요.

| 호출 패턴 | 주요 인자 | 반환 내용 |
| :--- | :--- | :--- |
| **상황 파악** | 인자 없음 (`include_atlas`, `domain`, `include_fresh` 선택) | `COMPASS.md`의 현재 상황, 렌즈 목록, 작업 절차(`workflow`) 최대 10개, 주제별 문서 수(주제마다 최근 문서 ID 최대 4개), 아직 정리하지 않은 새 기록 요약 |
| **관련 기억 검색** | `query` (`orient: true`, `kind`, `view`, `search` 선택) | 기본 조회 시 관련 기록 상위 최대 3건의 본문과 나머지 기록의 짧은 발췌문(긴 본문은 일치 구절 주변 우선). `view: "summary"`를 주면 후보만 가볍게 추림 |
| **원문 직접 조회** | `ids` 최대 10개 (`include_history: true`, `view`, `cursor` 선택) | 새 기록과 정본 원문(활성 정본은 `related_fresh_ids` 최대 3개 포함), 또는 `include_history: true` 시 `dormant/` 보관 문서와 정리된 원기록. 응답 한도에서 잘리면 `body_truncated` 표시 |

- 색인이 아직 없을 때 상황 파악은 목차에 적힌 순서를 사용해요. `include_atlas: true`를 넣으면 전체 목차(`ATLAS.md`)를 받고 `domain`을 지정하면 해당 주제의 목차를 받아요. 질문과 함께 현재 상황까지 한 번에 보려면 `query`에 `orient: true`를 더해요.
- **요약 추림과 긴 원문 이어 읽기**: 후보가 많으면 `view: "summary"`로 먼저 추린 뒤 `query` 없이 `ids`만 최대 10개 넘겨 원문을 조회해요. 본문이 응답 한도에서 잘렸다면 해당 ID 하나만 `detail` 보기로 `query`와 `orient` 없이 요청해요. 이어서 응답의 `items[0].next_cursor` 값을 바꾸지 않고 다음 호출의 `cursor`에 그대로 넘기며 같은 ID와 `include_history` 설정을 유지해요. 돌아오는 `body` 조각은 구분자 없이 바로 이어 붙이고 `next_cursor`가 없으면 종료해요. 읽는 도중 기록이 바뀌면 처음부터 다시 읽어요. 과거 보관 문서(`dormant/`)나 `traces/settled/`에 정리된 원기록을 ID로 읽을 때는 `include_history: true`를 넣어요.
- **검색 모드와 새 기록 확인**: 검색 엔진은 단어와 연속된 세 글자(트라이그램)를 함께 찾고 띄어쓰기 차이도 처리해요. 문서에 한영 별칭을 적어 두면 다른 언어의 이름으로도 찾을 수 있어요. 새 기록은 `reindex` 전에도 단어와 관련 구절로 검색돼요. 임베딩을 켜면 뜻이 비슷한 문서의 순위까지 합산(RRF)해 반영해요. 다만 선택형 의미 검색을 켠 환경에서도 MCP 검색 기본값은 `search: "auto"`이며 일부 강한 로컬 일치에서는 외부 호출을 생략해요. 로컬 검색만 쓰려면 `search: "lexical"`을, 임베딩이 구성된 환경에서 의미 검색을 요청하려면 `search: "hybrid"`를 지정해요. 전체 임베딩 호출을 차단하려면 `--no-embed`를 써요. 명령줄 `recall`에 `--hops 1`을 주면 문서 링크를 한 단계 따라가요. 새 결정 기록과 정본이 함께 있으면 둘을 함께 확인하고 새 기록이나 링크만으로 자동 승인이나 무조건 최신 우선으로 해석하지 마세요.
- **상태 확인과 미통합 기록 연결**: 문서를 근거로 삼기 전에 정본의 `review_by`, `status`, 해당 시 `superseded_by`를 확인하고 원기록에서는 `origin_tier`와 `stakes`를 확인해요. `mem_capture`의 `entities`에 기존 정본 ID를 넣어 두면 나중에 해당 활성 정본을 ID로 읽을 때 아직 통합되지 않은 관련 기록이 `related_fresh_ids`에 최대 3개까지 표시돼요. `include_fresh: false`를 넣으면 이 링크와 최근 새 기록 요약이 함께 생략돼요.

## 기존 메모리 방식과 무엇이 다른가요?

| 방식 | 기억 저장과 검색 | 여러 AI 동시 작업 | 이력 관리와 최신성 점검 |
| :--- | :--- | :--- | :--- |
| 플랫폼 내장 메모리 | 서비스 내부에 저장하고 해당 화면이나 대화에서 조회해요 | 다른 플랫폼의 에이전트와는 기억을 공유하기 어려워요 | 열람, 수정, 내보내기 기능이 서비스마다 달라요 |
| 벡터 검색 기반 시스템(RAG) | 질문과 의미가 비슷한 문서 조각을 찾아와요 | 동시 쓰기와 정본 병합 방식은 구현에 따라 달라요 | 원문 보관, 버전 관리, 검토 기한을 구현에 따라 따로 정해요 |
| 에이전트의 마크다운 직접 편집 | 공유 폴더의 마크다운 노트를 직접 읽고 검색해요 | 같은 파일을 동시에 고칠 때의 충돌 규칙을 따로 정해야 해요 | Git으로 이력은 남길 수 있지만 기한과 링크 점검은 별도예요 |
| **Engram** | **로컬 Git 정본과 공용 새 기록을 함께 검색해요** (단어, 트라이그램, 별칭, 링크, 선택적 의미 검색) | **에이전트는 별도 기록만 남기고 전담 작성자 1명이 정본에 병합해요** | **Git으로 변경 이력을 감사하고 복구하며 `lint`로 검토 기한, 노후 문서, 끊어진 링크를 점검해요** |

### Engram의 7가지 핵심 설계

#### 1. 단일 작성자 원칙으로 정본 동시 덮어쓰기 방지 (Single-Writer Principle)
여러 에이전트가 같은 노트를 동시에 편집하면 내용이 꼬이거나 앞선 기록이 사라지기 쉬워요. Engram에서는 두 에이전트가 같은 회의에서 서로 다른 결정을 기록해도 `traces/fresh/`에 각각 별도 파일이 생겨요. 전담 작성자는 두 기록의 근거를 확인한 뒤 정본을 한 번만 편집해요. 에이전트들이 같은 문장을 따로 덮어쓸 필요가 없으니 기록이 충돌할 일을 줄여요.

#### 2. Git 마크다운 정본과 재생 가능한 SQLite 파생 색인 (Derived Materialized Index)
정본은 일반 텍스트 편집기로 열어 읽을 수 있는 마크다운 파일이에요. Git에 커밋한 변경 이력은 원할 때 비교하거나 이전 상태로 되돌릴 수 있어요. 검색을 맡는 SQLite 파일(`.index/engram.db`)은 정본과 새 기록에서 뽑아낸 파생 색인이에요. Engram은 파일 상태를 비교해 달라진 파일만 다시 읽어요. 읽기 전용 모드에서는 사용 가능한 디스크 색인을 직접 조회하고 아직 반영되지 않은 변경분은 메모리에서 합쳐요. 색인이 망가져도 정본과 새 기록만 있으면 언제든 처음부터 다시 만들 수 있어요. 런타임에 외부 파이썬 패키지가 필요 없는 표준 라이브러리 완결 구조예요.

#### 3. 역할별 3단계 최소 권한 MCP (Capability-Based Access Control)
MCP(Model Context Protocol)는 에이전트가 로컬 프로그램에 작업을 요청하는 규약이에요. 모든 에이전트에게 중요한 결정을 기록할 권한까지 줄 필요는 없어요. Engram MCP 서버를 실행할 때 역할에 맞춰 세 가지 권한 중 하나를 골라요.

- `ro`: 조회와 검색 (`mem_context`)
- `capture`: 조회, 검색, 일반 기록 추가 (`mem_context`, `mem_capture`)
- `rw`: 일반 기록에 더해 결정(`decision`)과 중요 기록(`stakes: high`) 추가 (`mem_context`, `mem_capture`)

이 제한은 MCP 도구에만 적용돼요. 에이전트의 파일 시스템 접근 권한은 실행 환경에서 별도로 관리해요. 정본 마크다운 편집 권한은 지정된 전담 작성자에게만 주세요.

#### 4. 기억의 노후화와 깨진 연결을 잡는 `lint`
기억은 쌓아 두기만 하면 금세 낡아 버려요. 진행 중인 결정과 열린 과제에는 검토 기한(`review_by`)을 적어 두고 `lint`로 저장소 건강 상태를 점검할 수 있어요. 오류가 있으면 종료 코드 `1`을 반환해요.

- **기한 및 구조 점검**: 검토 기한(`review_by`)이 지났거나 필수 기한이 빠진 기록, 끊어진 내부 링크, 잘못된 문서 형식
- **노후 문서 점검**: 별도 검토 기한이 없는 활성 문서 중 마지막 갱신 후 90일을 넘긴 일반 기억과 180일을 넘긴 렌즈
- **크기와 중복 점검**: 요약 길이 초과, `COMPASS.md` 60줄 상한 초과, 비교 가능한 임베딩이 있는 문서의 중복 후보
- **본문 상한 경고**: 활성 기억이나 렌즈의 본문이 UTF-8 기준 12,000바이트를 넘으면 `MEMORY_TOO_LARGE` 경고가 나와요(`## History` 아래 이력은 제외). 정리할 때 개요는 원래 노트에 두고 상세 절차는 링크로 연결한 별도 노트로 나눌 수 있어요. 이 경고만으로 야간 정리가 시작되지는 않아요.

중요 기록은 `stakes: high`로 표시해 전담 작성자가 사람이 확인해야 할 결정으로 남길 수 있어요.

#### 5. 근거 추적, 사건일 시간 회상, 반복 절차와 `digest`
- **근거 추적 (`source_trace_ids`, `include_history: true`)**: 중요한 결정을 새로 내리거나 바로잡을 때 정본 머리말에 `source_trace_ids: [trc_example]`처럼 근거가 된 기록 ID 목록을 남길 수 있어요(예시 값을 실제 ID로 교체). 정본을 ID로 읽으면 이 목록이 함께 와요. 목록이 응답 한도를 넘으면 앞부분을 싣고 빠진 개수를 `source_trace_ids_omitted`에 표시해요. 보관 문서(`dormant/`)나 정리된 기록의 원문은 `mem_context`에 해당 ID와 `include_history: true`를 주면 확인할 수 있어요. 결론을 합칠 때는 여전히 유효한 근거만 이어받고 반증된 결론의 근거는 이전 결론의 `History`에 남겨요. 같은 출처를 여러 번 옮겨 적은 기록은 증거 하나로 봐요.
- **사건일 기반 시간 회상 (`occurred_on`)**: 시행일처럼 한 사건의 날짜가 명확하면 정본 머리말에 `occurred_on: 2031-03-12` 또는 `occurred_on: 2031-03`을 적어요(날짜가 불분명하거나 여러 사건이 섞이면 생략). 예를 들어 "지난달 수문 절차"를 찾으면 검색어와 관련된 문서 중 지난달에 시행된 절차가 가산점을 받아요. `updated`는 편집일이고 `review_by`는 다음 검토일이에요.
- **반복 절차 (`workflow`)와 `digest`**: 배포 전 점검처럼 매번 반복하는 순서는 `workflow`로 남기고 `mem_context`에서 `kind`를 `workflow`로 지정해 찾아볼 수 있어요. 절차를 합의한 대화는 `source_chat`(한 줄 200자 이내 대화 식별자)으로, 정본의 근거 파일이나 문서 인용은 `source_ref`로 적어요. `digest` 명령은 현재 초점, 렌즈, 작업 절차, 주제별 최근 문서를 담은 짧은 마크다운(기본 상한 20줄, 1,200바이트; `--max-lines`와 `--max-bytes`로 조절)을 출력해 세션 시작 지침에 넣어 쓸 수 있어요. Python API에서만 `build_digest(..., include_fresh_count=False)`로 새 기록 개수를 요약에서 뺄 수 있어요.

#### 6. 오프라인 한국어 회상 평가 실측 근거
사건일(`occurred_on`) 도입 효과를 확인하기 위해 로컬 무임베딩(`--no-embed`, 기본 응답 한도 9,000바이트) 조건에서 오프라인 한국어 한 턴 회상 평가를 수행했어요. 전체 평가 방법과 원시 수치는 [한국어 한 턴 회상 평가 결과](benchmarks/korean-recall-results.md)에서 확인할 수 있어요.

| 단계 | 분할 | 전체 상위 3개 정답 | 시간 질문 상위 3개 | 시간 질문 근거와 사건일 | 중앙값 지연 |
| :--- | :--- | ---: | ---: | ---: | ---: |
| 기준선 (도입 전) | dev | 7/11 | 2/6 | 0/6 | 1.243ms |
| 기준선 (도입 전) | holdout | 8/11 | 3/6 | 0/6 | 1.314ms |
| 사건일 도입 후 (P2) | dev | **11/11** | **6/6** | **6/6** | **1.280ms** |
| 사건일 도입 후 (P2) | holdout | **11/11** | **6/6** | **6/6** | **1.270ms** |

해당 실험에서 사건일 도입 후 시간 질문 상위 3개 정답률이 `2/6, 3/6`에서 두 분할 모두 `6/6`으로 올랐어요. 전체 상위 3개 정답률도 `11/11`을 기록했고 사건일 도입 후 응답 지연 중앙값은 약 `1.28ms`(p95 `2.089-2.177ms`)였어요. 다만 이 수치는 `occurred_on` 도입 시 소규모 합성 볼트에서 분할당 14문항(정답 있는 질문 11개, 이 중 시간 질문 6개)으로 측정한 해당 오프라인 실험에 한정된 결과예요. 이후 추가된 기능이나 실사용 대규모 볼트, 네트워크 임베딩 환경의 성능으로 일반화할 수는 없어요.

#### 7. 로컬 우선 완결과 복원 검증 백업 (Local-First)
기억 저장소는 내 컴퓨터 안에 두고 써요. `--no-embed`로 실행하면 검색에 외부 계정이나 네트워크가 전혀 필요 없어요. 함께 제공하는 백업 도구는 임시 폴더에 Git 저장소와 새 기록을 실제로 복원해 색인과 문서를 검사한 뒤 검사를 통과한 백업만 최신본으로 지정해요.

### 어떤 환경에 잘 맞고 어떤 한계가 있나요?

- **잘 맞는 환경**: 한 컴퓨터에서 여러 AI 에이전트를 함께 쓰면서 에이전트가 무엇을 기억하는지 직접 읽고 수정 이력까지 감사하고 싶을 때 가장 잘 맞아요.
- **한계**: 여러 기기에서 같은 문서를 실시간으로 공동 편집해야 하는 환경이라면 별도의 동기화 도구가 필요해요.

## 어떻게 사용하나요?

### 1. 5분 퀵스타트

macOS 또는 Linux 환경에서 **Python 3.11 이상**, **Git**, **FTS5와 trigram 토크나이저를 지원하는 SQLite**만 있으면 바로 시작할 수 있어요. 설치할 때 pip가 빌드 도구를 내려받을 수 있지만 설치를 마친 뒤 실행할 때는 외부 파이썬 패키지가 필요 없어요.

저장소 루트에서 아래 명령을 순서대로 실행해 보세요.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
VAULT="$HOME/Memory/engram-demo"
engram --vault "$VAULT" --no-embed init --domains projects
engram --vault "$VAULT" --no-embed capture "Review the API draft on Friday" --domain projects
engram --vault "$VAULT" --no-embed recall "API draft"
engram --vault "$VAULT" --no-embed build-atlas
engram --vault "$VAULT" --no-embed lint
```

- `capture` 응답에 나오는 `trace_id`가 바로 이어진 `recall` 결과에서 같은 ID와 `source_type: trace`로 보이면 준비가 끝난 거예요. 새 기록은 `reindex`나 야간 정리 전에도 즉시 검색돼요.
- `build-atlas`는 정본 문서의 목차(`ATLAS.md`)를 갱신해요. `lint`는 문서 구조와 링크를 점검해 오류가 있으면 종료 코드 `1`을 반환해요.

반복하는 작업 절차를 기록하고 세션 시작용 요약 마크다운을 뽑아 보려면 아래 명령을 실행해요.

```sh
engram --vault "$VAULT" --no-embed capture "배포 전에 테스트를 실행하고 결과를 기록해요." --kind workflow --source-chat release-meeting
engram --vault "$VAULT" digest --title "세션 시작 메모"
```

정본 문서와 새 기록에서 검색 색인(`.index/engram.db`)을 처음부터 다시 만들려면 아래 명령을 써요. 기존 색인에 들어 있는 유효한 임베딩은 그대로 재사용해요.

```sh
engram --vault "$VAULT" --no-embed reindex --rebuild
```

현재 SQLite 색인 스키마는 **버전 7**이에요. 구버전 색인이 남아 있는 저장소에서도 읽기 전용 조회는 색인 파일을 덮어쓰지 않는 비파괴 방식으로 동작해요. 쓰기 권한으로 `reindex`를 실행해 현행 스키마(v7)로 올릴 때도 기존 문서와 검색어의 임베딩 캐시는 유지돼요.

#### CLI 명령어(11개)와 MCP 도구(2개) 한눈에 보기

| 구분 | 이름 | 역할 |
| :--- | :--- | :--- |
| CLI | `init`, `orient`, `digest` | 저장소 초기화, 현재 상황과 목차 확인(`orient --include-atlas`), 세션 시작 요약 출력 |
| CLI | `recall`, `read`, `capture` | 기억 검색(`--hops 1` 링크 추적), ID로 원문 조회, `traces/fresh/`에 새 기록 추가 |
| CLI | `build-atlas`, `reindex`, `lint` | `ATLAS.md` 목차 갱신, 검색 색인 갱신 및 재구축, 기한 및 구조 점검 |
| CLI | `check-embed`, `mcp` | 임베딩 연결 및 모델 진단, 에이전트 연동용 MCP 서버 실행 |
| MCP | `mem_context`, `mem_capture` | 맥락 조회, 검색, 요약 추림과 원문 이어 읽기(모든 모드), 새 기록 추가(`capture` 및 `rw` 모드 전용) |

### 2. 에이전트와 연결하기 (MCP)

MCP로 연결하면 에이전트가 `mem_context`와 `mem_capture`를 직접 호출할 수 있어요. 아래 설정의 두 절대경로를 실제 가상환경의 `engram` 실행 파일 경로와 기억 저장소 경로로 바꿔 등록하세요. 권한 모드는 에이전트 역할에 맞춰 `--mode` 뒤에 `ro`, `capture`, `rw` 중 하나를 골라요. 정본 마크다운 편집은 별도 파일 시스템 권한을 가진 전담 작성자에게 맡겨요.

**OpenBot** 로컬 MCP 서버 설정:

```json
{
  "name": "engram",
  "transport": "stdio",
  "command": "/absolute/path/to/.venv/bin/engram",
  "args": ["--vault", "/absolute/path/to/vault", "--mode", "capture", "--no-embed", "mcp"]
}
```

**Codex** 사용자 설정 디렉터리의 `config.toml` ([Codex MCP 설정](https://developers.openai.com/codex/mcp/)):

```toml
[mcp_servers.engram]
command = "/absolute/path/to/.venv/bin/engram"
args = ["--vault", "/absolute/path/to/vault", "--mode", "capture", "--no-embed", "mcp"]
```

**Claude Desktop**(`claude_desktop_config.json`)과 **Cursor**(`.cursor/mcp.json`) 설정 ([Claude Desktop 연결](https://py.sdk.modelcontextprotocol.io/get-started/real-host/) / [Cursor 연결](https://cursor.com/guides/coding-agent-mcp)). 연결을 마친 뒤 인자 없이 `mem_context`를 호출해 저장소가 제대로 읽히는지 확인해 보세요.

```json
{
  "mcpServers": {
    "engram": {
      "command": "/absolute/path/to/.venv/bin/engram",
      "args": ["--vault", "/absolute/path/to/vault", "--mode", "capture", "--no-embed", "mcp"]
    }
  }
}
```

#### 선택형 MCP 로컬 로그 (기본 꺼짐)
MCP 호출 기록을 로컬에 남기는 선택형 로그는 기본으로 꺼져 있어요. 실행 환경에 `ENGRAM_TELEMETRY_LOG=1`을 설정하거나 저장소에 `.index/.telemetry_enabled` 파일을 두면 켜져요. 새 기록은 `.index/telemetry.jsonl`에 쌓이고, 파일이 교체되면 직전 로그는 `.index/telemetry.prev.jsonl`에 남아요.

- **민감한 정보 주의**: 성능 지표 외에 성공한 호출의 검색어, ID, 저장 본문 미리보기 같은 민감한 정보가 파일에 남을 수 있어요.
- **읽기 전용(`ro`) 모드 주의**: `ro` 모드로 실행해도 기존 `.index` 디렉터리에 쓰기 권한이 있으면 이 로그를 기록할 수 있어요.
- **끄기와 기존 로그**: 기록을 멈추려면 `ENGRAM_TELEMETRY_LOG` 환경변수를 해제하고 `.index/.telemetry_enabled` 표시 파일도 삭제해야 해요. 꺼도 기존에 기록된 로그 파일은 그대로 남아요.
- **외부 전송과 구별**: 이 로그는 저장소 `.index/` 안에만 남는 로컬 파일이며 아래 선택형 임베딩 같은 외부 API 전송과는 별개예요.

### 3. 선택적 임베딩 가이드 (의미 검색 확장)

단어가 정확히 일치하지 않아도 뜻이 비슷한 기억을 찾고 싶다면 문장을 숫자 벡터로 바꾸는 임베딩을 켤 수 있어요.

기본 설정은 Gemini 임베딩을 시도해요. 실행 환경에 API 키가 있으면 검색할 때 검색어를, `reindex`를 실행할 때 임베딩이 필요한 문서와 새 기록을 Gemini에 보낼 수 있어요. 다만 선택형 의미 검색을 켠 상태에서도 MCP `mem_context`의 기본 검색 모드(`search: "auto"`)는 일부 강한 로컬 일치에서 외부 호출을 생략해요. 로컬 검색만 쓰려면 `search: "lexical"`을, 임베딩이 구성된 환경에서 의미 검색을 요청하려면 `search: "hybrid"`를 지정해요. 같은 검색어의 벡터가 캐시에 있으면 다시 요청하지 않고 읽기 전용 서버도 기존 캐시를 읽을 수 있어요. Engram이 Gemini에 보내는 임베딩 요청을 완전히 차단하려면 기록, 재색인, 검색 명령과 각 MCP 서버의 실행 인자 모두에 `--no-embed`를 넣어요. 검색 결과는 요청한 AI 앱에 전달돼요. 그 앱이 모델에 보내는 내용은 앱 설정에 따라 달라져요. 이 외부 API 전송은 앞 절의 로컬 MCP 로그와 별개예요.

#### 임베딩 없이 시작하기
외부 API 키 없이 로컬에서만 검색하려면 명령 이름 앞에 전역 옵션 `--no-embed`를 넣어요(MCP 설정도 같은 순서). 이 모드에서도 단어, 트라이그램, 별칭으로 검색하고 문서 링크를 따라갈 수 있어요.

#### 기본 내장 Gemini 어댑터 켜기
기본 어댑터(`engram/embeddings.py`)는 Google Gemini API 기준이에요. 실행 환경의 비밀 관리 도구로 `GEMINI_API_KEY`를 설정하거나 전역 옵션 `--api-key-file`로 키 파일 경로를 지정한 뒤 샘플 저장소에서 동작을 확인해 보세요.

```sh
engram --vault "$VAULT" check-embed
engram --vault "$VAULT" reindex
engram --vault "$VAULT" recall "API review schedule"
```

필요하면 `--embed-model`과 `--embed-dim` 전역 옵션으로 모델명과 벡터 차원을 지정할 수 있어요. 임베딩을 켜면 문서 내용과 검색어가 Gemini API로 전송될 수 있으므로 외부 전송을 원치 않는 개별 문서는 파일 맨 위 메타데이터 영역에 `no_embed: true`를 적어 제외하세요. 검색어나 개별 기록도 Gemini에 보내고 싶지 않다면 `--no-embed`를 유지해요.

#### OpenAI, Ollama 등 다른 임베딩 제공자 연결하기
다른 제공자를 쓰려면 텍스트를 숫자 벡터로 바꿔 주는 어댑터 파이썬 코드를 교체해야 해요.

1. `engram/embeddings.py`의 `GeminiEmbedder`를 참고해 `EmbedConfig`를 받는 어댑터를 작성해요. 검색어 하나에는 `embed(text)`, 여러 기록에는 `embed_batch(texts, *, batch_size=20)`를 사용하고 배치 결과는 입력과 같은 수와 순서로 반환해요. 각 벡터의 차원이 맞고 모든 값이 유한하며 길이가 0보다 큰지 확인한 뒤 `normalize_vector`로 정규화해 `array.array("f")`로 반환해요. 요청 실패는 `EmbeddingError`로 알려요.
2. `engram/index.py`의 `EngramIndex`가 새 어댑터를 생성하도록 연결해요. `check-embed`는 `engram/cli.py`에서 어댑터를 따로 생성해 `api_key()`, `list_embedding_models()`, `embed(text)`를 호출해요. 진단 명령도 함께 바꾸려면 새 제공자의 인증과 모델 조회 방식에 맞춰 연결해요.
3. 문서 벡터의 캐시 키는 `(content_hash, model, dim)`이며 제공자 이름을 따로 저장하지 않아요. 서로 다른 제공자나 모델 버전에는 고유한 모델 식별자를 사용해요. 어댑터에서 실제 모델명으로 변환한 뒤 `--embed-model`과 `--embed-dim`을 지정해 `reindex`를 실행해요. 같은 모델명과 차원을 재사용하면 이전 벡터가 선택될 수 있어요.

### 4. 일상 운영 템플릿, 테스트, 라이선스

실제 에이전트 팀에 바로 도입할 수 있도록 운영 템플릿 세 가지를 함께 제공해요.

- **에이전트 기록 규칙**: 사용 중인 에이전트 지침에 [기록 규칙](templates/agent-memory-rules.md)을 추가해 세션 시작 시 `mem_context`로 맥락을 살펴보고 `view: "summary"`로 후보를 추린 뒤 `ids`로 원문을 조회해요. 긴 글은 응답의 `next_cursor`를 다음 요청의 `cursor`로 넘겨 이어 읽어요. 오래 남길 사실은 `mem_capture`(정본 갱신 시 `entities`에 정본 ID 포함)로 기록해요.
- **일일 정리(Dreaming) 루틴**: 지정한 전담 작성자 한 명에게 [일일 정리 프롬프트](templates/dreaming-routine-prompt.md)를 맡겨 주세요. 프롬프트에는 정리 전후(`before`/`after`) 배치 검증, 기존 근거와 미해결 항목 유지, 고위험(`stakes: high`) 및 불확실한 기록의 확인 대기 등록, 백업 구성 시 사전 검사 절차가 담겨 있어요. 실행 일정은 사용 중인 에이전트 환경의 스케줄러에서 설정하면 돼요.
- **복원 검증 백업**: [백업 예제](templates/backup-example.sh)는 `ENGRAM_MEMORY_ROOT` 아래의 Git 저장소 세 개(`personal`, `work`, 신뢰하는 엔진 체크아웃 `.engram`)를 대상으로 해요. 세 저장소에 첫 커밋을 만들고 새 기록을 제외한 변경 사항을 커밋해 둔 뒤 별도의 `ENGRAM_BACKUP_ROOT`를 지정해 실행해 보세요. 임시 경로에서 실제 복원과 무결성 검사를 마친 뒤에만 백업을 게시해요.

저장소 루트에서 일반 사용자 권한으로 전체 테스트를 실행할 수 있어요.

```sh
python3 -m unittest discover -s tests
```

이 프로젝트는 [MIT 라이선스](LICENSE)를 따라요.

# Engram

[English](README.en.md)

어제 한 에이전트와 정한 내용을 오늘 다른 에이전트가 바로 찾아볼 수 있어요. **Engram**은 여러 AI가 함께 쓰는 로컬 기억 저장소예요. 중요한 기록은 모두 내 컴퓨터에 일반 마크다운 파일로 남고 Git으로 변경 이력을 투명하게 관리해요.

## AI 메모리 시스템이 왜 필요할까요?

AI와 꾸준히 일하다 보면 비슷한 불편을 자주 겪어요.

- 어제 분명히 합의한 작업 규칙이나 취향을 오늘 새 채팅을 열자마자 AI가 잊고 처음부터 다시 물어봐요.
- 코딩 도우미, 리서치 에이전트, 일정 정리 에이전트처럼 여러 AI를 함께 쓰기 시작하면 각자 다른 내용을 기억해요. 같은 메모 파일을 동시에 고치다 앞선 기록을 덮어써 버리기도 해요.

**AI 메모리 시스템**은 여러 AI가 일하기 전에 먼저 찾아보고 나중에도 쓸 결정과 사실을 남겨 두는 공용 노트예요. Engram은 여기서 역할을 깔끔하게 나눴어요. 여러 에이전트는 작업 중에 메모를 쌓아 두기만 하고 지정된 편집자 한 명이 근거를 확인해 정본에 반영해요. 정본은 모든 에이전트가 다음 작업에서 기준으로 삼는 최종 문서예요.

## 한눈에 보는 동작 흐름

```mermaid
flowchart LR
    agents["여러 AI 에이전트"] --> mcp["MCP 서버 (ro / capture / rw)"]
    mcp --> fresh["새 기록 (traces/fresh/)"]
    fresh --> idx["SQLite 검색 색인 (.index/engram.db)"]
    fresh --> writer["전담 편집자 1명 (Dreaming)"]
    writer --> vault["Git 정본 마크다운 (memories/, lenses/)"]
    vault --> idx
    idx --> mcp
    idx -.-> embed["선택 기능: Gemini 의미 검색"]
```

전체 흐름은 세 단계로 단순하게 돌아가요(읽기/쓰기 분리, CQRS).

1. **작업 중에 메모를 남기기만 해요.** 에이전트가 새 사실을 기록하면 `traces/fresh/`에 메모 한 건이 JSON 파일 하나로 저장돼요. 기존 정본을 직접 수정하지 않으니 여러 에이전트가 한 문서를 덮어쓸 걱정을 덜 수 있어요.
2. **정리 전에도 찾아볼 수 있어요.** Engram은 메모를 저장하면 바로 로컬 전문 검색 색인에 반영해요. 새 메모의 임베딩은 나중에 `reindex`를 실행할 때 만들어요. 색인 갱신이 지연되면 기록 결과의 `index_error`에서 원인을 확인할 수 있어요.
3. **정해 둔 시간에 정본으로 정리해요.** 작성자 한 명이 근거가 확인된 메모를 주제별 기억(`memories/`)과 판단의 기준을 담은 렌즈(`lenses/`)에 반영해요. 반영을 마친 메모는 `traces/settled/`로 옮겨 함께 커밋해요. 더 이상 쓰지 않는 정본은 `dormant/`에 보관해요. 이 정리 작업을 **Dreaming**이라고 해요(추가 전용 수집과 야간 압축, LSM-Tree Compaction). 작성자와 실행 일정은 아래 템플릿으로 직접 설정해요.

## 여러 AI가 함께 써도 무너지지 않는 여섯 가지 설계

### 1. 메모는 각자 남기고 정본은 한 명만 고쳐요 (단일 작성자 원칙, Single-Writer Principle)

여러 에이전트가 같은 노트를 동시에 편집하면 내용이 꼬이거나 앞선 기록이 사라지기 쉬워요. Engram에서는 두 에이전트가 같은 회의에서 서로 다른 결정을 기록해도 각각 별도 파일이 생겨요. 전담 작성자는 두 메모의 근거를 확인한 뒤 정본을 한 번만 편집해요. 에이전트들이 같은 문장을 따로 덮어쓸 필요가 없으니 기록이 충돌할 일을 줄여요.

### 2. 사람이 읽는 정본과 검색용 색인을 분리해요 (재생 가능한 파생 색인, Derived Materialized Index)

정본은 일반 텍스트 편집기로 열어 읽을 수 있는 마크다운 파일이에요. Git에 커밋한 변경 내역은 원할 때 비교하거나 이전 상태로 되돌릴 수 있어요. 빠른 검색을 맡는 SQLite 파일(`.index/engram.db`)은 정본과 새 기록에서 뽑아낸 파생 색인이에요. Engram은 파일 상태를 비교해 달라진 파일만 다시 읽어요. 읽기 전용 모드에서는 사용 가능한 디스크 색인을 직접 조회하고, 아직 반영되지 않은 변경분은 메모리에서 합쳐요. 색인 파일이 망가져도 정본과 새 기록만 있으면 언제든 처음부터 다시 만들 수 있어요.

### 3. 에이전트 역할에 맞춰 최소 권한만 열어 줘요 (최소 권한 격리, Capability-Based Access Control)

모든 에이전트에게 중요한 결정을 기록할 권한까지 줄 필요는 없어요. MCP는 에이전트가 로컬 프로그램에 작업을 요청하는 규약이에요. Engram의 MCP 서버를 시작할 때 에이전트 역할에 맞춰 세 가지 권한 중 하나를 골라요.

- `ro`: 조회와 검색
- `capture`: 조회, 검색, 일반 기록 추가
- `rw`: 일반 기록에 더해 결정(`decision`)과 중요 기록(`stakes: high`) 추가

이 설정은 MCP 도구에만 적용돼요. 에이전트가 별도로 가진 파일 접근 권한은 실행 환경에서 관리해요. 정본을 편집할 권한은 지정된 작성자에게만 주세요.

### 4. 오래된 기억과 깨진 연결을 규칙으로 점검해요

기억은 쌓아 두기만 해서는 금세 낡아 버려요. 진행 중인 결정과 열린 과제에는 검토 기한(`review_by`)을 적어 두고 `lint` 명령으로 다음 항목을 점검할 수 있어요.

- 기한이 지났거나 필수 기한이 빠진 기록, 끊어진 내부 링크, 잘못된 문서 형식
- 별도 검토 기한이 없는 활성 문서 중 마지막 갱신 후 90일을 초과한 일반 기억과 180일을 초과한 렌즈
- 요약 길이 초과, `COMPASS.md`의 60줄 상한 초과, 비교 가능한 임베딩이 있는 문서의 중복 후보

활성 기억이나 렌즈의 본문이 UTF-8 기준 12,000바이트를 넘으면 `MEMORY_TOO_LARGE` 경고가 나와요. `## History` 아래의 이력은 크기에서 빼요. 정리할 때 개요는 원래 노트에 두고 상세 절차는 링크로 연결한 별도 노트로 옮길 수 있어요. 이 경고만으로 야간 정리 작업이 시작되지는 않아요.

중요 기록은 `stakes: high`로 표시해요. 전담 작성자는 이를 정리하면서 사람이 확인해야 할 결정으로 남길 수 있어요.

### 5. 필요한 문서만 단계별로 골라 읽어요 (단계적 맥락 로딩, Progressive Disclosure)

에이전트는 `mem_context` 한 번으로 현재 상황과 필요한 기록을 함께 읽을 수 있어요. 응답 한도는 기본 9,000바이트예요.

1. 인자 없이 호출하면 `COMPASS.md`의 현재 상황, 렌즈 목록, 작업 절차(`workflow`) 최대 열 개, 주제별 문서 수, 아직 정리하지 않은 새 기록의 요약을 받아요. 주제마다 최근 문서 ID도 최대 네 개 보여 줘요. 색인이 없으면 목차에 적힌 순서를 사용해요. 현재 상황을 읽을 때 `include_atlas: true`를 넣으면 전체 목차를, `domain`을 넣으면 해당 주제의 목차를 받아요. 새 기록의 요약이 필요 없으면 `include_fresh: false`를 넣어요.
2. 질문이 있으면 `query`를 넣어요. 관련 기록 중 상위 세 건까지 본문을 함께 받고, 나머지는 짧은 발췌문으로 훑어볼 수 있어요. 본문이 길고 검색어와 일치하는 구절이 있으면 그 주변을 먼저 보여 줘요. 현재 상황도 같이 보려면 `orient: true`를 더해요.
3. 문서 ID를 알고 있으면 `ids`에 최대 열 개를 담아 한 번에 읽어요. 본문이 응답 한도에서 잘리면 `body_truncated`가 표시돼요.

명령줄에서는 `orient --include-atlas`로 현재 상황과 목차를 함께 봐요. `recall`은 검색, `read`는 ID 조회, `capture`는 기록에 써요.

검색은 단어와 연속된 세 글자(트라이그램)를 함께 찾고 띄어쓰기 차이도 처리해요. 문서에 한영 별칭을 적어 두면 다른 언어의 이름으로도 찾을 수 있어요. 임베딩을 켜면 뜻이 비슷한 문서의 순위까지 반영해요. 각 검색 목록의 순위를 합산하는 방식을 RRF라고 해요. `recall`에 `--hops 1`을 주면 문서 링크를 한 단계 따라가요.

중요한 결정을 새로 내리거나 바로잡을 때는 정본 머리말의 `source_trace_ids`에 근거가 된 기록 ID를 목록으로 남길 수 있어요. 예를 들어 `source_trace_ids: [trc_example]`에서 예시 값을 실제 ID로 바꿔요. 정본을 ID로 읽으면 이 목록이 함께 와요. 목록이 응답 한도를 넘으면 앞부분을 싣고 빠진 개수를 `source_trace_ids_omitted`에 표시해요. 정리된 기록의 원문은 `mem_context`에 해당 ID와 `include_history: true`를 주면 확인할 수 있어요. 결론을 합칠 때는 여전히 유효한 근거만 이어받아요. 반증된 결론의 근거는 이전 결론의 History에 남기고, 같은 출처를 여러 번 옮겨 적은 기록은 증거 하나로 봐요.

시행일처럼 한 사건의 날짜가 명확하면 정본 머리말에 `occurred_on: 2031-03-12` 또는 `occurred_on: 2031-03`을 적어요. 날짜가 불분명하거나 여러 사건이 섞인 문서에서는 이 필드를 생략해요. 예를 들어 “지난달 수문 절차”를 찾으면 검색어와 관련된 문서 중 지난달에 시행된 절차가 가산점을 받아요. `updated`는 편집일이고 `review_by`는 다음 검토일이에요.

매번 반복하는 순서는 `workflow`로 기록해요. 예를 들어 배포 전에 무엇을 확인하는지 적고, 나중에 `mem_context`의 `kind`를 `workflow`로 지정해 찾아볼 수 있어요. 아래 예제에서 `source_chat`은 절차를 합의한 대화를 가리켜요. 한 줄에 200자 이내로 대화 식별자를 적어요. 정본에서 근거 파일이나 문서를 인용할 때는 `source_ref`를 써요.

```sh
engram --vault "$VAULT" --no-embed capture "배포 전에 테스트를 실행하고 결과를 기록해요." --kind workflow --source-chat release-meeting
engram --vault "$VAULT" digest --title "세션 시작 메모"
```

`digest`는 현재 초점, 렌즈, 작업 절차와 주제별 최근 문서를 담은 짧은 마크다운을 출력해요. 세션 시작 지침에 넣고 싶을 때 쓸 수 있어요. 기본 상한은 20줄과 1,200바이트이고, `--max-lines`와 `--max-bytes`로 조절해요.

### 6. 내 컴퓨터에서 완결하고 복원까지 검증해요 (로컬 우선, Local-First)

기억 저장소는 내 컴퓨터 안에 두고 써요. `--no-embed`로 실행하면 검색에 외부 계정이나 네트워크가 전혀 필요 없어요. 백업 도구는 임시 폴더에 Git 저장소와 새 기록을 실제로 복원해 색인과 문서를 검사해요. 검사를 통과한 백업만 최신본으로 지정해요.

## 기존 AI 메모리 방식과 비교해요

| 방식 | 기억 저장과 검색 | 여러 AI 동시 작업 | 이력 관리와 최신성 점검 |
| :--- | :--- | :--- | :--- |
| 플랫폼 내장 메모리 | 서비스 내부에 저장하고 해당 화면이나 대화에서 조회해요 | 다른 플랫폼의 에이전트와는 기억을 공유하기 어려워요 | 열람, 수정, 내보내기 기능이 서비스마다 달라요 |
| 벡터 검색 기반 시스템 | 질문과 의미가 비슷한 문서 조각을 찾아와요 | 동시 쓰기와 정본 병합 방식은 구현에 따라 달라요 | 원문 보관, 버전 관리, 검토 기한을 구현에 따라 따로 정해요 |
| 에이전트의 마크다운 직접 편집 | 공유 폴더의 마크다운 노트를 직접 읽고 검색해요 | 같은 파일을 동시에 고칠 때의 충돌 규칙을 따로 정해야 해요 | Git으로 이력은 남길 수 있지만 기한과 링크 점검은 별도예요 |
| **Engram** | **로컬 Git 정본과 공용 메모함을 함께 검색해요** (단어, 별칭, 링크, 선택적 의미 검색) | **에이전트는 별도 메모만 남기고 전담 작성자 1명이 정본에 병합해요** | **Git으로 변경 이력을 관리하고 `lint`로 검토 기한, 노후 문서, 끊어진 링크를 점검해요** |

## 어떤 환경에 잘 맞나요?

한 컴퓨터에서 여러 AI 에이전트를 함께 쓰면서 에이전트가 무엇을 기억하는지 직접 읽고 수정 이력까지 확인하고 싶을 때 가장 잘 맞아요. 여러 기기에서 같은 문서를 실시간으로 공동 편집해야 한다면 별도의 동기화 도구가 필요해요.

## 5분 만에 직접 써 봐요

macOS 또는 Linux 환경에서 **Python 3.11 이상**, **Git**, **FTS5와 trigram 토크나이저를 지원하는 SQLite**만 있으면 시작할 수 있어요. 설치할 때는 pip가 빌드 도구를 내려받을 수 있지만 설치를 마친 뒤 실행할 때는 외부 파이썬 패키지가 필요 없어요. 저장소 루트에서 아래 명령을 순서대로 실행해 보세요.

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

기록이 저장되면 `capture` 응답에 `trace_id`가 나와요. `recall` 결과에서 같은 ID와 `source_type: trace`를 확인해 보세요. `build-atlas`로 정본 문서의 목차(`ATLAS.md`)를 갱신해요. `lint`는 문서 구조와 링크를 점검해 오류가 있으면 종료 코드 `1`을 반환해요. 새 기록은 밤에 정리되기 전에도 바로 검색돼요.

정본 문서와 새 기록에서 검색 색인(`.index/engram.db`)을 다시 만들려면 아래 명령을 실행해요. 기존 색인에 들어 있는 유효한 임베딩은 그대로 재사용해요. 기존 저장소는 파일을 v6 구조로 옮긴 다음 쓰기 권한으로 `reindex`를 실행해요. 버전 5 색인을 버전 6으로 갱신해도 문서와 검색어의 임베딩 캐시는 유지돼요.

```sh
engram --vault "$VAULT" --no-embed reindex --rebuild
```

## 단어가 달라도 뜻이 비슷한 기록을 찾을 수 있어요

단어가 정확히 일치하지 않아도 뜻이 비슷한 기억을 찾고 싶다면 문장을 숫자로 표현하는 임베딩을 활용할 수 있어요.

기본 설정은 Gemini 임베딩을 시도해요. 키가 있으면 검색할 때 검색어를, `reindex`를 실행할 때 임베딩이 필요한 문서와 새 기록을 Gemini에 보낼 수 있어요. 같은 검색어의 벡터가 캐시에 있으면 다시 요청하지 않아요. 읽기 전용 서버도 기존 캐시를 읽을 수 있어요. Engram이 Gemini에 보내는 요청을 끄려면 기록, 재색인, 검색 명령과 각 MCP 서버의 실행 인자 모두에 `--no-embed`를 넣어요. 검색 결과는 요청한 AI 앱에 전달돼요. 그 앱이 모델에 보내는 내용은 앱의 설정에 따라 달라져요.

### 1. 임베딩 없이도 바로 시작할 수 있어요
외부 API 키 없이 로컬에서만 검색하려면 명령 이름 앞에 전역 옵션 `--no-embed`를 넣어요. MCP 설정도 같은 순서를 써요. 이 모드에서도 단어, 트라이그램, 별칭으로 검색하고 문서 링크를 따라갈 수 있어요.

### 2. 기본 내장 어댑터는 Gemini API 기준이에요
현재 코드(`engram/embeddings.py`)의 기본 어댑터는 Google Gemini API에 맞춰 구현돼 있어요. 실행 환경의 비밀 관리 도구로 `GEMINI_API_KEY`를 설정하거나 전역 옵션 `--api-key-file`로 키 파일 경로를 지정한 뒤 샘플 저장소에서 먼저 동작을 확인해 보세요.

```sh
engram --vault "$VAULT" check-embed
engram --vault "$VAULT" reindex
engram --vault "$VAULT" recall "API review schedule"
```

필요하면 `--embed-model`과 `--embed-dim` 전역 옵션으로 모델명과 벡터 차원을 지정할 수 있어요. 임베딩을 켜면 문서 내용과 검색어가 Gemini API로 전송될 수 있으므로 외부 전송을 원치 않는 개별 문서는 파일 맨 위의 메타데이터 영역에 `no_embed: true`를 적어 제외하세요. 검색어나 개별 기록도 Gemini에 보내고 싶지 않다면 `--no-embed`를 유지해요.

### 3. 다른 임베딩 제공자는 어떻게 연결하나요?
기본 설치가 제공하는 어댑터는 Gemini예요. OpenAI나 Ollama 같은 다른 제공자를 쓰려면 파이썬 코드를 교체해야 해요. 어댑터는 텍스트를 받아 검색에서 비교할 숫자 벡터로 바꿔 주는 코드예요.

1. `engram/embeddings.py`의 `GeminiEmbedder`를 참고해 `EmbedConfig`를 받는 어댑터를 작성해요. 검색어 하나에는 `embed(text)`, 여러 기록에는 `embed_batch(texts, *, batch_size=20)`를 사용해요. 배치 결과는 입력과 같은 수와 순서로 반환해요. 각 벡터의 차원이 맞고 모든 값이 유한하며 길이가 0보다 큰지 확인한 뒤 `normalize_vector`로 정규화해 `array.array("f")`로 반환해요. 요청 실패는 `EmbeddingError`로 알려요.
2. `engram/index.py`의 `EngramIndex`가 새 어댑터를 생성하도록 연결해요. `check-embed`는 `engram/cli.py`에서 어댑터를 따로 생성하고 `api_key()`, `list_embedding_models()`, `embed(text)`를 호출해요. 이 진단 명령도 바꾸려면 새 제공자의 인증과 모델 조회 방식에 맞춰 연결해요.
3. 문서 벡터의 캐시 키는 `(content_hash, model, dim)`이에요. 제공자 이름을 따로 저장하지 않으므로 서로 다른 제공자나 모델 버전에는 고유한 모델 식별자를 사용해요. 어댑터에서 그 식별자를 실제 모델명으로 변환한 뒤 `--embed-model`과 `--embed-dim`을 지정해 `reindex`를 실행해요. 같은 모델명과 차원을 재사용하면 이전 벡터가 선택될 수 있어요.

## 에이전트와 연결하기 (MCP)

MCP(Model Context Protocol)로 연결하면 에이전트가 Engram의 검색과 기록 도구를 호출할 수 있어요. 아래 설정에서 두 개의 절대경로를 실제 가상환경의 `engram` 실행 파일 경로와 기억 저장소 경로로 바꿔 등록하세요.

모든 모드에서 `mem_context`로 기억을 읽을 수 있어요. 새 메모를 남기는 `mem_capture`는 `capture`와 `rw` 모드에서만 쓸 수 있어요. 권한 모드는 에이전트 역할에 맞춰 `--mode` 뒤에 `ro`, `capture`, `rw` 중 하나를 골라요. 정본 마크다운 편집은 MCP 도구 대신 별도의 파일 시스템 권한을 가진 전담 작성자가 맡아요.

**OpenBot**에서 로컬 MCP 서버를 등록할 때 사용할 설정값이에요.

```json
{
  "name": "engram",
  "transport": "stdio",
  "command": "/absolute/path/to/.venv/bin/engram",
  "args": ["--vault", "/absolute/path/to/vault", "--mode", "capture", "--no-embed", "mcp"]
}
```

**Codex**에서는 사용자 설정 디렉터리의 `config.toml`에 아래 내용을 추가해요. [Codex MCP 설정](https://developers.openai.com/codex/mcp/)

```toml
[mcp_servers.engram]
command = "/absolute/path/to/.venv/bin/engram"
args = ["--vault", "/absolute/path/to/vault", "--mode", "capture", "--no-embed", "mcp"]
```

**Claude Desktop**의 `claude_desktop_config.json`과 **Cursor**의 프로젝트 파일 `.cursor/mcp.json`에는 아래 설정을 사용해요. 연결을 마친 뒤 인자 없이 `mem_context`를 호출해 저장소가 정상적으로 읽히는지 확인해 보세요. [Claude Desktop 연결](https://py.sdk.modelcontextprotocol.io/get-started/real-host/) / [Cursor 연결](https://cursor.com/guides/coding-agent-mcp)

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

## 일상 운영: 기록 규칙, 야간 정리, 복원 검증 백업

실제 에이전트 팀에 바로 도입할 수 있도록 운영 템플릿 세 가지를 함께 제공해요.

- **에이전트 기록 규칙**: 사용 중인 에이전트 지침에 [기록 규칙](templates/agent-memory-rules.md)을 추가해 세션을 시작할 때 `mem_context`로 최근 기록을 살펴보고, 오래 남길 사실은 `mem_capture`로 기록해요.
- **일일 정리(Dreaming) 루틴**: 지정한 전담 작성자 한 명에게 [일일 정리 프롬프트](templates/dreaming-routine-prompt.md)를 맡겨 주세요. 실행 일정은 사용 중인 에이전트 환경의 스케줄러에서 설정하면 돼요.
- **복원 검증 백업**: [백업 예제](templates/backup-example.sh)는 `ENGRAM_MEMORY_ROOT` 아래의 Git 저장소 세 개(`personal`, `work`, 신뢰하는 엔진 체크아웃 `.engram`)를 대상으로 해요. 세 저장소에 첫 커밋을 만들고 새 기록을 제외한 변경 사항을 커밋해 둔 뒤 별도의 `ENGRAM_BACKUP_ROOT`를 지정해 실행해 보세요. 임시 경로에서 실제 복원과 무결성 검사를 마친 뒤에만 백업을 게시해요.

## 테스트와 라이선스

저장소 루트에서 일반 사용자 권한으로 아래 명령을 실행하면 전체 테스트를 돌려 볼 수 있어요.

```sh
python3 -m unittest discover -s tests
```

이 프로젝트는 [MIT 라이선스](LICENSE)를 따라요.

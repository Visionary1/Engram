# Engram

[English](README.en.md)

**Engram은 여러 AI 에이전트가 내 컴퓨터의 한 폴더에 기억을 남기고 함께 찾아 쓰는 도구예요.**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/shared-memory-ko-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/shared-memory-ko-light.svg">
  <img alt="기획 에이전트가 금요일에 API 초안을 검토한다고 저장해요. 새 대화에서 개발 에이전트가 같은 기록을 찾아 금요일이라고 답해요." src="docs/assets/shared-memory-ko-light.svg" width="100%">
</picture>

기획 에이전트가 남긴 일정을 개발 에이전트가 찾으려면 둘을 같은 기억 폴더에 연결하세요. 대화에서 따로 저장한 내용만 공유해요.

- **바로 찾을 수 있어요.** 새 기록은 정리하기 전에도 단어로 검색할 수 있어요.
- **여러 에이전트가 동시에 기록할 수 있어요.** 각자 별도 파일에 메모를 남기고 한 명이 검토해 공통 노트에 반영해요.
- **무엇이 바뀌었는지 보여요.** 검토한 노트는 마크다운 파일로 직접 읽고 Git에 커밋한 버전끼리 비교하거나 되돌릴 수 있어요.

---

## 기억 저장소는 어떻게 생겼나요?

프로그램을 설치하는 소스 폴더와 기억을 보관하는 폴더는 따로 둬요. 아래에서 `$VAULT`는 기억을 보관하는 폴더예요. 에이전트가 처음 남긴 메모를 `원기록`, 검토를 거쳐 공통 기준이 된 노트를 `정본`이라고 불러요.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-ko-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-ko-light.svg">
  <img alt="traces/에는 원기록, memories/에는 검토한 노트가 있어요. COMPASS.md는 지금 확인할 일, ATLAS.md는 활성 노트의 목차를 보여줘요." src="docs/assets/architecture-ko-light.svg" width="100%">
</picture>

<details>
<summary>실제 폴더 구조 전체 보기</summary>

```text
$VAULT/
├── COMPASS.md          지금 집중할 일과 확인할 질문
├── ATLAS.md            주제별 노트와 판단 기준을 찾는 목차
├── traces/
│   ├── fresh/          아직 검토하지 않은 원기록 (JSON)
│   └── settled/        검토를 마친 원기록
├── memories/
│   └── projects/       프로젝트별 정본을 두는 예시 폴더
├── lenses/             반복해서 쓰는 판단 기준
├── dormant/            더 이상 쓰지 않는 예전 노트
├── .index/             다시 만들 수 있는 검색 색인
└── .git/               커밋한 파일의 변경 이력
```

아래 예제로 새 저장소를 만들면 `projects/`와 두 원기록 폴더는 비어 있어요. 첫 기록을 저장하면 `traces/fresh/`에 JSON 파일이 생기고 색인을 만들면 `.index/engram.db`가 생겨요. 검토를 거친 뒤에야 `memories/projects/api-review.md` 같은 노트를 작성해요.

</details>

### `COMPASS.md`와 `ATLAS.md`는 어떻게 다른가요?

- **지금 뭘 확인해야 하지?** 정리를 맡은 에이전트가 `COMPASS.md`에 우선순위와 확인할 일을 적어 둬요. 검토 날짜가 금요일인지 월요일인지 기록이 엇갈리면 여기에 질문을 남겨요.
- **검토한 노트는 어디 있지?** `build-atlas`를 실행하면 현재 쓰는 주제별 노트와 판단 기준을 모아 `ATLAS.md`를 다시 만들어요. 아직 검토하지 않은 기록은 검색할 수 있지만 이 목차에 올라가지는 않아요.

---

## 새 기록이 공통 노트가 되기까지

기획 에이전트가 API 초안 검토 일정을 저장하면 `traces/fresh/`에 새 파일이 생겨요. 개발 에이전트는 이 기록을 바로 검색할 수 있어요.

`Dreaming`은 전담 에이전트 한 명이 근거를 확인해 공통 노트에 반영할 내용을 정하는 과정이에요. [일일 정리 프롬프트](templates/dreaming-routine-prompt.md)를 직접 실행하거나 에이전트 도구에서 원하는 시간에 예약하세요.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/dreaming-ko-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/dreaming-ko-light.svg">
  <img alt="새 기록은 바로 검색할 수 있어요. Dreaming에서 전담 에이전트가 근거를 검토해 일반 기록은 확인 후 노트에 반영하고 불확실하거나 중요한 기록은 사람이 확인하도록 남겨요." src="docs/assets/dreaming-ko-light.svg" width="100%">
</picture>

1. **근거를 대조해요.** 새 기록을 기존 노트와 비교해 누가 어떤 근거로 일정을 정했는지 확인해요.
2. **반영하거나 확인을 기다려요.** 금요일로 확정한 근거가 있으면 프로젝트 노트에 일정과 원기록 ID를 남겨요. 근거가 불분명하거나 기록이 엇갈리거나 중요한 판단이 필요하면 `COMPASS.md`의 `Needs Confirmation`에 질문을 남겨 사람이 확인하게 해요.
3. **원본을 보관해요.** 검토한 원기록은 `traces/fresh/`에서 `traces/settled/`로 그대로 옮겨요. `ATLAS.md`를 갱신하고 누락이 없는지 검사한 뒤 변경한 노트와 함께 Git에 커밋해요.

---

## 언제 유용한가요?

한 컴퓨터에서 여러 AI 도구를 오가며 같은 결정을 이어서 쓰고 싶을 때 잘 맞아요. 결정의 근거를 원기록까지 거슬러 확인하고 `lint`로 검토 기한이 지난 노트와 끊어진 링크를 찾을 수 있어요. 여러 기기에서 실시간으로 편집하려면 별도의 동기화 도구가 필요해요.

<details>
<summary>내장 메모리, 벡터 검색, 마크다운 직접 편집과 비교하기</summary>

| 방식 | 기억 저장과 검색 | 여러 AI 동시 작업 | 이력 관리와 최신성 점검 |
| :--- | :--- | :--- | :--- |
| 플랫폼 내장 메모리 | 서비스 내부에 저장하고 해당 화면이나 대화에서 조회해요 | 다른 플랫폼의 에이전트와는 기억을 공유하기 어려워요 | 열람, 수정, 내보내기 기능이 서비스마다 달라요 |
| 벡터 검색 | 질문과 의미가 비슷한 문서 조각을 찾아와요 | 동시 쓰기와 정본 병합 방식은 구현에 따라 달라요 | 원문 보관, 버전 관리, 검토 기한을 구현에 따라 따로 정해요 |
| 에이전트의 마크다운 직접 편집 | 공유 폴더의 마크다운 노트를 직접 읽고 검색해요 | 같은 파일을 동시에 고칠 때의 충돌 규칙을 따로 정해야 해요 | Git으로 이력은 남길 수 있지만 기한과 링크 점검은 별도예요 |
| **Engram** | **로컬 Git 정본과 새 원기록을 함께 검색해요** (단어, 세 글자 조각, 별칭, 링크, 선택형 의미 검색) | **에이전트는 별도 원기록만 추가하고 전담 작성자 1명이 정본에 병합해요** | **Git으로 이력을 감사하고 복구하며 `lint`로 검토 기한, 노후 문서, 끊어진 링크를 점검해요** |

</details>

---

## 5분 만에 시작하고 첫 성공 확인하기

### 설치 조건

macOS 또는 Linux 환경에서 **Python 3.11 이상**, **Git**, **FTS5와 trigram 토크나이저를 지원하는 SQLite**가 필요해요. 설치할 때 `pip`가 빌드 도구를 내려받을 수 있지만 설치를 마친 뒤 실행 단계에서는 외부 파이썬 패키지가 필요 없어요.

### 1단계: 설치하고 첫 기록과 검색 확인하기

Engram 프로그램 소스 저장소 루트에서 아래 명령을 순서대로 실행해요. 도입부의 금요일 검토 일정을 영어로 저장하고 검색해 볼게요. 예제에서는 외부 임베딩 요청을 끄고 로컬 검색만 사용해요. `$VAULT`는 비어 있는 새 실습 폴더로 지정하세요.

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

**첫 실행 확인**

`recall` 결과에서 `capture`가 반환한 `trace_id`와 같은 `id`, `"source_type": "trace"`를 찾으세요. `traces/fresh/`에 JSON 파일이 하나 생기고 `build-atlas`와 `lint`가 오류 없이 끝나면 성공이에요.

같은 문장을 다시 저장할 때 `"deduped": true`가 나오면 중복을 걸러낸 거예요. 새 파일을 만들지 않고 `matched_id`로 기존 기록을 알려 줘요.

### 2단계: AI 에이전트와 연결하기 (MCP)

MCP(Model Context Protocol)는 AI 에이전트가 로컬 프로그램의 도구를 직접 호출할 수 있게 연결하는 표준 규약이에요. 아래 설정에서 두 절대경로를 실제 가상환경의 `engram` 실행 파일 경로와 기억 저장소 경로로 바꿔 등록하세요. 권한 모드는 `--mode` 뒤에 `ro`(읽기 및 검색), `capture`(일반 기록 추가), `rw`(결정 및 중요 기록 추가) 중 하나를 고르면 돼요.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/mcp-ko-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/mcp-ko-light.svg">
  <img alt="기획 도구와 개발 도구가 각자의 Engram MCP 서버를 통해 같은 로컬 기억 폴더에 연결돼요." src="docs/assets/mcp-ko-light.svg" width="100%">
</picture>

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

**Claude Desktop**(`claude_desktop_config.json`)과 **Cursor**(`.cursor/mcp.json`) 설정 ([Claude Desktop 연결](https://py.sdk.modelcontextprotocol.io/get-started/real-host/) / [Cursor 연결](https://cursor.com/guides/coding-agent-mcp)):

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

연결을 마친 뒤 에이전트에서 인자 없이 `mem_context`를 호출해 저장소 개요가 읽히면 연동이 끝난 거예요.

### 3단계: 일상 운영 템플릿 연결하기

에이전트 팀에 바로 적용할 수 있도록 세 가지 운영 템플릿을 제공해요.

- **에이전트 기록 규칙** ([기록 규칙](templates/agent-memory-rules.md)): 에이전트 지침에 추가하면 에이전트가 세션 시작 시 `mem_context`로 맥락을 읽고 `view: "summary"`로 후보를 추린 뒤 `ids`로 원문을 조회해요(긴 글은 `next_cursor`로 이어 읽기). 오래 남길 사실은 `mem_capture`(기존 정본 갱신 시 `entities`에 정본 ID 포함)로 기록해요.
- **일일 정리(Dreaming) 루틴** ([일일 정리 프롬프트](templates/dreaming-routine-prompt.md)): 전담 작성자 한 명과 스케줄러에 맡기는 정리 절차예요. 정리 전후(`before`/`after`) 배치 검증, 기존 근거와 미해결 항목 유지, 고위험(`stakes: high`) 및 불확실한 기록의 확인 대기 등록, 백업 구성 시 사전 검사 절차가 담겨 있어요.
- **복원 검증 백업** ([백업 예제](templates/backup-example.sh)): `ENGRAM_MEMORY_ROOT` 아래 세 Git 저장소(`personal`, `work`, 신뢰하는 엔진 체크아웃 `.engram`)를 대상으로 해요. 세 저장소에 첫 커밋을 만들고 새 기록을 제외한 변경 사항을 커밋한 뒤 별도의 `ENGRAM_BACKUP_ROOT`를 지정해 실행해요. 임시 경로에서 실제 복원과 무결성 검사를 통과한 뒤에만 백업을 게시해요.

---

## 권한, 로컬 로그 및 외부 전송 주의

- **MCP 권한과 파일 시스템 권한 분리**: `--mode`(`ro`, `capture`, `rw`) 설정은 MCP 서버가 허용하는 도구와 동작을 제한해요. 에이전트의 파일 시스템 접근 권한은 실행 환경에서 별도로 관리하고 정본 마크다운 편집 권한은 전담 작성자에게만 주세요.
- **외부 전송 조건 (선택형 임베딩)**: 기본 설정은 환경에 `GEMINI_API_KEY`가 있으면 검색할 때 검색어를, `reindex`를 실행할 때 임베딩이 필요한 문서와 새 기록을 Google Gemini API로 보낼 수 있어요. Engram의 외부 임베딩 요청을 완전히 차단하려면 기록, 재색인, 검색 명령과 모든 MCP 서버 실행 인자에 `--no-embed`를 넣으세요. 외부 전송을 원치 않는 개별 문서는 파일 맨 위 메타데이터에 `no_embed: true`를 적어 제외할 수 있어요. 검색 결과 자체는 호출한 AI 앱에 전달돼요. 그 앱이 모델에 보내는 내용은 앱 설정에 따라 달라져요.
- **선택형 MCP 로컬 로그 (기본 꺼짐)**: 실행 환경에 `ENGRAM_TELEMETRY_LOG=1`을 설정하거나 저장소에 `.index/.telemetry_enabled` 파일을 두면 켜져요. 로그 항목은 `.index/telemetry.jsonl`에 쌓이고 파일이 교체되면 직전 로그는 `.index/telemetry.prev.jsonl`에 남아요. 성능 지표 외에 성공한 호출의 검색어, ID, 저장 본문 미리보기 같은 민감한 정보가 남을 수 있어요. `ro` 모드로 실행해도 기존 `.index` 디렉터리에 쓰기 권한이 있으면 로그가 기록될 수 있어요. 기록을 멈추려면 `ENGRAM_TELEMETRY_LOG` 환경변수를 해제하고 `.index/.telemetry_enabled` 표시 파일도 삭제해야 해요. 꺼도 기존 로그 파일은 그대로 남아요. 이 로그는 저장소 `.index/` 안에만 남는 로컬 파일이며 위 외부 API 전송과는 별개예요.

---

## 고급 설정 및 상세 참조

<details>
<summary>상세 읽기, 검색, 이어 읽기 및 검증 규칙 (mem_context, mem_capture)</summary>

### 응답 예산과 호출 패턴

`mem_context`는 한 번에 **기본 9,000바이트**까지 응답해요. `max_bytes`로 2,000바이트에서 32,000바이트까지 조절할 수 있어요.

| 호출 패턴 | 주요 인자 | 반환 내용 |
| :--- | :--- | :--- |
| **상황 파악** | 인자 없음 (`include_atlas`, `domain`, `include_fresh` 선택) | `COMPASS.md`의 현재 상황, 판단 기준(`lenses/`) 목록, 작업 절차(`workflow`) 최대 10개, 주제별 문서 수(주제마다 최근 문서 ID 최대 4개), 아직 정리하지 않은 새 기록 요약 |
| **관련 기억 검색** | `query` (`orient: true`, `kind`, `view`, `search` 선택) | 기본 조회 시 관련 기록 상위 최대 3건의 본문과 나머지 기록의 짧은 발췌문(긴 본문은 일치 구절 주변 우선). `view: "summary"`를 주면 후보만 가볍게 추림 |
| **원문 직접 조회** | `ids` 최대 10개 (`include_history: true`, `view`, `cursor` 선택) | 새 기록과 정본 원문(활성 정본은 `related_fresh_ids` 최대 3개 포함), 또는 `include_history: true` 시 `dormant/` 보관 문서와 정리된 원기록. 응답 한도에서 잘리면 `body_truncated` 표시 |

- **상황 파악 옵션**: 색인이 아직 없을 때는 목차 순서를 사용해요. `include_atlas: true`를 넣으면 전체 목차(`ATLAS.md`)를 받고 `domain`을 지정하면 해당 주제의 목차를 받아요. 질문과 함께 현재 상황까지 한 번에 보려면 `query`에 `orient: true`를 더해요.
- **요약 추림과 긴 원문 이어 읽기**: 후보가 많으면 `view: "summary"`로 추린 뒤 `query` 없이 `ids`만 최대 10개 넘겨 원문을 조회해요. 본문이 한도에서 잘렸다면 해당 ID 하나만 `detail` 보기로 `query`와 `orient` 없이 요청하세요. 이어서 응답의 `items[0].next_cursor` 값을 바꾸지 않고 다음 호출의 `cursor`에 그대로 넘기며 같은 ID와 `include_history` 설정을 유지해요. 돌아오는 `body` 조각은 구분자 없이 바로 이어 붙이고 `next_cursor`가 없으면 종료해요. 읽는 도중 기록이 바뀌면 처음부터 다시 읽어요. 보관 문서(`dormant/`)나 `traces/settled/` 원기록을 ID로 읽을 때는 `include_history: true`를 넣어요.
- **검색 모드와 새 기록 확인**: 검색 엔진은 단어와 연속된 세 글자(트라이그램)를 함께 찾고 띄어쓰기 차이도 처리해요. 문서에 한영 별칭을 적어 두면 다른 언어의 이름으로도 찾을 수 있어요. 새 기록은 `reindex` 전에도 단어와 관련 구절로 검색돼요. 임베딩을 켜면 뜻이 비슷한 문서 순위까지 합산(RRF)해 반영해요. 다만 선택형 의미 검색을 켠 환경에서도 MCP 검색 기본값은 `search: "auto"`이며 일부 강한 로컬 일치에서는 외부 호출을 생략해요. 로컬 검색만 쓰려면 `search: "lexical"`을, 임베딩이 구성된 환경에서 의미 검색을 요청하려면 `search: "hybrid"`를 지정해요. 전체 임베딩 호출 차단은 `--no-embed`를 써요. 명령줄 `recall`에 `--hops 1`을 주면 문서 링크를 한 단계 따라가요. 새 결정 기록과 정본이 함께 있으면 둘을 함께 확인하고 새 기록이나 링크만으로 자동 승인이나 무조건 최신 우선으로 해석하지 마세요.
- **상태 확인과 미통합 기록 연결**: 문서를 근거로 삼기 전에 정본의 `review_by`, `status`, 해당 시 `superseded_by`를 확인하고 원기록에서는 `origin_tier`와 `stakes`를 확인해요. `mem_capture`의 `entities`에 기존 정본 ID를 넣어 두면 나중에 해당 활성 정본을 ID로 읽을 때 아직 통합되지 않은 관련 기록이 `related_fresh_ids`에 최대 3개까지 표시돼요. `include_fresh: false`를 넣으면 이 링크와 최근 새 기록 요약이 함께 생략돼요.

</details>

<details>
<summary>CLI 명령어(11개), MCP 도구(2개), 작업 절차, 색인 및 lint 상세</summary>

### CLI 명령어(11개)와 MCP 도구(2개)

| 구분 | 이름 | 역할 |
| :--- | :--- | :--- |
| CLI | `init`, `orient`, `digest` | 저장소 초기화, 현재 상황과 목차 확인(`orient --include-atlas`), 세션 시작 요약 출력 |
| CLI | `recall`, `read`, `capture` | 기억 검색(`--hops 1` 링크 추적), ID로 원문 조회, `traces/fresh/`에 새 기록 추가 |
| CLI | `build-atlas`, `reindex`, `lint` | `ATLAS.md` 목차 갱신, 검색 색인 갱신 및 재구축, 기한 및 구조 점검 |
| CLI | `check-embed`, `mcp` | 임베딩 연결 및 모델 진단, 에이전트 연동용 MCP 서버 실행 |
| MCP | `mem_context`, `mem_capture` | 맥락 조회, 검색, 요약 추림과 원문 이어 읽기(모든 모드), 새 기록 추가(`capture` 및 `rw` 모드 전용) |

### 반복 절차(`workflow`), 세션 요약(`digest`) 및 색인 재구축

반복하는 작업 절차를 기록하고 세션 시작용 요약 마크다운(기본 상한 20줄, 1,200바이트; `--max-lines`와 `--max-bytes`로 조절)을 뽑아 보려면 아래 명령을 써요. Python API에서만 `build_digest(..., include_fresh_count=False)`로 새 기록 개수를 요약에서 뺄 수 있어요.

```sh
engram --vault "$VAULT" --no-embed capture "배포 전에 테스트를 실행하고 결과를 기록해요." --kind workflow --source-chat release-meeting
engram --vault "$VAULT" digest --title "세션 시작 메모"
```

정본과 새 기록에서 검색 색인(`.index/engram.db`)을 처음부터 다시 만들려면 아래 명령을 실행해요. 기존 색인에 들어 있는 유효한 임베딩은 그대로 재사용해요.

```sh
engram --vault "$VAULT" --no-embed reindex --rebuild
```

- **SQLite 색인 스키마 버전 7**: Engram은 파일 상태를 비교해 달라진 파일만 다시 읽어요. 구버전 색인이 남아 있는 저장소에서도 읽기 전용 조회는 색인 파일을 덮어쓰지 않는 비파괴 방식으로 동작해요. 아직 반영되지 않은 변경분은 메모리에서 합쳐요. 쓰기 권한으로 `reindex`를 실행해 현행 스키마(v7)로 올릴 때도 기존 문서와 검색어의 임베딩 캐시는 유지돼요. 색인이 지연되면 기록 결과의 `index_error`에서 원인을 확인할 수 있어요.

### 근거 추적, 사건일(`occurred_on`) 및 `lint` 점검 기준

- **근거 추적**: 정본 머리말에 `source_trace_ids: [trc_example]`처럼 근거가 된 기록 ID 목록을 남길 수 있어요(예시 값을 실제 ID로 교체). 목록이 응답 한도를 넘으면 앞부분을 싣고 빠진 개수를 `source_trace_ids_omitted`에 표시해요. 절차를 합의한 대화는 `source_chat`(한 줄 200자 이내 대화 식별자)으로, 정본의 근거 파일이나 문서 인용은 `source_ref`로 적어요. 결론을 합칠 때는 여전히 유효한 근거만 이어받고 반증된 결론의 근거는 이전 결론의 `History`에 남겨요. 같은 출처를 여러 번 옮겨 적은 기록은 증거 하나로 봐요.
- **사건일 기반 시간 회상**: 시행일처럼 한 사건의 날짜가 명확하면 정본 머리말에 `occurred_on: 2031-03-12` 또는 `occurred_on: 2031-03`을 적어요(날짜가 불분명하거나 여러 사건이 섞이면 생략). 예를 들어 "지난달 수문 절차"를 찾으면 검색어와 관련된 문서 중 지난달에 시행된 절차가 가산점을 받아요. `updated`는 편집일이고 `review_by`는 다음 검토일이에요.
- **저장소 점검 (`lint`, 오류 시 종료 코드 `1`)**:
  - 기한 및 구조: 검토 기한(`review_by`)이 지났거나 필수 기한이 빠진 기록, 끊어진 내부 링크, 잘못된 문서 형식
  - 노후 문서: 별도 검토 기한이 없는 활성 문서 중 마지막 갱신 후 90일을 넘긴 일반 기억과 180일을 넘긴 판단 기준(`lenses/`)
  - 크기와 중복: 요약 길이 초과, `COMPASS.md` 60줄 상한 초과, 비교 가능한 임베딩이 있는 문서의 중복 후보
  - 본문 상한 경고: 활성 기억이나 판단 기준 본문이 UTF-8 기준 12,000바이트를 넘으면 `MEMORY_TOO_LARGE` 경고가 나와요(`## History` 아래 이력은 제외). 개요는 원래 노트에 두고 상세 절차는 링크로 연결한 별도 노트로 나눌 수 있어요. 이 경고만으로 야간 정리가 시작되지는 않아요.

</details>

<details>
<summary>선택형 의미 검색(임베딩) 및 다른 제공자 연결</summary>

단어가 정확히 일치하지 않아도 뜻이 비슷한 기억을 찾고 싶다면 문장을 숫자 벡터로 바꾸는 임베딩을 켤 수 있어요. 같은 검색어의 벡터가 캐시에 있으면 다시 요청하지 않고 읽기 전용 서버도 기존 캐시를 읽을 수 있어요.

### 임베딩 없이 시작하기
외부 API 키 없이 로컬에서만 검색하려면 명령 이름 앞에 전역 옵션 `--no-embed`를 넣어요(MCP 설정도 같은 순서). 이 모드에서도 단어, 트라이그램, 별칭으로 검색하고 문서 링크를 따라갈 수 있어요.

### 기본 내장 Gemini 어댑터 켜기
기본 어댑터(`engram/embeddings.py`)는 Google Gemini API 기준이에요. 실행 환경의 비밀 관리 도구로 `GEMINI_API_KEY`를 설정하거나 전역 옵션 `--api-key-file`로 키 파일 경로를 지정한 뒤 샘플 저장소에서 동작을 확인해 보세요.

```sh
engram --vault "$VAULT" check-embed
engram --vault "$VAULT" reindex
engram --vault "$VAULT" recall "API review schedule"
```

필요하면 `--embed-model`과 `--embed-dim` 전역 옵션으로 모델명과 벡터 차원을 지정할 수 있어요. 새 기록의 의미 검색용 임베딩은 `reindex`를 실행할 때 생성돼요.

### OpenAI, Ollama 등 다른 임베딩 제공자 연결하기
다른 제공자를 쓰려면 텍스트를 숫자 벡터로 바꿔 주는 어댑터 파이썬 코드를 교체해야 해요.

1. `engram/embeddings.py`의 `GeminiEmbedder`를 참고해 `EmbedConfig`를 받는 어댑터를 작성해요. 검색어 하나에는 `embed(text)`, 여러 기록에는 `embed_batch(texts, *, batch_size=20)`를 사용하고 배치 결과는 입력과 같은 수와 순서로 반환해요. 각 벡터의 차원이 맞고 모든 값이 유한하며 길이가 0보다 큰지 확인한 뒤 `normalize_vector`로 정규화해 `array.array("f")`로 반환해요. 요청 실패는 `EmbeddingError`로 알려요.
2. `engram/index.py`의 `EngramIndex`가 새 어댑터를 생성하도록 연결해요. `check-embed`는 `engram/cli.py`에서 어댑터를 따로 생성해 `api_key()`, `list_embedding_models()`, `embed(text)`를 호출해요. 진단 명령도 함께 바꾸려면 새 제공자의 인증과 모델 조회 방식에 맞춰 연결해요.
3. 문서 벡터의 캐시 키는 `(content_hash, model, dim)`이며 제공자 이름을 따로 저장하지 않아요. 서로 다른 제공자나 모델 버전에는 고유한 모델 식별자를 사용해요. 어댑터에서 실제 모델명으로 변환한 뒤 `--embed-model`과 `--embed-dim`을 지정해 `reindex`를 실행해요. 같은 모델명과 차원을 재사용하면 이전 벡터가 선택될 수 있어요.

</details>

<details>
<summary>오프라인 한국어 회상 평가 상세 수치 (occurred_on 실험)</summary>

사건일(`occurred_on`) 도입 효과를 확인하기 위해 로컬 무임베딩(`--no-embed`, 기본 응답 한도 9,000바이트) 조건에서 오프라인 한국어 한 턴 회상 평가를 수행했어요. 전체 평가 방법과 원시 수치는 [한국어 한 턴 회상 평가 결과](benchmarks/korean-recall-results.md)에서 확인할 수 있어요.

| 단계 | 분할 | 전체 상위 3개 정답 | 시간 질문 상위 3개 | 시간 질문 근거와 사건일 | 중앙값 지연 |
| :--- | :--- | ---: | ---: | ---: | ---: |
| 기준선 (도입 전) | dev | 7/11 | 2/6 | 0/6 | 1.243ms |
| 기준선 (도입 전) | holdout | 8/11 | 3/6 | 0/6 | 1.314ms |
| 사건일 도입 후 (P2) | dev | **11/11** | **6/6** | **6/6** | **1.280ms** |
| 사건일 도입 후 (P2) | holdout | **11/11** | **6/6** | **6/6** | **1.270ms** |

해당 실험에서 사건일 도입 후 시간 질문 상위 3개 정답률이 `2/6, 3/6`에서 두 분할 모두 `6/6`으로 올랐어요. 전체 상위 3개 정답률도 `11/11`을 기록했고 응답 지연 중앙값은 약 `1.28ms`(p95 `2.089-2.177ms`)였어요. 이 수치는 `occurred_on` 도입 시 소규모 합성 볼트에서 분할당 14문항(정답 있는 질문 11개, 이 중 시간 질문 6개)으로 측정한 해당 오프라인 실험에 한정된 결과예요. 이후 추가된 기능이나 실사용 대규모 볼트, 네트워크 임베딩 환경의 성능으로 일반화할 수는 없어요.

</details>

---

## 테스트 및 라이선스

저장소 루트에서 일반 사용자 권한으로 전체 테스트를 실행할 수 있어요.

```sh
python3 -m unittest discover -s tests
```

이 프로젝트는 [MIT 라이선스](LICENSE)를 따라요.

# Token Guard WSL v0.4

WSL2 Ubuntu 24.04 + Python 3.12. 기존 AI-Lab v0.2의 API 예산/토론 기능과 별개로 Codex/Claude 구독 CLI 사전 계획 기능을 통합했습니다.

## 최초 설치 (WSL Bash)

기존 Windows AI-Lab을 삭제하지 마세요. Windows 가상환경과 실행 스크립트는 복사하지 않습니다. 이 ZIP을 Windows Downloads에 저장하고 WSL에서:

```bash
mkdir -p ~/projects
cd ~/projects
unzip -n /mnt/c/Users/jihee/Downloads/token-guard-wsl-v0.3.zip
cd ~/projects/token-guard
bash setup.sh
```

CLI는 setup.sh 없이도 동작합니다(토큰 근사가 bytes/4로 낮아짐). setup.sh는 대시보드 및 API 기능용 의존성을 설치합니다. 기존 폴더가 있다면 별도로 백업 후 설치하세요.

`nano ~/.bashrc`를 열고 기존에 같은 이름으로 만든 alias가 있다면 제거 후 마지막에 다음을 추가:

```bash
source "$HOME/projects/token-guard/aliases.sh"
```

`source ~/.bashrc` 또는 새 터미널을 사용합니다. `type ai`로 확인.

## 모델 프로필

Codex CLI를 직접 실행해 `/model`로 실제 선택 가능한 모델 ID와 reasoning effort를 확인합니다. 계정/버전마다 다르므로 GPT 모델 ID는 기본 미설정입니다. 아래 MODEL_ID는 반드시 실제 ID로 교체:

```bash
token-guard configure gpt-fast MODEL_ID low
token-guard configure gpt-mid MODEL_ID medium
token-guard configure gpt-high MODEL_ID high
token-guard configure gpt-max MODEL_ID xhigh
token-guard profiles
```

Claude는 haiku(default), sonnet(medium/high), opus(high) 별칭이 초기값입니다. 지원되는 모델/effort 조합으로 변경할 수 있습니다. 예: `token-guard configure claude-mid sonnet medium`. 모델 지원 여부를 로컬에서 검증하지는 않습니다. CLI의 /model 및 /status, Claude /usage에서 확인하세요. CLI 자체의 구독 로그인 및 추가 과금 설정을 점검하세요. API 키 및 커스텀 인증 관련 환경 변수가 있으면 래퍼 실행을 차단하지만, 사용자 설정 파일/라우팅/추가 사용량을 검증하지는 않습니다.

## 사용법 (v0.4)

작업할 프로젝트 폴더에서 실행합니다. 분석 대상은 Token Guard 폴더가 아니라 현재 작업 디렉터리입니다.

| 명령 | 동작 |
|---|---|
| `ai` | 프롬프트 입력 → 프로젝트 분석 → 분류 → 추천·예상 → 승인 → CLI 실행 → 로그 수집 |
| `gpt-mid`, `claude-high` 등 | 같은 흐름. 지정한 프로필은 바꾸지 않음 |
| `ai-est` | AI 호출 없는 로컬 추정 |
| `ai-est --classify` | 분석 모델(Luna)을 쓰는 추정. 구독 사용량 소비 |
| `ai-est --advanced` | v0.3 수동 토큰 입력 |

옵션: `--no-classifier`, `--provider gpt|claude`, `--policy auto|economy|balanced|quality`, `--scope`, `--prompt-file`, `--limit N`(Run 시나리오 상한, 실행 전 확인용), `--copy`(클립보드), `--send-prompt`(시작 인자 전달: 프로세스 목록에 노출), `--resume SESSION_ID`, `--allow-concurrent`.

기본은 CLI가 열린 뒤 프롬프트를 직접 입력합니다. `/status`로 모델·effort·인증을 확인하세요.

관리 명령: `token-guard doctor | stats | history --runs | collect [--run ID] | evaluate-predictor | import-history [--apply] | export FILE [--format csv] [--include-prompts] | delete --session|--project|--run ... [--prompts-only] | backup | settings`

`settings` 예: `--prompt-logging off`, `--retention-days 30`(0=무기한, 기본 90), `--classifier off`, `--classifier-model ID`, `--exclude data/raw`.

## 데이터와 개인정보

- 저장 위치: `~/.local/share/token-guard/` (디렉터리 700, 파일 600). v0.3의 `dev_sessions.sqlite3`, `guard.sqlite3`는 그대로 둡니다.
- 프롬프트는 마스킹해 저장합니다. 마스킹은 모든 비밀을 잡는다고 보장할 수 없습니다. 무마스킹 저장은 지원하지 않습니다.
- 시스템 프롬프트, 추론 내용, 파일 내용, 도구 출력은 저장하지 않습니다.
- `delete`는 Token Guard 기록만 지웁니다. CLI 원본 로그와 백업은 남습니다.

## 예측

- 예측 대상은 첫 Turn입니다. Run 값은 계획 시나리오이며 Turn/Run/Session 실측은 호출 ID 단위 기록에서 각각 합산합니다.
- 표본이 없으면 규칙 기반 가정(검증 전). 5개 이상이면 유사 작업의 가중 중앙값, P80은 10개, P95는 30개부터 표시합니다.
- 입력 토큰에는 캐시 입력이 포함됩니다. 토큰 수는 구독 잔량이나 청구액이 아닙니다.

## 알려진 한계

- Codex의 파일 읽기는 대부분 관찰할 수 없습니다(셸 명령 분류가 `unknown`).
- Codex 세션 연결은 로그 메타데이터 기반입니다. 동시 실행은 `ambiguous`가 될 수 있고, Token Guard 밖의 실행은 제어하지 않습니다.
- CLI 안에서 `/clear`, `/resume`, `/new`로 바꾼 세션은 수집되지 않을 수 있습니다.
- 호출 횟수는 로그에서 관찰된 고유 ID 수입니다. 실패·재시도 요청은 빠질 수 있습니다.
- subagent, 파일 수정(Codex), context 압축 파싱은 실제 로그로 검증되지 않았습니다.
- benchmark는 테이블만 있습니다. ML 예측기와 실행 중 토큰 제한은 없습니다.

## 대시보드

```bash
cd ~/projects/token-guard
bash start.sh
```

WSL loopback 127.0.0.1:8501. VS Code Ports에서 8501을 전달하거나 Windows에서 localhost 연결 가능 여부를 확인하세요. 외부 공개하지 마세요. Windows SSH만 사용하는 경우 Mac에서 SSH로 Windows localhost:8501에 포트 포워딩 가능한지 먼저 확인(WSL localhost forwarding에 의존), 또는 실제 WSL 환경에서 VS Code 포트 전달을 사용하세요.

개발용 CLI 섹션에서는 추정·세션 이력(dev_sessions.sqlite3)을 확인합니다. 기존 API 영역은 앱을 통해 호출한 API만 별도 집계(guard.sqlite3). 실제 API 사용 시 .env에 키 설정 및 정확한 모델 단가 입력 필수. 모의 모드에는 키 불필요합니다. 기존 soft 모드는 실험 종료 이후 추가 실험 차단, strict 모드는 예상액으로 호출 전 차단. 추정 오류/다른 앱/공급사 과금/도구 비용 등으로 완벽한 예산 보장은 불가능합니다. 구독 CLI는 이 API 차단 로직과 별개입니다.

기존 Windows 데이터 이전이 필요하면 원본 프로그램 중지, 백업 후 기존 config.json 및 완전히 종료한 SQLite DB를 별도 확인하여 옮기세요. .env는 키 노출 방지를 위해 수동 설정 권장. Git에 비밀/DB를 넣지 마세요.

## 폴더

- ~/projects/token-guard: 이 소스와 프로젝트별 .venv
- ~/models: 로컬 AI 모델
- ~/tools: 외부 도구/바이너리
- ~/scripts: 프로젝트 공용 스크립트
- ~/workspace: 임시 작업 공간
- ~/storage: HDD E: 데이터/결과/백업 (DB와 실행 환경은 Linux 파일시스템 추천)

## 테스트

`.venv/bin/python -m unittest discover -s . -t .` 실제 AI/API를 호출하지 않습니다. 대시보드 테스트에는 Streamlit이 필요합니다.

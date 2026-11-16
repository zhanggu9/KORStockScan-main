# 로컬(비 AWS) 실행 계약

작성 기준: `2026-11-11 KST`
목적: AWS 서버 한 대를 전제로 만든 구성요소를 운영자 PC(WSL2 포함)에서 그대로 쓸 수 있게 하는 설정, 실행 방법, 권한 경계를 고정한다.

## 범위와 권한

이 저장소의 기본 배치는 AWS 호스트다. 봇 런처가 일부 AI 판단을 Amazon Bedrock에 고정하고, 위젯은 nginx·gunicorn·systemd 뒤에 있으며, systemd 유닛과 일부 wrapper는 `/home/ubuntu/KORStockScan` 경로를 전제로 한다. 로컬 실행은 이 전제를 **런타임 프로필** 하나로 바꾼다.

- `KORSTOCKSCAN_RUNTIME_PROFILE`이 없거나 `aws`이면 서버 동작은 이전과 완전히 같다. 이 문서의 어떤 기능도 AWS 프로세스의 env, 주문 권한, threshold를 바꾸지 않는다.
- `local`은 AWS 쪽 인프라에 대한 의존만 제거한다. 주문 권한을 넓히거나, broker/hard safety guard를 완화하거나, threshold·수량·cap을 바꾸지 않는다. 프로필이 바꾸는 키 목록은 `src/utils/runtime_profile.py`의 `LOCAL_PROFILE_ENV_DEFAULTS`가 소유하고 `src/tests/test_runtime_profile.py`가 그 범위를 고정한다.
- 실주문이 나가는 구성요소(위젯 수동주문, 위젯 신호 자동매매, 에피소드 매매기계)는 로컬에서도 기본값이 꺼짐이다. 각각 명시적 opt-in이 있어야 한다.

## 로컬에서 막히던 지점과 해결

| 항목 | 서버 전제 | 로컬에서의 증상 | 해결 |
| --- | --- | --- | --- |
| 진입가(`entry_price`) AI 판단 | `src/run_bot.sh`가 `KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE=primary`를 무조건 export. Bedrock Qwen3 1순위, Nova Lite v2 failback | Bedrock 키가 없으면 `No Bedrock API keys configured`로 매 호출 실패. OpenAI로 넘어가지 않는다(fail-closed) | `local` 프로필에서 route mode를 `off`로 바꿔 다른 hot-path endpoint와 같은 OpenAI 경로를 쓴다 |
| `holding_flow` Bedrock fallback | OpenAI 실패 시 Bedrock 재시도 | 키가 없어 재시도가 항상 실패 | `local` 프로필에서 fallback endpoint를 `none`으로 둔다 |
| `.env`의 AI 설정 | 런처가 provider 블록을 덮어씀 | `.env`에 route를 적어도 반영되지 않는다 | 프로필이 런처 블록 뒤에 적용된다. `.env`의 명시값은 로컬 기본값보다 우선한다 |
| 위젯 웹/API | nginx + gunicorn + systemd, 키는 `/etc/korstockscan/*.key` | 띄울 방법과 키가 없다 | `tools/local/widget_stack.sh`가 같은 명령을 sudo 없이 실행하고 키를 생성한다 |
| Windows 위젯 클라이언트 | `https://` 주소만 허용 | 같은 PC의 `http://localhost`를 거부 | loopback(`localhost`, `127.0.0.1`, `::1`)에 한해 `http://` 허용. 그 외 호스트는 계속 HTTPS 필수 |
| 위젯 토큰 | 장중 내내 도는 봇이 공유 토큰 캐시를 유지 | 봇이 꺼져 있으면 `shared_token_unavailable` | 위젯 스택의 token-keeper가 기존 토큰 owner로 캐시를 유지 |
| systemd 유닛 19종 | `/home/ubuntu/KORStockScan` 고정 | 다른 경로의 checkout에서는 설치해도 실행 파일을 못 찾는다 | 설치 스크립트가 유닛을 현재 checkout 경로로 변환해 설치 |
| deploy wrapper 10종 | `PROJECT_DIR="/home/ubuntu/KORStockScan"` 고정 | 다른 경로에서 실행 불가 | wrapper 위치 기준으로 checkout을 찾는다 |
| System Error Detector | 서버의 cron·systemd·장후 산출물 목록을 감사 | cron/timer가 없어 60초마다 false alarm, Telegram 경보 | `local` 프로필 기본값 `KORSTOCKSCAN_ERROR_DETECTOR_ENABLED=false` |
| 설정 샘플 | README가 `data/config_sample.json`을 안내 | 파일이 gitignore 대상이라 저장소에 없었다 | 샘플을 추적 파일로 추가 |

## 빠른 시작

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp data/config_sample.json data/config_prod.json   # 키움·텔레그램 키 입력
cp .env.example .env                               # OPENAI_API_KEY 입력
tools/local/doctor.sh                              # 남은 문제 점검 (읽기 전용)
```

`doctor.sh`가 `FAIL 0`이면 실행한다.

```bash
tools/local/run_bot.sh                 # 메인 봇 (local 프로필로 src/run_bot.sh 실행)
tools/local/widget_stack.sh start      # 위젯 웹/API + 읽기 전용 수집기
tools/local/widget_stack.sh status
tools/local/widget_stack.sh stop
```

`tools/local/run_bot.sh`는 표준 supervisor인 `src/run_bot.sh`를 프로필만 지정해 실행한다. 장전 runtime env 생성, handoff 검증, dated override 만료 처리, source provenance는 서버와 같은 코드 경로를 그대로 탄다. `restart.sh`가 tmux 세션 `bot`을 supervisor로 가정하므로 운영할 때는 tmux 안에서 실행한다.

`data/config_sample.json`의 기본 broker 주소는 모의투자(`mockapi.kiwoom.com`)다. 실거래 주소로 바꾸는 것은 운영자의 명시적 선택이며, `doctor.sh`가 현재 대상이 실거래 서버인지 모의투자 서버인지 표시한다.

## 런타임 프로필

프로필은 프로세스 env가 먼저, 없으면 프로젝트 루트 `.env`에서 읽는다. `aws`·`local` 이외의 값은 조용히 `aws`로 처리하지 않고 기동을 중단한다.

| 키 | `aws`(서버) | `local` 기본값 | 의미 |
| --- | --- | --- | --- |
| `KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE` | `primary` | `off` | 진입가 판단을 Bedrock 전용으로 둘지 여부 |
| `KORSTOCKSCAN_BEDROCK_NOVA_LITE_ROUTE_MODE` | `off` | `off` | `gpt-5.4-mini` 계열 endpoint의 Bedrock 1순위 여부 |
| `KORSTOCKSCAN_OPENAI_PRIMARY_BEDROCK_FALLBACK_ENDPOINTS` | `holding_flow` | `none` | OpenAI 실패 시 Bedrock으로 재시도할 endpoint |
| `KORSTOCKSCAN_ERROR_DETECTOR_ENABLED` | 미지정(`true`) | `false` | 봇 내장 System Error Detector 데몬 |

우선순위는 다음과 같다.

- 위 세 Bedrock 키는 런처가 무조건 export하는 서버 계약이다. `local`에서는 `.env`의 명시값 → 로컬 기본값 순으로 결정된다. 셸에서 미리 export한 값은 런처가 덮어쓰므로 효과가 없다.
- `KORSTOCKSCAN_ERROR_DETECTOR_ENABLED`처럼 런처가 소유하지 않는 키는 셸 export → `.env` → 로컬 기본값 순이다.
- 프로필은 `.env`를 다시 읽어 매 기동마다 계산한다. `.env`에서 프로필을 바꾼 뒤 `restart.sh`로 graceful restart하면 다음 child부터 반영된다.

Bedrock API 키가 있는 PC라면 `.env`에 `AWS_BEARER_TOKEN_BEDROCK`과 `KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE=primary`를 함께 적어 서버와 같은 경로를 유지할 수 있다.

### Hot-path AI 판단 경로

| endpoint | `aws` | `local` |
| --- | --- | --- |
| `analyze_target`, `holding_score`, `overnight` 등 | OpenAI | OpenAI |
| `entry_price` | Bedrock Qwen3 → Bedrock Nova Lite v2. 둘 다 실패하면 예외(OpenAI failback 없음) | OpenAI |
| `holding_flow` | OpenAI → 실패 시 Bedrock Nova Lite v2 | OpenAI |

장후 AI review(`src/engine/ai/postclose_structured_review_provider.py`)는 프로필과 무관하게 Bedrock·Gemini 키가 없으면 OpenAI로 failback한다. 로컬에서는 provider status에 `failback_used=true`가 남는 것이 정상이다.

## 위젯 로컬 스택

`tools/local/widget_stack.sh`는 `deploy/systemd`의 유닛 파일에서 `ExecStart`, `ExecCondition`, `Environment`를 읽어 같은 명령을 자식 프로세스로 실행한다. 유닛 파일이 계속 단일 정의이므로 서버와 로컬의 실행 명령이 어긋나지 않는다.

| 구성요소 | 근거 유닛 | 권한 |
| --- | --- | --- |
| `web` | `korstockscan-web.service` | 조회 API. 수동주문 route는 order key가 있을 때만 동작 |
| `token-keeper` | 없음(로컬 전용) | 공유 Kiwoom 토큰 캐시 유지. 조회·주문 없음 |
| `samsung-collector`, `doosan-collector`, `hanwha-ocean-collector` | 각 `*-widget-collector.service` | 읽기 전용 advisory |
| `symbol-runtime-collector`, `research-watch-collector` | 각 collector 유닛 | 읽기 전용. `ExecCondition`이 실패하면 systemd와 같이 시작하지 않고 5분마다 재확인 |
| `auto-trader` | `korstockscan-widget-signal-auto-trader.service` | **실주문**. 기본 미포함 |

- 웹은 `127.0.0.1:5000`에만 bind한다. `--host`, `--port`로 바꿀 수 있다. `local` 프로필에서 `python src/web/app.py`를 직접 실행해도 기본 bind는 loopback이다.
- 조회용 access key는 `data/runtime/local_widget_stack/widget_access.key`에 0600 권한으로 생성된다. `.env`에 `KORSTOCKSCAN_SAMSUNG_WIDGET_ACCESS_KEY`를 적으면 그 값을 쓴다.
- 상태와 로그는 `data/runtime/local_widget_stack/state.json`, `logs/local_widget_stack/`에 남는다. supervisor가 비정상 종료하면 자식 프로세스도 함께 종료된다. 시작 직후 반복 종료하는 구성요소는 3초에서 60초까지 재시작 간격을 늘린다.

### 주문 권한 opt-in

| 대상 | 켜는 방법 | 꺼진 상태의 동작 |
| --- | --- | --- |
| 위젯 수동주문 (`POST /api/widget/samsung-order`) | `widget_stack.sh start --enable-manual-orders` 또는 `.env`의 `KORSTOCKSCAN_SAMSUNG_WIDGET_ORDER_KEY` | order key가 없어 `401 order_unauthorized`. 이전 실행에서 만든 `widget_order.key`가 남아 있어도 플래그 없이 시작하면 쓰지 않는다 |
| 위젯 신호 자동매매 | `widget_stack.sh start --enable-auto-trader --confirm WIDGET_AUTO_TRADER_LIVE_ORDERS` | 프로세스를 실행하지 않는다 |
| 에피소드 매매기계 | `sudo deploy/install_*_systemd.sh` | 설치하지 않으면 timer가 없다 |

`status`는 수동주문과 자동매매가 켜져 있는지 항상 표시한다. 자동매매의 종목·수량·정책 env는 유닛 파일의 값을 그대로 쓰며 계약은 [위젯 신호 자동매매 실행기 운영 계약](./widget-signal-auto-trading-runbook.md)을 따른다.

### Token-keeper

위젯 route와 수집기는 `shared_cache_only`다. 토큰을 발급하지 않고 `data/runtime/kiwoom_token_cache.json`만 읽는다. 서버에서는 장중 내내 도는 봇이 이 캐시를 유지하지만, 로컬에서 위젯만 띄우면 캐시가 없거나 만료된다. token-keeper는 5분마다 기존 토큰 owner인 `kiwoom_utils.get_kiwoom_token()`을 기본 인자로 호출한다. 이 함수는 공유 파일 락 안에서 유효한 캐시를 재사용하고, 없거나 만료된 경우에만 발급한다. 새 인증 흐름을 추가하지 않으며 소비자의 `shared_cache_only` 계약도 바꾸지 않는다. 봇이 이미 실행 중이면 `--no-token-keeper`로 뺄 수 있다.

### Windows 위젯 연결 (WSL2)

WSL2에서 스택을 띄우면 Windows 쪽에서 `http://localhost:5000`으로 접근한다. `tools/windows` 폴더를 Windows로 복사하고 PowerShell에서 실행한다.

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\Install-SamsungPriceWidget.ps1 -ApiUrl 'http://localhost:5000/api/widget/samsung-price' -AccessKey '<widget_access.key 내용>'
```

`-OrderAccessKey`를 생략하면 조회 전용으로 설치되고 주문 버튼은 비활성화된다. 자세한 클라이언트 계약은 [tools/windows/README.md](../tools/windows/README.md)에 있다.

## systemd 유닛과 설치 스크립트

`deploy/systemd`의 유닛 파일은 서버 layout을 기준으로 유지한다. 다른 경로의 checkout에서는 `src/engine/infrastructure/systemd_units.py`가 경로만 바꾼 사본을 만든다.

- `deploy/install_samsung_{morning,midday,afternoon}_one_share_systemd.sh`, `deploy/install_low_price_two_leg_systemd.sh`는 `deploy/lib/systemd_render.sh`를 통해 현재 checkout 경로로 변환한 유닛을 검증·설치한다. 서버 경로에서는 변환 없이 원본을 그대로 쓴다.
- 서비스 계정은 변환하지 않는다. 삼성 오전 기계는 봇과 같은 procfs credential을 요구하는 `ubuntu` 계정 계약을 가지고 있어, 다른 계정은 `KORSTOCKSCAN_SERVICE_USER`로 운영자가 명시할 때만 적용된다. 삼성 오전 설치 스크립트와 `process_health` detector의 `ubuntu` 검사는 그대로다.
- 유닛을 직접 변환해 확인하려면 다음을 실행한다.

```bash
PYTHONPATH=. .venv/bin/python -m src.engine.infrastructure.systemd_units render --output-dir /tmp/kss-units
```

실주문 wrapper(`run_low_price_two_leg_live.sh`, 각 preflight)는 env override 없이 자기 위치로만 checkout을 정한다. 실행되는 코드는 항상 호출한 wrapper가 속한 checkout이다.

## 진단 (`tools/local/doctor.sh`)

읽기 전용이다. 토큰을 발급하지 않고, broker를 호출하지 않으며, 파일을 쓰지 않는다. 키 이름만 출력하고 값은 출력하지 않는다. `FAIL`이 하나라도 있으면 종료 코드 1이다.

| 점검 | 내용 |
| --- | --- |
| `runtime_profile` | 프로필 값. 서버 경로가 아닌데 `aws`이면 경고 |
| `config_file` | `data/config_prod.json` 또는 `config_dev.json`, 필수 키, broker 대상(실거래/모의투자) |
| `openai_key`, `bedrock_route` | AI 키와 실제로 쓰일 경로의 일치 여부 |
| `dotenv_keys` | `.env` 키 중 코드가 읽지 않는 것, `KORSTOCKSCAN_` 접두사 누락으로 무시되는 것 |
| `database` | `constants.POSTGRES_URL` 연결 |
| `timezone` | 시스템 시간대가 KST인지. 장 시간과 스케줄 판단이 로컬 시각을 쓴다 |
| `tooling`, `kiwoom_token_cache`, `widget_stack` | tmux/flock, 공유 토큰 캐시, 위젯 스택 상태 |

### `.env` 키

`.env`는 `bot_main.py`가 항상 읽고, 웹과 위젯 스택은 `local` 프로필일 때만 읽는다. 서버의 gunicorn은 `.env`를 읽지 않는다.

| 키 | 용도 |
| --- | --- |
| `KORSTOCKSCAN_RUNTIME_PROFILE` | `aws` 또는 `local` |
| `OPENAI_API_KEY`, `OPENAI_API_KEY_2`… | AI 판단. config 파일의 값보다 우선 |
| `AWS_BEARER_TOKEN_BEDROCK` | Bedrock 경로를 유지할 때만 |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | AI 판단 결과 Telegram 사본 |
| `KORSTOCKSCAN_SAMSUNG_WIDGET_ACCESS_KEY`, `KORSTOCKSCAN_SAMSUNG_WIDGET_ORDER_KEY` | 위젯 키를 고정할 때 |
| 그 밖의 `KORSTOCKSCAN_*` | `src/utils/constants.py`가 읽는 운영 override. 접두사가 없으면 무시된다 |

코드가 읽지 않는 키는 적어도 효과가 없다. 예를 들어 `KORSTOCKSCAN_SCALPING_AI_ROUTE`, `IS_MOCK`, `DB_HOST`는 어떤 모듈도 읽지 않고, `ERROR_DETECTOR_ENABLED`는 `KORSTOCKSCAN_ERROR_DETECTOR_ENABLED`로 써야 한다. `doctor.sh`의 `dotenv_keys`가 해당 키를 나열한다.

## 로컬에서 기본으로 빠지는 것

- **System Error Detector 데몬**: 서버의 cron, systemd timer, 장후 산출물 freshness를 감사하므로 로컬에서는 끈다. Kiwoom 8005 인증 실패에 대한 호출 지점별 force-refresh·1회 retry는 detector와 무관하게 동작하지만, detector가 수행하던 `restart.flag` 기반 자동 재기동은 없다. 필요하면 `.env`에 `KORSTOCKSCAN_ERROR_DETECTOR_ENABLED=true`를 적는다.
- **장후 cron 체인과 위젯 일일 calibration timer**: 설치하지 않는다. 필요한 wrapper는 직접 실행할 수 있다(`deploy/run_widget_evaluation.sh` 등은 checkout 위치를 스스로 찾는다). cron 설치 스크립트는 기존과 같이 실행한 checkout 경로를 등록한다.
- **DB 주소**: `src/utils/constants.py`의 `POSTGRES_URL`(localhost:5432, DB `korstockscan`, 계정 `quant_admin`)은 그대로다. 로컬 PostgreSQL에 같은 DB와 계정이 있어야 한다. config의 `DB_URL`과 `.env`의 `DB_*`는 읽지 않는다.

## 검증

```bash
PYTHONPATH=. .venv/bin/python -m pytest -q \
  src/tests/test_runtime_profile.py \
  src/tests/test_local_systemd_units.py \
  src/tests/test_local_widget_stack.py \
  src/tests/test_local_doctor.py \
  src/tests/test_samsung_price_widget_local_endpoint.py
```

- `test_runtime_profile.py`: 프로필이 바꾸는 키의 범위, `aws`에서 env가 그대로인지, 런처 함수가 프로필 전환과 잘못된 값을 처리하는지를 실제 `src/run_bot.sh` 함수로 검증한다.
- `test_local_systemd_units.py`: 서버 경로로 변환하면 유닛 127개가 byte 단위로 원본과 같고, 다른 경로로는 경로만 바뀌는지 검증한다.
- `test_local_widget_stack.py`: 기본 구성에 주문 권한이 없고, order key와 자동매매가 opt-in 없이는 생기지 않는지 검증한다.

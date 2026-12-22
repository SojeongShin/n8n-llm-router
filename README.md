# LLM Router for n8n Agents

n8n 워크플로의 Gemini 호출을 한곳으로 모으는 작은 LLM 라우터입니다. 단종 위험 재고 대응 에이전트(팀 프로젝트)의 구매 서브플로우에 붙여 쓰고 있습니다.

## 왜 만들었나

에이전트를 만들면서 세 가지가 불편했습니다.

- **모델 변경:** 모델을 바꾸려면 n8n의 LLM 노드를 하나씩 열어 고쳐야 했습니다. 그래서 작업별로 다른 모델을 써 보는 실험을 하지 못했습니다.
- **API 키 관리:** 팀원이 각자 키를 쓰다가 마지막에 키 하나를 공유했습니다. 누가 얼마나 썼는지 알 수 없었고, 키를 회수하기도 어려웠습니다.
- **호출 기록:** 어떤 호출이 실패했는지, 출력 형식이 깨졌는지, 몇 토큰을 썼는지 남는 기록이 없었습니다.

라우터는 n8n과 Gemini 사이에 들어가 이 세 가지를 맡습니다.

## 동작

```
n8n Gemini 노드 ──(라우터 키)──▶ router.py ──(진짜 Gemini 키)──▶ Gemini API
                                   │
                                   ├ keys.local.yaml : 라우터 키 → 클라이언트·작업
                                   ├ router.yaml     : 작업 → 모델 (파일을 고치면 재시작 없이 반영)
                                   └ logs/calls.jsonl: 호출마다 한 줄 기록
```

1. n8n Gemini credential의 **Host**를 라우터 주소로 바꿉니다. 요청은 Gemini 형식 그대로 들어옵니다.
2. 라우터는 `x-goog-api-key` 헤더의 **라우터 키**로 어느 워크플로의 어느 작업인지 확인합니다. 모르는 키는 401로, 꺼진 키는 403으로 막습니다.
3. `router.yaml`에 정한 모델로 경로의 모델 이름을 바꿔 끼우고, 진짜 Gemini 키로 바꿔 넘깁니다. 요청 본문은 바꾸지 않습니다.
4. 호출마다 클라이언트, 작업, 모델, 상태 코드, 지연, 토큰, 오류 종류, **출력 형식 통과 여부**를 기록합니다.

### 출력 형식 판정

n8n은 구조화 출력을 노드 종류에 따라 다르게 요청합니다. 확인 서버(`probe/`)로 실제 요청을 기록해서 확인했습니다.

| n8n 노드 | 형식을 요청하는 방법 | 라우터의 판정 |
|---|---|---|
| Basic LLM Chain + Output Parser | 사용자 메시지 끝에 JSON 스키마 안내문을 붙임 | 응답 글자가 JSON으로 읽히는가 |
| AI Agent + Output Parser | `format_final_json_response`라는 도구를 하나 더 선언 | 최종 응답이 그 도구 호출인가 (중간 도구 호출은 판정하지 않음) |

한 에이전트 실행의 여러 호출(도구 왕복)은 첫 메시지와 시스템 프롬프트의 해시(`conversation_id`)로 묶습니다.

## 이름 규칙

작업 하나에 id 하나(`purchase-negotiation`)를 정하고, 모든 곳에서 같은 이름을 씁니다.

| 위치 | 규칙 | 예 |
|---|---|---|
| n8n 에이전트 노드 | `<Title> Agent` | Purchase Negotiation Agent |
| n8n 모델 노드 | `<Title> Model` | Purchase Negotiation Model |
| n8n credential | `Router - <Title>` | Router - Purchase Negotiation |
| 라우터 키 | `rk-<id>-<random>` | rk-purchase-negotiation-… |
| 라우터 클라이언트·작업 (`keys.local.yaml`, `router.yaml`) | `<id>` | purchase-negotiation |

Gemini API 키는 라우터만 하나 가집니다 (Google AI Studio 키 이름 `n8n-llm-router`).

## 실행

```bash
pip install pyyaml
cp .env.example .env                 # GEMINI_API_KEY 입력
cp keys.example.yaml keys.local.yaml # 라우터 키를 임의의 값으로 바꿈
python3 router.py                    # 127.0.0.1:8000
```

n8n을 Docker로 실행한다면, Gemini credential의 Host를 `http://host.docker.internal:8000`으로, API Key를 라우터 키로 넣습니다.

| 경로 | 내용 |
|---|---|
| `POST /v1beta/models/{model}:generateContent` | Gemini로 전달 |
| `GET /healthz` | 상태 |
| `GET /stats?window_min=10&by=task,model` | 호출 수, 에러율, 형식 실패 수, 지연 p50/p95, 토큰(입력·출력·생각·캐시·합계), 비용. `by`는 `client`, `task`, `model`, `conversation`(한 에이전트 실행), `day` 중에서 골라 묶음 |

## 파일

| 경로 | 내용 |
|---|---|
| `router.py` | 라우터 (표준 라이브러리 + PyYAML) |
| `router.yaml` | 모델 별칭과 작업별 모델 |
| `probe/probe_server.py` | n8n이 보내는 요청을 그대로 기록하는 확인 서버 (가짜 Gemini 응답) |
| `probe/router_probe_workflow.json` | 체인과 에이전트 두 모양으로 요청을 보내는 n8n 시험 워크플로 |
| `n8n/purchase_subflow.public.json` | 라우터를 붙일 구매 서브플로우 (웹훅 주소·시트 ID·credential ID를 지운 사본) |

## 진행 상황

- [x] 요청 형식 확인 (probe)
- [x] 키 확인, 작업별 모델, 설정 즉시 반영, 호출 기록, 형식 판정
- [ ] 구매 서브 실제 연결과 기록 수집
- [ ] 재시도와 기능 호환을 고려한 다른 모델로 넘기기
- [ ] 에러율 알림 (Teams)
- [ ] 모델 가격 입력과 비용 집계

# slack-dm-cleaner (간단 버전)

[English](README.md) | **한국어**

> **이 Python 버전은 더 이상 관리하지 않습니다.** macOS와 Windows용 앱 [slack-dm-cleaner](https://github.com/thisbok/slack-dm-cleaner)를 사용하세요. macOS에서는 키와 예약을 그대로 이어 쓰므로 둘을 동시에 켜 두지 마세요.

내가 보낸 Slack DM/그룹DM 메시지를 (스레드 답글 포함) 일괄 삭제합니다. macOS의 `/usr/bin/python3`(Xcode 명령줄 도구에 포함)로 동작하며 따로 설치할 패키지가 없습니다.

## 1. 토큰 발급 (최초 1회)

1. https://api.slack.com/apps → **Create New App** → **From a manifest** → 워크스페이스 선택
2. 아래 매니페스트(YAML)를 붙여넣고 생성
3. **Install to Workspace** 후 **OAuth & Permissions**에서 **User OAuth Token**(`xoxp-...`) 복사

```yaml
display_information:
  name: app test
oauth_config:
  scopes:
    user:
      - chat:write
      - im:read
      - im:history
      - mpim:read
      - mpim:history
      - users:read
settings:
  org_deploy_enabled: false
  socket_mode_enabled: false
  token_rotation_enabled: false
```

## 2. 사용

키는 `login` 명령이나 `ui` 화면의 **설정**에서 저장합니다. 어느 쪽이든 macOS 키체인에 보관됩니다.

```sh
./slack_dm_cleaner.py login                                # 토큰을 키체인에 저장
./slack_dm_cleaner.py ui                                   # 브라우저 화면으로 골라서 삭제
./slack_dm_cleaner.py list                                 # DM 목록
./slack_dm_cleaner.py delete --to 홍길동                    # 미리보기
./slack_dm_cleaner.py delete --to 홍길동 --execute          # 실제 삭제
./slack_dm_cleaner.py delete --deactivated                 # 비활성 계정과의 1:1 DM 미리보기
./slack_dm_cleaner.py delete --all --older-than 90         # 90일 지난 것 미리보기
./slack_dm_cleaner.py delete --all --after 2026-01-01 --before 2026-07-01
./slack_dm_cleaner.py logout                               # 토큰 제거
```

- `delete`는 `--execute`를 붙여야 실제로 삭제하며, 그때도 개수를 입력해 확인합니다.
- `--after`는 그날을 포함하고 `--before`는 **포함하지 않습니다.** `ui` 화면의 종료일은 그날을 포함합니다.

## 자동 삭제

`ui` 화면에서 대화를 고르고 **자동 삭제**를 누르면, 조건에 맞는 내 메시지를 지정한 날짜에 한 번, 또는 매일/매주 삭제합니다. 조건은 'N일 지난 메시지' 또는 '메시지를 보낸 날짜 범위'(시작일은 선택, 종료일은 그날 포함) 중에서 고릅니다.

```sh
./slack_dm_cleaner.py schedule         # 상태와 마지막 실행 결과
./slack_dm_cleaner.py schedule --off   # 끄기
```

- `ui` 명령이 켜져 있는 동안 실행됩니다. 브라우저 탭은 닫아도 됩니다.
- 꺼져 있거나 Mac이 잠자는 동안 지난 예약은 다음에 켜지거나 깨어난 뒤 한 번 실행됩니다.
- 다른 계정의 키로 바꾸거나 키를 삭제하면 자동으로 꺼집니다.

## 성능과 요청 한도

속도는 이 프로그램이나 언어가 아니라 [Slack의 요청 한도](https://docs.slack.dev/apis/web-api/rate-limits)로 정해집니다. 한도는 워크스페이스, 앱, API 메서드별로 1분 단위로 계산됩니다.

| 작업 | Slack 한도 | 이 프로그램 |
|---|---|---|
| 메시지 삭제 (`chat.delete`) | 분당 50회 이상 | 1.2초에 1개 = **초당 약 0.83개, 분당 최대 50개** |
| 메시지 조회 (`conversations.history`) | 분당 50회 이상 | 1회에 최대 200개, 대화 4개 동시 조회 |
| 스레드 답글 조회 (`conversations.replies`) | 분당 50회 이상 | 내 답글이 있을 수 있는 스레드마다 1회 이상 |
| DM 목록 (`conversations.list`) | 분당 20회 이상 | 1회에 최대 200개 |
| 상대 이름 (`users.info` / `users.list`) | 분당 100회 / 20회 이상 | 상대가 50명 이하면 한 명씩 4개 동시, 넘으면 한꺼번에 조회 |

삭제에 걸리는 최소 시간 (요청 간격으로 계산한 값):

| 메시지 | 시간 |
|---|---|
| 100개 | 약 2분 |
| 1,000개 | 약 20분 |
| 10,000개 | 약 3시간 20분 |

- 메시지는 하나씩 삭제합니다. Slack에는 내 DM을 한꺼번에 지우는 API가 없습니다.
- 한도를 넘으면(HTTP 429) Slack이 알려준 시간만큼 기다렸다가 자동으로 이어서 진행합니다.
- 네트워크나 서버 오류는 2, 4, 8, 16초 간격으로 다시 시도하고, 5번 실패하면 오류로 처리합니다.
- 조회 시간은 메시지 수보다 스레드 수에 크게 좌우됩니다. 내 답글이 없는 것이 확실한 스레드는 건너뜁니다.
- 위 한도는 직접 만든 내부용 Slack 앱 기준입니다. Marketplace 승인 없이 외부에 배포한 앱은 메시지 조회가 분당 1회, 1회 15개 수준으로 제한되므로, 각자 자기 워크스페이스에 앱을 만들어 사용하세요.

## 저장되는 데이터

- 키: macOS 키체인
- 대화별 개수: `~/Library/Application Support/slack-dm-cleaner/counts.json` (계정 ID, 대화 ID, 개수, 조회 기간과 시각만 저장하고 메시지 내용은 저장하지 않음). 키를 바꾸거나 삭제하면 지워집니다.
- 자동 삭제: 같은 폴더의 `schedule.json`(계정 ID, 대화 ID와 이름, 보관 기간, 예약 시각)과 `last-run.json`(마지막 결과)

## 테스트

```sh
/usr/bin/python3 -m unittest   # 가짜 Slack 서버 사용, 실제 키와 Slack을 쓰지 않음
```

## 제한

- 상대방이 보낸 메시지는 지울 수 없습니다.
- Slack이 열어 주지 않는 대화(`channel_not_found` 등)는 건너뛰고 이름을 알려줍니다. 나머지 대화는 계속 처리합니다.
- 삭제는 되돌릴 수 없습니다.
- 메시지만 지웁니다. 첨부했던 파일 자체는 Slack에 남습니다.
- 워크스페이스 설정에서 메시지 삭제나 앱 설치를 막아 두었다면 관리자 승인이 필요합니다.

## 라이선스

[MIT](LICENSE)

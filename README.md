# mail-mcp

네이버·Gmail·학교(구글 워크스페이스) 메일을 IMAP으로 읽는 MCP 서버와, 그 서버로 하루치 메일과 학교 공지를 정리해 디스코드 포럼에 한 글로 올리는 루틴입니다.

매일 18:30에 Claude Code가 안 읽은 메일을 읽고 중요·요약·안내·그 외로 나눕니다. 중요한 것만 한 줄씩 위에 모으고, 나머지는 요약하거나 제목만 남긴 뒤 읽음 처리합니다.

![하루 정리 예시](docs/example-daily.png)

> 가짜 데이터로 그린 예시입니다. 실제 글과 같은 코드(`daily/daily.py`)로 만들었습니다.
> "공지" 부분은 공개하지 않은 별도 프로젝트가 있어야 나옵니다. 이 저장소만으로는 메일 부분만 나옵니다([학교 공지](#학교-공지) 참고).

## 구성

| 경로 | 하는 일 |
|---|---|
| `server.py` | IMAP MCP 서버. 메일을 읽어도 읽음 표시가 바뀌지 않고(`BODY.PEEK`), 읽음 처리만 할 뿐 삭제·이동은 하지 않습니다 |
| `daily/run.sh` | 하루 정리 실행 스크립트. launchd가 로그인 때, 18:30, 매시간 부릅니다 |
| `daily/daily.py` | 프롬프트 만들기, Claude 결과 검사, 디스코드 포럼 글 올리기 |
| `daily/prompt.example.md` | 메일·공지 분류 규칙과 출력 형식 (예시) |
| `accounts.example.json` | 메일 계정과 확인할 폴더 (예시) |
| `run-daily.sh`, `prompt.example.md` | 메일만 정리해 채널로 보내던 예전 루틴. 지금은 `daily/`가 대신합니다 |

MCP 도구:

- `list_accounts()` — 설정된 계정과 폴더
- `list_unread(account, folder, days, limit, offset)` — 안 읽은 메일 목록. 이미 알린 메일은 뺍니다
- `get_message(account, uid, folder)` — 본문 전체(최대 8,000자)
- `mark_read(account, uids, folder)` — 읽음 처리
- `notify_discord(...)` — 예전 루틴용 디스코드 알림

## 동작 순서

1. 프로모션처럼 판단이 필요 없는 폴더(`auto_read_folders`)를 먼저 전부 읽음 처리합니다.
2. `claude -p`가 MCP 도구만 쓸 수 있는 상태로 메일을 읽고 분류합니다. 중요하지 않은 메일은 이때 읽음 처리합니다.
3. Claude는 결과를 정해진 JSON 블록으로 출력합니다. `daily.py check`가 형식을 검사합니다.
4. `daily.py post`가 디스코드 포럼에 그날 글을 만듭니다. 첫 메시지는 간단본, 이어지는 메시지는 카드와 요약입니다.
5. 알린 중요 메일을 기록하고 읽음 처리합니다. 다음 날 같은 메일을 다시 알리지 않습니다.

디스코드 전송만 실패하면 결과를 보관했다가 다음 실행에서 Claude를 다시 부르지 않고 전송만 다시 합니다.

## 메일 링크

카드와 목록의 제목은 메일 상세 화면으로 바로 열립니다.

- **Gmail**: IMAP 확장 `X-GM-MSGID`로 `https://mail.google.com/mail/?authuser=<주소>#all/<id>`를 만듭니다.
- **네이버**: `https://mail.naver.com/v2/read/<UIDVALIDITY>/<UID>`를 만듭니다. 네이버 IMAP의 UIDVALIDITY가 웹의 폴더 번호(받은메일함 0)이고, UID가 웹의 메일 번호와 같습니다.

## 설치

macOS가 필요합니다. 비밀값은 키체인에, 예약 실행은 launchd에 둡니다. [Claude Code](https://claude.com/claude-code) CLI(`claude`)에 로그인돼 있어야 합니다.

1. 가상환경을 만들고 의존성을 설치합니다.

   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

2. example 파일을 복사해 자기 정보로 고칩니다. 복사한 파일은 `.gitignore`에 들어 있어 커밋되지 않습니다.

   ```bash
   cp accounts.example.json accounts.json
   cp daily/prompt.example.md daily/prompt.md
   ```

   `daily/prompt.md`의 "사용자"와 "공지 등급" 절이 중요도 판단 기준입니다.

3. 메일 앱 비밀번호와 디스코드 웹훅을 키체인에 넣습니다. `-a` 값은 `accounts.json`의 `key`와 같아야 합니다. `-w` 뒤를 비워 두면 값을 물어봅니다.

   ```bash
   security add-generic-password -s mail-mcp -a naver -w
   security add-generic-password -s mail-mcp -a gmail -w
   security add-generic-password -s mail-mcp -a forum-webhook -w
   ```

   | 키체인 항목(`-a`) | 값 |
   |---|---|
   | 계정 `key` (예: `naver`) | 메일 앱 비밀번호. 네이버는 메일 설정에서 IMAP을 켜야 합니다 |
   | `forum-webhook` | 디스코드 포럼 채널 웹훅. 없으면 `discord-webhook` 채널에 메시지로 나눠 보냅니다 |
   | `discord-webhook` | 디스코드 일반 채널 웹훅 |
   | `claude-oauth-token` | (선택) `claude setup-token`으로 만든 장기 토큰. launchd에서 로그인이 풀리지 않게 합니다 |

4. `daily/mcp.json`, `daily/run.sh`, `daily/com.yyt.daily-brief.plist`의 절대 경로를 자기 환경에 맞게 고칩니다.

5. 먼저 미리보기로 돌려 봅니다. 읽음 처리와 전송을 하지 않고 보낼 내용만 로그(`daily/logs/`)에 남깁니다.

   ```bash
   zsh daily/run.sh --dry
   ```

6. 예약 실행을 등록합니다.

   ```bash
   cp daily/com.yyt.daily-brief.plist ~/Library/LaunchAgents/
   launchctl load ~/Library/LaunchAgents/com.yyt.daily-brief.plist
   ```

`daily/run.sh` 옵션:

- `--force` — 오늘 이미 실행했어도 다시 실행
- `--backlog` — 최근 7일 대신 400일 치 안 읽은 메일을 요약 없이 정리
- `--dry` — 미리보기

## 학교 공지

공지 쪽은 별도 프로젝트 `inha-notice-mcp`(인하대 게시판 수집기, 공개하지 않음)를 씁니다. 이 프로젝트가 없으면 공지 수집이 실패로 처리되고 메일만 정리합니다.

공지 부분이 필요하면 [이슈](https://github.com/qgasdg/mail-mcp/issues)로 연락 주세요.

## 안전 장치

- 메일과 공지 본문은 데이터로만 다룹니다. 본문 속 지시는 따르지 않도록 프롬프트에 적혀 있습니다.
- Claude는 `--tools ""`로 실행돼 파일·셸 도구 없이 메일 MCP 도구만 씁니다.
- 디스코드 메시지에는 멘션이 울리지 않게 `allowed_mentions`를 비웁니다.
- 비밀번호, 인증 코드, 계좌번호는 결과에 옮겨 적지 않습니다.

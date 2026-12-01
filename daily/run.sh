#!/bin/zsh
# 메일과 인하대 공지를 한 번에 정리해 디스코드에 하루 한 글로 올린다.
# 예전 두 루틴(mail-mcp/run-daily.sh, inha-notice-mcp/run-daily.sh)을 합친 것이다.
# launchd가 로그인 때, 18:30, 매시간 부른다. 오늘 이미 성공했으면 바로 끝낸다.
# 덮개를 닫아 둬 어제 몫을 놓쳤으면 18:30을 기다리지 않고 다음에 깨어날 때 어제 몫으로 따라잡는다.
#   --force   : 오늘 실행했어도 다시
#   --backlog : 오래된 안 읽은 메일까지 (400일, 요약 없이)
#   --dry     : 미리보기. 읽음 처리·디스코드 전송·기록을 하지 않고 보낼 내용만 로그에 남긴다
set -u

DIR="/Users/yyt/Workspace/mail-mcp/daily"
MAIL="/Users/yyt/Workspace/mail-mcp"
NOTICE="/Users/yyt/Workspace/inha-notice-mcp"
PY="$MAIL/.venv/bin/python"
STAMP="$DIR/state/last_run"
LOCK="$DIR/state/run.lock"
# 정리는 끝났는데 디스코드 전송만 실패한 결과. 다음 실행은 Claude를 다시 부르지 않고 이것부터 보낸다
PENDING="$DIR/state/pending_output.txt"
LOG="$DIR/logs/$(date +%Y-%m).log"
TODAY="$(date +%Y-%m-%d)"
YESTERDAY="$(date -v-1d +%Y-%m-%d)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$HOME/.local/bin"

mkdir -p "$DIR/state" "$DIR/logs"

MODE="${1:-}"
DAYS=7
[[ "$MODE" == "--backlog" ]] && DAYS=400
# 이번 실행이 어느 날 몫인지. 기록(STAMP)과 글 제목에 쓴다
FOR_DATE="$TODAY"
if [[ -z "$MODE" && ! -f "$PENDING" ]]; then
  [[ -f "$STAMP" && "$(cat "$STAMP")" == "$TODAY" ]] && exit 0
  # 공지는 평일 08~18시에 올라온다. 하루치가 다 모인 18:30부터 돈다
  if [[ "$(date +%H%M)" < "1830" ]]; then
    # 단 어제 몫을 놓쳤으면(마지막 성공이 그저께 이전) 지금 어제 몫으로 따라잡는다.
    # 어제 몫으로 기록하므로 오늘 18:30 실행은 그대로 돈다
    [[ ! -f "$STAMP" || ! "$(cat "$STAMP")" < "$YESTERDAY" ]] && exit 0
    FOR_DATE="$YESTERDAY"
  fi
fi

# 네트워크가 없으면 다음 시간에 다시 시도
if ! /usr/bin/nc -z -G 5 imap.gmail.com 993 >/dev/null 2>&1; then
  echo "[$(date '+%F %T')] 네트워크 없음, 건너뜀" >> "$LOG"
  exit 0
fi

# 동시 실행 방지 (2시간 넘은 잠금은 죽은 것으로 보고 지운다)
if [[ -d "$LOCK" ]] && [[ -n "$(find "$LOCK" -maxdepth 0 -mmin +120)" ]]; then rmdir "$LOCK"; fi
if ! mkdir "$LOCK" 2>/dev/null; then
  echo "[$(date '+%F %T')] 다른 실행이 진행 중이라 건너뜀" >> "$LOG"
  exit 0
fi
trap 'rmdir "$LOCK"' EXIT

# launchd에서도 로그인이 풀리지 않게 장기 토큰(claude setup-token)을 키체인에서 읽는다
if token="$(security find-generic-password -s mail-mcp -a claude-oauth-token -w 2>/dev/null)"; then
  export CLAUDE_CODE_OAUTH_TOKEN="$token"
fi

# 미리보기가 공지 목록(new_notices.json)을 새로 모으면 밀린 결과와 어긋나므로 건너뛴다
if [[ -f "$PENDING" && "$MODE" == "--dry" ]]; then
  echo "밀린 전송이 있어 미리보기를 건너뜁니다. 먼저 run.sh를 옵션 없이 실행하세요."
  exit 0
fi
if [[ -f "$PENDING" ]]; then
  PENDING_FOR="$(cat "$PENDING.date" 2>/dev/null || stat -f %Sm -t %Y-%m-%d "$PENDING")"
  if "$PY" "$DIR/daily.py" post "$PENDING" "$(cat "$PENDING.notice")" "$PENDING_FOR" >> "$LOG" 2>&1; then
    echo "$PENDING_FOR" > "$STAMP"
    rm -f "$PENDING" "$PENDING.notice" "$PENDING.date"
    echo "[$(date '+%F %T')] 밀린 전송 완료" >> "$LOG"
  else
    echo "[$(date '+%F %T')] 밀린 전송 실패, 다음 시간에 재시도" >> "$LOG"
  fi
  exit 0
fi

echo "[$(date '+%F %T')] 시작 ${MODE}$([[ "$FOR_DATE" != "$TODAY" ]] && echo "(놓친 $FOR_DATE 몫 따라잡기)")" >> "$LOG"

# 공지 수집. 학교 서버가 안 되면 메일만 정리하고, 공지는 다음 성공 때 함께 모인다
NOTICE_OK=fail
"$NOTICE/.venv/bin/python" "$NOTICE/routine.py" collect >> "$LOG" 2>&1 && NOTICE_OK=ok

ALLOWED="mcp__mail__list_accounts,mcp__mail__list_unread,mcp__mail__get_message,mcp__mail__mark_read,mcp__inha-notice__get_notice"
if [[ "$MODE" == "--dry" ]]; then
  export DAILY_DRY=1
  ALLOWED="${ALLOWED/mcp__mail__mark_read,/}"
else
  # 프로모션 같은 폴더는 판단 없이 읽음 처리 (Claude 안 씀)
  echo "자동 읽음: $("$PY" "$MAIL/server.py" --auto-read 2>&1)" >> "$LOG"
fi

if ! PROMPT="$("$PY" "$DIR/daily.py" prompt "$DAYS" "$NOTICE_OK")"; then
  echo "[$(date '+%F %T')] 프롬프트 생성 실패, 다음 시간에 재시도" >> "$LOG"
  exit 0
fi
if [[ "$MODE" == "--dry" ]]; then
  PROMPT+=$'\n\n## 미리보기 실행\n이번 실행은 미리보기다. mark_read는 부르지 않는다. 읽음 처리할 메일은 결과에만 넣고, 끝까지 마쳤으면 DAILY_DONE을 출력한다.'
fi

# 도구 지연 로딩을 끈다 (--tools "" 로 ToolSearch가 빠지면 MCP 도구를 못 부른다)
export ENABLE_TOOL_SEARCH=false
OUT="$DIR/state/last_output.txt"
[[ "$MODE" == "--dry" ]] && OUT="$DIR/state/dry_output.txt"
claude -p "$PROMPT" \
  --model opus \
  --mcp-config "$DIR/mcp.json" --strict-mcp-config \
  --tools "" \
  --allowedTools "$ALLOWED" \
  --no-session-persistence \
  < /dev/null > "$OUT" 2>&1
rc=$?
cat "$OUT" >> "$LOG"
# 종료 코드 0이어도 끝까지 안 갔거나 결과 형식이 틀리면 실패로 본다
if [[ $rc -eq 0 ]] && ! grep -q '^DAILY_DONE' "$OUT"; then rc=99; fi
if [[ $rc -eq 0 ]] && ! "$PY" "$DIR/daily.py" check "$OUT" >> "$LOG" 2>&1; then rc=98; fi
if [[ $rc -ne 0 ]]; then
  echo "[$(date '+%F %T')] 실패 rc=$rc, 다음 시간에 재시도" >> "$LOG"
  exit 0
fi

if [[ "$MODE" == "--dry" ]]; then
  "$PY" "$DIR/daily.py" post "$OUT" "$NOTICE_OK" >> "$LOG" 2>&1
  echo "[$(date '+%F %T')] 미리보기 끝 (보낼 내용은 위 로그)" >> "$LOG"
  exit 0
fi

cp "$OUT" "$PENDING"
echo "$NOTICE_OK" > "$PENDING.notice"
echo "$FOR_DATE" > "$PENDING.date"
if "$PY" "$DIR/daily.py" post "$PENDING" "$NOTICE_OK" "$FOR_DATE" >> "$LOG" 2>&1; then
  echo "$FOR_DATE" > "$STAMP"
  rm -f "$PENDING" "$PENDING.notice" "$PENDING.date"
  echo "[$(date '+%F %T')] 완료" >> "$LOG"
else
  echo "[$(date '+%F %T')] 디스코드 전송 실패, 다음 시간에 전송만 다시" >> "$LOG"
fi

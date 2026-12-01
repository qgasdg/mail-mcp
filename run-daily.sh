#!/bin/zsh
# 하루 한 번(18:30 이후) 메일 정리. launchd가 로그인 때, 18:30, 매시간 부른다.
# 오늘 이미 성공했으면 Claude를 부르지 않고 바로 끝낸다.
set -u

DIR="/Users/yyt/Workspace/mail-mcp"
STAMP="$DIR/state/last_run"
LOCK="$DIR/state/run.lock"
LOG="$DIR/logs/$(date +%Y-%m).log"
TODAY="$(date +%Y-%m-%d)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$HOME/.local/bin"

mkdir -p "$DIR/state" "$DIR/logs"

# --force: 오늘 실행했어도 다시. --backlog: 오래된 안 읽은 메일까지 (400일)
DAYS=7
[[ "${1:-}" == "--backlog" ]] && DAYS=400
[[ "${1:-}" != "--force" && "${1:-}" != "--backlog" && -f "$STAMP" && "$(cat "$STAMP")" == "$TODAY" ]] && exit 0
# 공지 루틴과 같이 18:30부터 돈다
[[ "${1:-}" != "--force" && "${1:-}" != "--backlog" && "$(date +%H%M)" < "1830" ]] && exit 0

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

echo "[$(date '+%F %T')] 시작" >> "$LOG"
cd "$DIR"
# 도구 지연 로딩을 끈다 (--tools "" 로 ToolSearch가 빠지면 MCP 도구를 못 부른다)
export ENABLE_TOOL_SEARCH=false
# 프로모션 같은 폴더는 판단 없이 읽음 처리 (Claude 안 씀)
echo "자동 읽음: $("$DIR/.venv/bin/python" "$DIR/server.py" --auto-read 2>&1)" >> "$LOG"
OUT="$DIR/state/last_output.txt"
claude -p "$(sed "s/{{DAYS}}/$DAYS/g" "$DIR/prompt.md")" \
  --model opus \
  --mcp-config "$DIR/mcp.json" --strict-mcp-config \
  --tools "" \
  --allowedTools "mcp__mail__list_accounts,mcp__mail__list_unread,mcp__mail__get_message,mcp__mail__mark_read,mcp__mail__notify_discord" \
  --no-session-persistence \
  > "$OUT" 2>&1
rc=$?
cat "$OUT" >> "$LOG"
# 종료 코드 0이어도 끝까지 안 갔으면 실패로 본다
if [[ $rc -eq 0 ]] && ! grep -q '^MAIL_TRIAGE_DONE' "$OUT"; then rc=99; fi

if [[ $rc -eq 0 ]]; then
  echo "$TODAY" > "$STAMP"
  echo "[$(date '+%F %T')] 완료" >> "$LOG"
else
  echo "[$(date '+%F %T')] 실패 rc=$rc, 다음 시간에 재시도" >> "$LOG"
fi

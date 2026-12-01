"""메일·인하대 공지 하루 정리 루틴의 Claude 바깥 부분. mail-mcp 가상환경으로 실행한다.

  daily.py prompt <days> <ok|fail>          : 합친 프롬프트를 만든다 (ok면 새 공지 목록을 끼워 넣는다)
  daily.py check <claude 출력 파일>          : 결과 블록이 제대로 된 JSON인지 확인한다
  daily.py post <claude 출력 파일> <ok|fail> [YYYY-MM-DD]
                                             : 디스코드에 하루 한 글로 올리고, 알린 메일·본 공지를 기록한다.
                                               날짜는 이 실행이 맡은 날(놓친 날을 따라잡을 때 어제)이다

포럼 웹훅(키체인 mail-mcp / forum-webhook)이 있으면 포럼에 그날 글을 만든다.
첫 메시지는 간단본이고, 글 안에 이어지는 메시지가 상세본이다.
포럼 웹훅이 없으면 메일 웹훅(discord-webhook) 채널에 같은 내용을 메시지로 나눠 보낸다.
DAILY_DRY=1이면 보내거나 기록하지 않고, 보낼 내용만 출력한다.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

DIR = Path(__file__).parent
NOTICE_DIR = Path("/Users/yyt/Workspace/inha-notice-mcp")
NEW_NOTICES = NOTICE_DIR / "state" / "new_notices.json"
sys.path.insert(0, str(DIR.parent))
import server as mail  # noqa: E402  mail-mcp/server.py

BEGIN, END = "DAILY_RESULT_BEGIN", "DAILY_RESULT_END"
DRY = os.environ.get("DAILY_DRY") == "1"
WEEKDAYS = "월화수목금토일"
# 카드 왼쪽 줄 색: 메일은 계정 구분 없이 진한 파랑, 1등급 공지 빨강, 나머지 공지 연한 파랑
MAIL_COLOR = 0x1D4ED8
NOTICE_COLORS = {1: 0xE5484D, 2: 0x9CC9F5}
BRIEF_LIMIT = 1900  # 디스코드 본문 제한 2000자에서 여유를 둔다


# ── 프롬프트 ──────────────────────────────────────────────────────────

def prompt(days: str, notice_ok: bool) -> str:
    t = (DIR / "prompt.md").read_text(encoding="utf-8")
    lines: list[str] = []
    status = "공지 수집 실패. 공지는 건너뛴다"
    if notice_ok:
        d = json.loads(NEW_NOTICES.read_text(encoding="utf-8"))
        lines = [json.dumps({k: n[k] for k in ("title", "date", "boards", "link")}, ensure_ascii=False)
                 for n in d["notices"]]
        status = f"since {d['since']}, {len(lines)}건"
    return (t.replace("{{DAYS}}", days).replace("{{NOTICE_STATUS}}", status)
            .replace("{{NOTICES}}", "\n".join(lines) or "(없음)"))


def _result(output_path: str) -> dict:
    out = Path(output_path).read_text(encoding="utf-8")
    m = re.search(rf"{BEGIN}\s*(\{{.*\}})\s*{END}", out, re.S)
    if not m:
        raise ValueError("Claude 출력에서 결과 블록을 못 찾음")
    # summary 안에 줄바꿈을 그대로 넣어도 읽히게 한다 (strict=False: 문자열 속 제어 문자 허용)
    res = json.loads(m.group(1), strict=False)
    if not isinstance(res.get("mail"), dict):
        raise ValueError("결과에 mail 항목이 없음")
    return res


# ── 디스코드 ──────────────────────────────────────────────────────────

def _send(webhook: str, payload: dict, query: str = "") -> dict:
    """웹훅으로 메시지 하나를 보낸다. 속도 제한(429)에 걸리면 기다렸다 다시 보낸다."""
    # 메일 내용이 그대로 실리므로 @everyone 같은 멘션은 울리지 않게 한다
    payload = {**payload, "allowed_mentions": {"parse": []}}
    if DRY:
        print(json.dumps({"query": query, **payload}, ensure_ascii=False, indent=1))
        return {"channel_id": "DRY"}
    for _ in range(5):
        req = urllib.request.Request(
            webhook + query,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "daily-brief (personal)"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20, context=mail.SSL_CTX) as r:
                body = r.read()
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise RuntimeError(f"디스코드 전송 실패: HTTP {e.code} {e.read()[:300]!r}")
            time.sleep(float(json.loads(e.read() or b"{}").get("retry_after", 2)) + 0.5)
    raise RuntimeError("디스코드 전송 실패: 속도 제한이 풀리지 않음")


def _text_messages(lines: list[str]) -> list[dict]:
    """줄 목록을 본문 제한(2000자)에 맞춰 메시지 여러 개로 나눈다."""
    msgs, buf = [], ""
    for line in lines:
        if len(buf) + len(line) + 1 > BRIEF_LIMIT:
            msgs.append({"content": buf})
            buf = ""
        buf += line + "\n"
    if buf.strip():
        msgs.append({"content": buf})
    return msgs


def _embed_messages(embeds: list[dict]) -> list[dict]:
    """카드를 메시지당 10장, 글자 합 6000자 제한에 맞춰 나눈다."""
    msgs, cur, size = [], [], 0
    for e in embeds:
        n = (len(e.get("title", "")) + len(e.get("description", ""))
             + len(e.get("author", {}).get("name", "")) + len(e.get("footer", {}).get("text", "")))
        if cur and (len(cur) == 10 or size + n > 5500):
            msgs.append({"embeds": cur})
            cur, size = [], 0
        cur.append(e)
        size += n
    if cur:
        msgs.append({"embeds": cur})
    return msgs


def _notice_embed(it: dict) -> dict:
    desc = it.get("reason") or ""
    if it.get("deadline"):
        desc += f"\n**마감**: {it['deadline']}"
    return {
        "title": (it.get("title") or "")[:250],
        "url": it.get("link") or None,
        "description": desc[:1000],
        "color": NOTICE_COLORS.get(it.get("tier"), NOTICE_COLORS[2]),
        "footer": {"text": " · ".join(it.get("boards") or [])[:200]},
    }


def _short(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[:n - 1] + "…"


def _lines(text: str, n: int) -> str:
    """_short와 같지만 줄바꿈은 살린다 (요약의 문장·글 목록을 한 줄씩 보이게)."""
    rows = [re.sub(r"\s+", " ", r).strip() for r in (text or "").splitlines()]
    text = "\n".join(r for r in rows if r)
    return text if len(text) <= n else text[:n - 1] + "…"


def _line(headline: str, url: str | None, tail: str, bold: bool = False) -> str:
    link = mail._masked_link(headline, url)
    return f"- {f'**{link}**' if bold else link}" + (f" — {tail}" if tail else "")


def _brief(m_res: dict, imp_notice: list[dict], links: dict, notices: dict | None) -> str:
    """간단본: 경고, 메일·공지 소제목 아래 중요 항목 한 줄씩, 맨 아래 작은 글씨로 건수."""
    imp_mail, digest, read = m_res.get("important", []), m_res.get("digest", []), m_res.get("marked_read", [])
    counts = f"-# 요약·안내 {len(digest)} · 그 외 읽음 {len(read)}"
    if notices is not None:
        counts += f" · 새 공지 {len(notices['notices'])}"

    warn = []
    if m_res.get("note"):
        warn.append(f"⚠️ {m_res['note']}")
    if notices is None:
        warn.append("⚠️ 공지 수집 실패 — 다음 실행에서 함께 확인합니다")
    elif notices["failed_boards"]:
        names = ", ".join(f["board"] for f in notices["failed_boards"][:10])
        warn.append(f"⚠️ 조회 실패 게시판 {len(notices['failed_boards'])}개: {names} (결과 불완전)")

    # headline·todo는 Claude가 한 줄에 맞춰 쓴다. 없으면 원래 제목·이유를 잘라 쓴다
    items = [("### 메일", _line(m.get("headline") or _short(m.get("subject"), 30), links.get(i),
                                m.get("todo") or _short(m.get("reason"), 40)))
             for i, m in enumerate(imp_mail)]
    items += [("### 공지", _line(it.get("headline") or _short(it.get("title"), 30), it.get("link"),
                                 it.get("todo") or (f"마감 {it['deadline']}" if it.get("deadline") else _short(it.get("reason"), 40)),
                                 bold=it.get("tier") == 1))
              for it in imp_notice]

    # 넘치면 뒤쪽 항목을 줄이고 카드로 넘긴다 (카드에는 전부 있다)
    budget = BRIEF_LIMIT - len(counts) - sum(len(w) + 1 for w in warn) - 60
    body, used, shown = [], 0, 0
    for section, line in items:
        add = ([section] if section not in body else []) + [line]
        size = sum(len(x) + 1 for x in add)
        if used + size > budget:
            break
        body += add
        used += size
        shown += 1
    if not items:
        body = ["중요 항목 없음"]
    elif shown < len(items):
        body.append(f"-# … 외 {len(items) - shown}건은 아래 카드에서 확인")
    return "\n".join([*warn, *body, counts])


def _details(m_res: dict, imp_notice: list[dict], notice_note: str | None, links: dict, digest_links: dict) -> list[dict]:
    """상세본: 중요 카드(메일+공지) 메시지와, 요약·안내·그 외 읽음·공지 메모 메시지."""
    msgs = _embed_messages([{**mail._mail_embed(m, links.get(i)), "color": MAIL_COLOR}
                            for i, m in enumerate(m_res.get("important", []))]
                           + [_notice_embed(it) for it in imp_notice])

    lines = []
    digest = list(enumerate(m_res.get("digest", [])))
    for kind in ("요약", "안내"):
        group = [(i, m) for i, m in digest if (m.get("kind") if m.get("kind") in ("요약", "안내") else "요약") == kind]
        if group:
            lines.append(f"### {kind}")
        for i, m in group:
            head = mail._masked_link(m.get("headline") or _short(m.get("subject"), 40), digest_links.get(i))
            # 제목 줄과 요약을 한 덩어리로 둬서 메시지가 나뉘어도 떨어지지 않게 한다
            lines.append(f"**{head}** · {_short(mail._sender(m.get('from')), 30)}\n{_lines(m.get('summary'), 500)}\n")
    read = m_res.get("marked_read", [])
    if read:
        lines.append(f"-# 그 외 읽음 {len(read)}건")
        lines += [f"-# • {_short(mail._sender(m.get('from')), 30)} — {_short(m.get('subject'), 60)}" for m in read[:60]]
        if len(read) > 60:
            lines.append(f"-# … 외 {len(read) - 60}건")
    if notice_note:
        lines.append(f"-# 공지 메모: {_short(notice_note, 300)}")
    return msgs + _text_messages(lines)


def post(output_path: str, notice_ok: bool, for_date: str | None = None) -> None:
    res = _result(output_path)
    m_res, n_res = res["mail"], res.get("notice") or {}
    notices = json.loads(NEW_NOTICES.read_text(encoding="utf-8")) if notice_ok else None
    imp_notice = n_res.get("important", []) if notice_ok else []
    ran = datetime.fromtimestamp(Path(output_path).stat().st_mtime)
    # 글 제목은 이 실행이 맡은 날짜로 단다 (놓친 어제 몫을 오늘 따라잡으면 어제 날짜)
    day = datetime.strptime(for_date, "%Y-%m-%d") if for_date else ran

    links, keys = mail._resolve(m_res.get("important", []))
    try:
        digest_links, _ = mail._resolve(m_res.get("digest", []))
    except Exception:
        digest_links = {}  # 링크를 못 만들어도 요약은 보낸다

    brief = _brief(m_res, imp_notice, links, notices)
    if day.date() < ran.date():
        brief += f"\n-# 18:30에 Mac이 잠자기 중이라 {ran:%m/%d %H:%M}에 늦게 정리했습니다"
    details = _details(m_res, imp_notice, n_res.get("note") if notice_ok else None, links, digest_links)

    try:
        webhook, forum = mail._secret("forum-webhook"), True
    except RuntimeError:
        webhook, forum = mail._secret("discord-webhook"), False  # 포럼을 아직 안 만들었으면 기존 메일 채널로

    n_imp = len(m_res.get("important", [])) + len(imp_notice)
    if forum:
        # 첫 메시지로 포럼 글을 만들고, 응답의 channel_id(글 ID)로 이어서 보낸다
        thread_name = f"{day:%m/%d}({WEEKDAYS[day.weekday()]}) 중요 {n_imp}건"
        if m_res.get("digest"):
            thread_name += f" · 요약 {len(m_res['digest'])}건"
        thread_id = _send(webhook, {"content": brief, "thread_name": thread_name}, "?wait=true")["channel_id"]
        for msg in details:
            _send(webhook, msg, f"?thread_id={thread_id}")
    else:
        # 채널에는 글 제목이 없으니 날짜를 간단본 맨 위에 붙인다
        brief = f"**{day:%m/%d}({WEEKDAYS[day.weekday()]}) 하루 정리**\n{brief}"
        for msg in [{"content": brief}, *details]:
            _send(webhook, msg)

    if DRY:
        return
    # 알린 중요 메일은 다음 실행부터 다시 알리지 않는다
    notified = mail._load_notified()
    for acc, key in keys:
        notified.setdefault(acc, []).append(key)
    mail._save_notified(notified)
    # 알렸으니 중요 메일도 읽음 처리한다 (실패해도 알림은 이미 나갔으므로 다시 보내지 않는다)
    important_read = mail.mark_notified_read(m_res.get("important", []))
    if any(n < 0 for n in important_read.values()):
        print(f"중요 메일 읽음 처리 일부 실패: {important_read}")
    if notice_ok:
        subprocess.run([str(NOTICE_DIR / ".venv/bin/python"), str(NOTICE_DIR / "routine.py"), "commit"], check=True)
    print(f"전송 완료({'포럼' if forum else '메일 채널'}): 중요 {n_imp}건, 요약·안내 {len(m_res.get('digest', []))}건, "
          f"그 외 {len(m_res.get('marked_read', []))}건, 메시지 {1 + len(details)}개")


if __name__ == "__main__":
    cmd, args = (sys.argv[1] if len(sys.argv) > 1 else ""), sys.argv[2:]
    if cmd == "prompt" and len(args) == 2:
        print(prompt(args[0], args[1] == "ok"))
    elif cmd == "check" and len(args) == 1:
        try:
            _result(args[0])
        except (ValueError, json.JSONDecodeError) as e:
            raise SystemExit(f"결과 형식 오류: {e}")
    elif cmd == "post" and len(args) in (2, 3):
        post(args[0], args[1] == "ok", args[2] if len(args) == 3 else None)
    else:
        raise SystemExit("사용법: daily.py prompt <days> <ok|fail> | check <출력> | post <출력> <ok|fail> [YYYY-MM-DD]")

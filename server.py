"""개인 메일 IMAP MCP 서버.

네이버·구글 개인·인하대(구글 워크스페이스) 메일을 IMAP으로 읽고,
읽음 처리하고, 디스코드 웹훅으로 알림을 보낸다.

도구:
  - list_accounts()                    : 설정된 계정 목록
  - list_unread(account, days?, limit?) : 안 읽은 메일 목록 (읽음 표시 안 바뀜)
  - get_message(account, uid)          : 본문 전체 (읽음 표시 안 바뀜)
  - mark_read(account, uids)           : 읽음 처리
  - notify_discord(important, marked_read, digest?) : 하루치 정리 결과를 디스코드로 전송

비밀값(앱 비밀번호, 웹훅 URL)은 macOS 키체인에서 읽는다.
  security add-generic-password -s mail-mcp -a <계정 key> -w
  security add-generic-password -s mail-mcp -a discord-webhook -w
"""

from __future__ import annotations

import email
import imaplib
import json
import re
import ssl
import subprocess
import urllib.request
from datetime import datetime, timedelta
from email.policy import default as default_policy
from email.utils import parseaddr
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional

import certifi
from mcp.server.fastmcp import FastMCP

ROOT = Path(__file__).parent
ACCOUNTS = {a["key"]: a for a in json.loads((ROOT / "accounts.json").read_text(encoding="utf-8"))}
NOTIFIED_PATH = ROOT / "state" / "notified.json"
KEYCHAIN_SERVICE = "mail-mcp"
# python.org 파이썬은 시스템 인증서를 안 쓰므로 certifi 묶음을 쓴다
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

mcp = FastMCP("mail")


# ── 비밀값 ────────────────────────────────────────────────────────────

def _secret(name: str) -> str:
    r = subprocess.run(
        ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name, "-w"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"키체인에 '{KEYCHAIN_SERVICE}/{name}' 항목이 없습니다")
    return r.stdout.strip()


# ── 이미 알린 메일 기록 (중요 메일은 안 읽음으로 남기므로 다음 날 중복 알림 방지) ──

def _load_notified() -> dict[str, list[str]]:
    if NOTIFIED_PATH.exists():
        return json.loads(NOTIFIED_PATH.read_text(encoding="utf-8"))
    return {}


def _save_notified(data: dict[str, list[str]]) -> None:
    NOTIFIED_PATH.parent.mkdir(exist_ok=True)
    # 계정당 최근 2000건만 유지
    trimmed = {k: v[-2000:] for k, v in data.items()}
    NOTIFIED_PATH.write_text(json.dumps(trimmed, ensure_ascii=False, indent=1), encoding="utf-8")


# ── IMAP ──────────────────────────────────────────────────────────────

def _folders(account: str) -> dict[str, str]:
    """확인 대상 폴더 {IMAP 이름: 표시 이름}. 설정이 없으면 받은편지함만."""
    return {f["imap"]: f["label"] for f in ACCOUNTS[account].get("folders", [{"imap": "INBOX", "label": "받은편지함"}])}


def _connect(account: str, folder: str = "INBOX") -> tuple[imaplib.IMAP4_SSL, str]:
    if account not in ACCOUNTS:
        raise ValueError(f"알 수 없는 계정: {account} (가능: {', '.join(ACCOUNTS)})")
    a = ACCOUNTS[account]
    conn = imaplib.IMAP4_SSL(a["host"], a.get("port", 993), timeout=30)
    conn.login(a["user"], _secret(account))
    status, _ = conn.select(_quote(folder))
    if status != "OK":
        conn.logout()
        raise ValueError(f"폴더를 열 수 없음: {account}/{folder}")
    # UIDVALIDITY가 바뀌면 UID가 재사용되므로 기록 키에 포함한다
    status, data = conn.response("UIDVALIDITY")
    validity = data[0].decode() if data and data[0] else "0"
    return conn, validity


def _quote(folder: str) -> str:
    return f'"{folder}"' if " " in folder else folder


def _notified_key(folder: str, validity: str, uid: str) -> str:
    # 받은편지함은 예전 형식(validity:uid)을 유지한다
    return f"{validity}:{uid}" if folder == "INBOX" else f"{folder}:{validity}:{uid}"


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _body_text(msg: email.message.EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        content = part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        content = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    if part.get_content_type() == "text/html":
        p = _TextExtractor()
        p.feed(content)
        content = " ".join(p.parts)
    return re.sub(r"\s+", " ", content).strip()


def _fetch(conn: imaplib.IMAP4_SSL, uid: str) -> email.message.EmailMessage:
    # BODY.PEEK: 가져와도 읽음 표시(\Seen)가 바뀌지 않는다
    status, data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
    if status != "OK" or not data or data[0] is None:
        raise ValueError(f"메일을 찾을 수 없음: uid={uid}")
    return email.message_from_bytes(data[0][1], policy=default_policy)


def _summary(msg: email.message.EmailMessage, uid: str, snippet_len: int) -> dict:
    return {
        "uid": uid,
        "from": str(msg.get("From", "")),
        "to": str(msg.get("To", "")),
        "subject": str(msg.get("Subject", "")),
        "date": str(msg.get("Date", "")),
        "list_unsubscribe": bool(msg.get("List-Unsubscribe")),
        "snippet": _body_text(msg)[:snippet_len],
    }


@mcp.tool()
def list_accounts() -> list[dict]:
    """설정된 메일 계정과 확인 대상 폴더 목록. key를 다른 도구의 account 인자로 쓴다."""
    return [
        {"key": a["key"], "label": a["label"], "user": a["user"],
         "folders": [{"folder": k, "label": v} for k, v in _folders(a["key"]).items()]}
        for a in ACCOUNTS.values()
    ]


@mcp.tool()
def list_unread(account: str, folder: str = "INBOX", days: int = 7, limit: int = 60, offset: int = 0) -> dict:
    """한 폴더의 안 읽은 메일을 최신순으로 반환한다. 읽음 표시는 바뀌지 않는다.

    이미 디스코드로 알린 메일은 제외한다.
    folder: list_accounts가 준 폴더 이름. days: 최근 며칠 메일만 볼지.
    limit/offset: 페이지 나누기. has_more가 true면 offset을 늘려 다시 부른다.
    """
    conn, validity = _connect(account, folder)
    try:
        since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
        status, data = conn.uid("SEARCH", None, "UNSEEN", "SINCE", since)
        uids = data[0].split() if data and data[0] else []
        notified = set(_load_notified().get(account, []))
        uids = [u.decode() for u in reversed(uids) if _notified_key(folder, validity, u.decode()) not in notified]
        total = len(uids)
        page = uids[offset:offset + limit]
        items = [_summary(_fetch(conn, u), u, 400) for u in page]
        return {"account": account, "folder": folder, "total_unread": total, "offset": offset,
                "returned": len(items), "has_more": offset + len(items) < total, "messages": items}
    finally:
        conn.logout()


@mcp.tool()
def get_message(account: str, uid: str, folder: str = "INBOX") -> dict:
    """메일 한 통의 본문 전체(최대 8000자). 읽음 표시는 바뀌지 않는다."""
    conn, _ = _connect(account, folder)
    try:
        return _summary(_fetch(conn, uid), uid, 8000)
    finally:
        conn.logout()


def _mark_read(account: str, folder: str, uids: list[str]) -> int:
    if not uids:
        return 0
    conn, _ = _connect(account, folder)
    try:
        for i in range(0, len(uids), 200):
            status, _ = conn.uid("STORE", ",".join(uids[i:i + 200]), "+FLAGS.SILENT", r"(\Seen)")
            if status != "OK":
                raise RuntimeError(f"읽음 처리 실패: {status}")
        return len(uids)
    finally:
        conn.logout()


@mcp.tool()
def mark_read(account: str, uids: list[str], folder: str = "INBOX") -> dict:
    """한 폴더의 메일을 읽음 처리한다(\\Seen 플래그 추가). 삭제·이동은 하지 않는다."""
    return {"account": account, "folder": folder, "marked": _mark_read(account, folder, uids)}


def mark_notified_read(items: list[dict]) -> dict[str, int]:
    """디스코드로 알린 중요 메일을 계정·폴더별로 읽음 처리한다.

    알림이 이미 나갔으므로 실패해도 예외를 내지 않고, 실패한 메일함은 -1로 돌려준다.
    """
    by_box: dict[tuple[str, str], list[str]] = {}
    for m in items:
        if m.get("account") in ACCOUNTS and m.get("uid"):
            by_box.setdefault((m["account"], m.get("folder") or "INBOX"), []).append(str(m["uid"]))
    result = {}
    for (acc, folder), uids in by_box.items():
        try:
            result[f"{acc}/{folder}"] = _mark_read(acc, folder, uids)
        except Exception:
            result[f"{acc}/{folder}"] = -1
    return result


def auto_read_all() -> dict[str, int]:
    """auto_read_folders(예: 네이버 프로모션)의 안 읽은 메일을 판단 없이 전부 읽음 처리한다."""
    result = {}
    for acc, a in ACCOUNTS.items():
        for f in a.get("auto_read_folders", []):
            conn, _ = _connect(acc, f["imap"])
            try:
                status, data = conn.uid("SEARCH", None, "UNSEEN")
                uids = [u.decode() for u in (data[0].split() if data and data[0] else [])]
            finally:
                conn.logout()
            result[f"{a['label']}/{f['label']}"] = _mark_read(acc, f["imap"], uids)
    return result


# ── 디스코드 ──────────────────────────────────────────────────────────

ACCOUNT_COLORS = {"naver": 0x03C75A, "gmail": 0xEA4335, "inha": 0x005BAC}


def _post_discord(payload: dict) -> None:
    # 메일 내용이 그대로 실리므로 @everyone 같은 멘션은 울리지 않게 한다
    payload = {**payload, "allowed_mentions": {"parse": []}}
    req = urllib.request.Request(
        _secret("discord-webhook"),
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "mail-mcp (personal)"},
    )
    with urllib.request.urlopen(req, timeout=20, context=SSL_CTX) as r:
        if r.status >= 300:
            raise RuntimeError(f"디스코드 전송 실패: HTTP {r.status}")


def _web_link(account: str, conn: imaplib.IMAP4_SSL, uid: str, validity: str) -> Optional[str]:
    """메일을 웹에서 여는 링크. Gmail은 X-GM-MSGID로, 네이버는 폴더 번호와 UID로 바로 연다."""
    a = ACCOUNTS[account]
    if "naver" in a["host"]:
        # 네이버 IMAP은 UIDVALIDITY가 웹 폴더 번호(받은메일함 0)이고, UID가 웹 메일 번호다
        return f"https://mail.naver.com/v2/read/{validity}/{uid}"
    if a["host"] != "imap.gmail.com":
        return None
    status, data = conn.uid("FETCH", uid, "(X-GM-MSGID)")
    m = re.search(rb"X-GM-MSGID (\d+)", data[0] if status == "OK" and data and data[0] else b"")
    # authuser로 계정을 고른다 (/u/<주소>/ 경로는 404가 난다). 여러 구글 계정에 로그인돼 있어도 맞는 계정으로 열린다
    return f"https://mail.google.com/mail/?authuser={a['user']}#all/{int(m.group(1)):x}" if m else None


def _resolve(items: list[dict]) -> tuple[dict[int, Optional[str]], list[tuple[str, str]]]:
    """메일마다 웹 링크와 기록 키를 만든다 (계정·폴더당 한 번만 접속)."""
    links: dict[int, Optional[str]] = {}
    keys: list[tuple[str, str]] = []
    by_box: dict[tuple[str, str], list[int]] = {}
    for i, m in enumerate(items):
        if m.get("account") in ACCOUNTS and m.get("uid"):
            by_box.setdefault((m["account"], m.get("folder") or "INBOX"), []).append(i)
    for (acc, folder), idxs in by_box.items():
        conn, validity = _connect(acc, folder)
        try:
            for i in idxs:
                uid = str(items[i]["uid"])
                try:
                    links[i] = _web_link(acc, conn, uid, validity)
                except Exception:
                    links[i] = None  # 링크가 없어도 알림은 보낸다
                keys.append((acc, _notified_key(folder, validity, uid)))
        finally:
            conn.logout()
    return links, keys


def _post_lines(title: str, lines: list[str]) -> None:
    """줄 목록을 디스코드 본문 제한(2000자)에 맞춰 나눠 보낸다."""
    buf = title + "\n"
    for line in lines:
        if len(buf) + len(line) + 1 > 1900:
            _post_discord({"content": buf})
            buf = ""
        buf += line + "\n"
    if buf.strip():
        _post_discord({"content": buf})


def _label(account: str) -> str:
    return ACCOUNTS.get(account, {}).get("label", account)


def _sender(raw: str) -> str:
    """'이름 <주소>'에서 이름만 (디스코드가 주소를 파란 링크로 바꿔 눈에 거슬린다). 이름이 없으면 주소."""
    name, addr = parseaddr(raw or "")
    return name or addr or raw or ""


def _masked_link(text: str, url: Optional[str]) -> str:
    # 대괄호가 남아 있으면 [제목](링크) 형식이 깨진다
    text = text.replace("[", "(").replace("]", ")")
    return f"[{text}](<{url}>)" if url else text


def _mail_embed(m: dict, link: Optional[str]) -> dict:
    """중요 메일 카드 1장."""
    return {
        "title": (m.get("subject") or "(제목 없음)")[:250],
        "url": link,
        "description": (m.get("reason") or "")[:1000],
        "color": ACCOUNT_COLORS.get(m.get("account", ""), 0x888888),
        "author": {"name": f"[{_label(m.get('account', ''))}] {_sender(m.get('from', ''))}"[:250]},
    }


def _digest_lines(digest: list[dict], links: dict[int, Optional[str]]) -> list[str]:
    """정보성 글·안내문을 제목 줄 + 요약 한 단락씩으로 만든다."""
    blocks = []
    for i, m in enumerate(digest):
        title = _masked_link((m.get("subject") or "(제목 없음)")[:100], links.get(i))
        summary = re.sub(r"\s+", " ", m.get("summary") or "").strip()[:400]
        blocks.append(f"**[{m.get('kind') or '요약'}]** {title} — {_label(m.get('account', ''))} · "
                      f"{_sender(m.get('from', ''))[:40]}\n> {summary}")
    return blocks


def _read_lines(marked_read: list[dict]) -> list[str]:
    """그 외 읽음 처리한 메일을 한 줄씩 (최대 60줄)."""
    lines = [
        f"• [{_label(m.get('account', ''))}] {_sender(m.get('from', ''))[:40]} — {m.get('subject', '')[:60]}"
        for m in marked_read[:60]
    ]
    if len(marked_read) > 60:
        lines.append(f"… 외 {len(marked_read) - 60}건")
    return lines


@mcp.tool()
def notify_discord(important: list[dict], marked_read: list[dict],
                   digest: Optional[list[dict]] = None, note: Optional[str] = None) -> dict:
    """하루치 메일 정리 결과를 디스코드로 보낸다. 보낸 뒤 중요 메일도 읽음 처리한다.

    important: [{account, folder, uid, from, subject, reason}] — 중요 메일 (카드 1장씩)
    digest: [{account, folder, uid, from, subject, kind, summary}] — 정보성 글("요약")·안내문("안내").
            읽음 처리했지만 내용을 짧게 알린다 (제목 + 요약 한 단락씩)
    marked_read: [{account, from, subject}] — 그 외 읽음 처리한 메일 (한 줄씩 요약, 최대 60줄)
    note: 맨 위에 붙일 한 줄 (선택)
    """
    today = datetime.now().strftime("%m/%d")
    digest = digest or []

    links, keys = _resolve(important)
    try:
        digest_links, _ = _resolve(digest)
    except Exception:
        digest_links = {}  # 링크를 못 만들어도 요약은 보낸다

    embeds = [_mail_embed(m, links.get(i)) for i, m in enumerate(important)]

    header = (f"**{today} 메일 정리** — 중요 {len(important)}건 · 요약·안내 {len(digest)}건"
              f" · 그 외 읽음 처리 {len(marked_read)}건")
    if note:
        header += f"\n{note}"

    # 디스코드 제한: 메시지당 임베드 10개, 본문 2000자
    chunks = [embeds[i:i + 10] for i in range(0, len(embeds), 10)] or [[]]
    for i, chunk in enumerate(chunks):
        _post_discord({"content": header if i == 0 else None, "embeds": chunk})

    if digest:
        _post_lines("요약·안내:", _digest_lines(digest, digest_links))

    if marked_read:
        _post_lines("그 외 읽음 처리한 메일:", _read_lines(marked_read))

    # 알린 중요 메일 기록
    notified = _load_notified()
    for acc, key in keys:
        notified.setdefault(acc, []).append(key)
    _save_notified(notified)
    # 알렸으니 중요 메일도 읽음 처리한다
    important_read = mark_notified_read(important)

    return {"sent": True, "important": len(important), "digest": len(digest), "marked_read": len(marked_read),
            "important_read": important_read}


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--auto-read"]:
        print(json.dumps(auto_read_all(), ensure_ascii=False))
    else:
        mcp.run()

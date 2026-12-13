# -*- coding: utf-8 -*-
"""
카카오 선물하기 체험단 — 내 PC용 웹 조종판 (표준 라이브러리만 사용, 추가 설치 없음)

    python web_ui.py                 # http://127.0.0.1:8765 를 띄우고 브라우저를 연다
    python web_ui.py --port 9000     # 다른 포트
    python web_ui.py --no-browser    # 브라우저를 자동으로 열지 않음

안전
  - 127.0.0.1(이 PC)에만 열립니다. 같은 와이파이의 다른 기기에서도 접속되지 않습니다.
  - 노션 토큰·카카오 비밀번호는 화면으로 내보내지 않습니다(열 이름만 읽고 씁니다).
  - 실제 신청은 main.py 의 같은 함수를 그대로 불러 실행합니다(터미널 실행과 동일한 동작).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import main

APP_VERSION = main.APP_VERSION
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
LOG_MAX = 4000          # 로그 창에 보관할 최대 줄 수
ROOT = Path(__file__).resolve().parent
# 로그인 아이디 메모장 — 한 줄에 하나씩. 개인 메일·아이디가 들어가므로 .gitignore 에 있다(커밋 금지).
ACCOUNTS_FILE = "accounts.txt"
ACCOUNTS_MAX_BYTES = 200_000


def now_text() -> str:
    return datetime.now().strftime("%H:%M:%S")


# ---------------------------------------------------------------------------
# 0. 상태 (실행 로그·작업 상태) — 한 프로세스 안에서만 산다
# ---------------------------------------------------------------------------
def _batch_state() -> dict:
    return {"running": False, "stop": False, "results": [], "started_at": None,
            "finished_at": None, "stopped": False, "error": None, "accounts": [], "summary": None, "wait": None}


STATE = {
    "lock": threading.Lock(),
    "job": None,             # {"kind": "apply", "thread": Thread, "argv": [...]}
    "console": [],           # 작업 로그 줄
    "phase": "idle",         # idle | running
    "started_at": None,
    "finished_at": None,
    "summary": None,         # {"rc": 0, "ok": 3, "skip": 0, "fail": 0, "notion": (2, 0)}
    "proc": None,            # 로그인 창 서브프로세스
    "login": None,           # 마지막으로 확인한 로그인 상태
    "login_checked_at": None,
    "columns": None,         # 노션 참가자 열 목록(한 번 읽어 캐시)
    "columns_error": None,   # 열 목록을 못 읽은 사유(화면에 그대로 보여 준다)
    "auto_column": None,     # 마지막 닉네임 자동 매칭 결과(적용·생략 사유까지)
    "batch": _batch_state(),
    "auto": None,            # 진행 중인 자동 로그인 작업 {"thread", "started_at", "login_id"}
}


_AUTO_LOCK = threading.Lock()   # notion_secret.json 의 _auto_column 기록을 고칠 때만 쓰는 잠금


def reset_state():
    """테스트·재실행용 상태 초기화."""
    with STATE["lock"]:
        STATE.update({"job": None, "console": [], "phase": "idle", "started_at": None,
                      "finished_at": None, "summary": None, "proc": None,
                      "login": None, "login_checked_at": None, "columns": None,
                      "columns_error": None, "auto_column": None, "auto": None, "batch": _batch_state()})
    reset_wish()


# ---------------------------------------------------------------------------
# 0-C. 위시 정리(발표 완료) 상태 — 신청 작업 로그와 섮이지 않게 따로 둔다
#   phase: idle | running · lines: 위시 정리 화면에 흐르는 로그
#   plan: 마지막 미리보기/삭제 계획 · token: 확정 전 미리보기 지문 · result: 마지막 결과
# ---------------------------------------------------------------------------
WISH_LOG_MAX = 600
WISH = {"lock": threading.Lock(), "phase": "idle", "lines": [], "total": 0,
        "plan": None, "token": None, "result": None, "started_at": None, "finished_at": None}


def reset_wish():
    with WISH["lock"]:
        WISH.update({"phase": "idle", "lines": [], "total": 0, "plan": None, "token": None,
                     "result": None, "started_at": None, "finished_at": None})


def wish_add_line(text: str):
    text = (text or "").rstrip()
    if not text:
        return
    with WISH["lock"]:
        WISH["lines"].append(text)
        if len(WISH["lines"]) > WISH_LOG_MAX:
            del WISH["lines"][: len(WISH["lines"]) - WISH_LOG_MAX]


def wish_status(since: int = 0) -> dict:
    with WISH["lock"]:
        lines = list(WISH["lines"])
        plan = WISH["plan"]
        if isinstance(plan, dict):
            # 화면은 요약·후보 목록만 쓰므로 너무 길게 돌려주지 않는다(1.2초마다 다시 읽는다).
            plan = {**plan, "candidates": list(plan.get("candidates") or [])[:300],
                    "kept": list(plan.get("kept") or [])[:50],
                    "skipped": list(plan.get("skipped") or [])[:50]}
        return {"lines": lines[max(0, int(since)):], "total": len(lines),
                "running": WISH["phase"] == "running", "phase": WISH["phase"],
                "plan": plan, "result": WISH["result"],
                "started_at": WISH["started_at"], "finished_at": WISH["finished_at"]}


def add_line(line: str):
    text = (line or "").rstrip()
    if not text:
        return
    with STATE["lock"]:
        STATE["console"].append(text)
        if len(STATE["console"]) > LOG_MAX:
            del STATE["console"][: len(STATE["console"]) - LOG_MAX]


class LineWriter(io.TextIOBase):
    """print() 출력을 줄 단위로 STATE['console'] 에 옮긴다(여러 스레드가 써도 줄이 깨지지 않게 잡금)."""

    def __init__(self, sink):
        self._sink = sink
        self._buf = ""
        self._lock = threading.Lock()

    def write(self, s):
        with self._lock:
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                self._sink(line)
        return len(s)

    def flush(self):
        with self._lock:
            if self._buf:
                self._sink(self._buf)
                self._buf = ""

    def isatty(self):
        return False


# ---------------------------------------------------------------------------
# 0-B. 계정 메모장(accounts.txt) — 로그인 아이디 목록
#   · 사용자가 윈도우 메모장에서 직접 적어 두는 파일. 웹 조종판에서도 읽고 바로 고칠 수 있다.
#   · 빈 줄과 '#' 주석 줄은 무시하고, '별명 | 아이디' 와 '아이디' 단독 형식을 모두 받는다.
#   · 파일 내용을 화면으로 돌려주지만 이 PC(127.0.0.1) 안에서만 열리는 화면이다.
# ---------------------------------------------------------------------------
def accounts_path() -> Path:
    p = Path(ACCOUNTS_FILE)
    return p if p.is_absolute() else ROOT / p


def parse_accounts(text: str) -> list:
    """메모장 내용 → [{'label': 별명, 'account': 아이디}] (주석·빈 줄 무시, 중복 제거)."""
    rows, seen = [], set()
    for raw in str(text or "").splitlines():
        line = raw.split("#", 1)[0].strip()      # 줄 끝 주석(# 메모)까지 처리
        if not line:
            continue
        label, account = "", line
        if "|" in line:
            left, right = line.split("|", 1)
            label, account = left.strip(), right.strip()
        if not account:
            continue
        key = account.lower()                     # 메일 주소는 대소문자만 다른 중복도 한 번만
        if key in seen:
            continue
        seen.add(key)
        rows.append({"label": label, "account": account})
    return rows


def read_accounts() -> dict:
    """메모장을 읽어 목록으로 돌려준다. 파일이 없어도 오류가 아니라 exists=False 로 알린다."""
    p = accounts_path()
    base = {"exists": p.is_file(), "accounts": [], "count": 0, "text": "",
            "name": p.name, "path": str(p)}
    if not base["exists"]:
        return {"ok": True, **base}
    try:
        text = p.read_text(encoding="utf-8-sig")    # 윈도우 메모장이 붙이는 BOM 도 읽는다
    except Exception as exc:
        return {"ok": False, **base, "error": f"메모장을 읽지 못했습니다({type(exc).__name__})."}
    accounts = parse_accounts(text)
    saved = {account.casefold() for account in main.eligible_batch_accounts(row["account"] for row in accounts)}
    selected = set(main.selected_batch_accounts(saved))
    mapping = main.load_account_map()
    for row in accounts:
        key = row["account"].casefold()
        entry = mapping.get(key) or {}
        row.update(saved=key in saved, selected=key in selected,
                   column=entry.get("column") or None, column_source=entry.get("source"))
    return {"ok": True, **base, "accounts": accounts, "count": len(accounts), "text": text}


def save_accounts(text) -> dict:
    """웹 조종판에서 고친 메모장 내용을 accounts.txt 에 저장한다(줄바꿈은 윈도우 메모장 호환 CRLF)."""
    if not isinstance(text, str):
        return {"ok": False, "error": "메모장 내용이 올바르지 않습니다."}
    if len(text.encode("utf-8")) > ACCOUNTS_MAX_BYTES:
        return {"ok": False, "error": f"메모장 내용이 너무 깁니다({ACCOUNTS_MAX_BYTES // 1000}KB 이하로 줄여 주세요)."}
    p = accounts_path()
    backup = backup_at = None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    try:
        if p.is_file() and p.read_text(encoding="utf-8-sig", errors="replace") != text:
            backup_path = p.with_name(p.name + ".bak")
            shutil.copyfile(p, backup_path)
            backup, backup_at = backup_path.name, now_text()
    except OSError:
        pass
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\r\n") as f:
            f.write(text)
    except Exception as exc:
        return {"ok": False, "error": f"메모장에 저장하지 못했습니다({type(exc).__name__})."}
    res = read_accounts()
    res.update({"ok": True, "saved": True, "saved_at": now_text(),
                "backup": backup, "backup_at": backup_at})
    add_line(f"[메모장] 로그인 아이디 {res.get('count', 0)}개를 저장했습니다 · {p.name}")
    return res


def normalize_login_id(login_id) -> str:
    """고른 로그인 아이디를 정리한다(줄바꿈·제어문자 제거, 120자 제한)."""
    text = "".join(ch for ch in str(login_id or "") if ch.isprintable()).strip()
    return text[:120]


def _account_line_map(text: str) -> list:
    """메모장 줄 → [{'index': 줄번호, 'label', 'account'}] (주석·빈 줄 제외).

    parse_accounts 와 달리 중복을 합치지 않는다 — 수정·삭제할 줄을 정확히 찾기 위해서다.
    """
    out = []
    for index, raw in enumerate(str(text or "").splitlines()):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        label, account = "", line
        if "|" in line:
            left, right = line.split("|", 1)
            label, account = left.strip(), right.strip()
        if account:
            out.append({"index": index, "label": label, "account": account})
    return out


def _validate_account(label, account) -> tuple:
    """추가·수정 입력 정리 → ({"label", "account"}, 오류문자열)."""
    account = normalize_login_id(account)
    label = "".join(ch for ch in str(label or "") if ch.isprintable()).strip()[:40]
    if not account:
        return None, "카카오 아이디를 입력해 주세요."
    if "|" in account:
        return None, "아이디에는 '|' 를 쓸 수 없습니다."
    return {"label": label, "account": account}, None


def _account_write(lines: list, action: str, **extra) -> dict:
    """줄 목록을 메모장에 저장하고 화면이 쓸 결과를 돌려준다."""
    text = "\n".join(lines).rstrip("\n")
    out = save_accounts(text + "\n" if text else "")
    out.update({"action": action, **extra})
    return out


def add_account(label, account) -> dict:
    """아이디 하나 추가 → accounts.txt 저장."""
    data, err = _validate_account(label, account)
    if err:
        return {"ok": False, "error": err}
    res = read_accounts()
    if not res.get("ok"):
        return res
    known = {a["account"].lower() for a in res.get("accounts") or []}
    if data["account"].lower() in known:
        return {"ok": False, "error": "이미 목록에 있는 아이디입니다. 그 항목을 [수정]해 주세요."}
    lines = (res.get("text") or "").splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    lines.append(f"{data['label']} | {data['account']}" if data["label"] else data["account"])
    return _account_write(lines, "add", account=data["account"])


def update_account(original, label, account) -> dict:
    """기존 아이디 항목 하나를 고친다(줄 순서·다른 줄·주석은 그대로)."""
    original = normalize_login_id(original)
    if not original:
        return {"ok": False, "error": "수정할 아이디를 고르지 않았습니다."}
    data, err = _validate_account(label, account)
    if err:
        return {"ok": False, "error": err}
    res = read_accounts()
    if not res.get("ok"):
        return res
    text = res.get("text") or ""
    rows = _account_line_map(text)
    target = next((r for r in rows if r["account"].lower() == original.lower()), None)
    if target is None:
        return {"ok": False, "error": "목록에서 그 아이디를 찾지 못했습니다. [↻ 메모장 불러오기]로 새로 읽은 뒤 다시 시도해 주세요."}
    if data["account"].lower() != original.lower() and any(
            r["account"].lower() == data["account"].lower() for r in rows):
        return {"ok": False, "error": "바꾸려는 아이디가 이미 목록에 있습니다."}
    lines = text.splitlines()
    if not (0 <= target["index"] < len(lines)):
        return {"ok": False, "error": "메모장 줄을 읽지 못했습니다. [↻ 메모장 불러오기]로 다시 시도해 주세요."}
    lines[target["index"]] = f"{data['label']} | {data['account']}" if data["label"] else data["account"]
    return _account_write(lines, "update", account=data["account"], original=target["account"])


def delete_account(account) -> dict:
    """아이디 항목 하나를 목록에서 지운다(카카오 계정 자체는 건드리지 않는다)."""
    account = normalize_login_id(account)
    if not account:
        return {"ok": False, "error": "지울 아이디를 고르지 않았습니다."}
    res = read_accounts()
    if not res.get("ok"):
        return res
    text = res.get("text") or ""
    rows = _account_line_map(text)
    target = next((r for r in rows if r["account"].lower() == account.lower()), None)
    if target is None:
        return {"ok": False, "error": "목록에서 그 아이디를 찾지 못했습니다. [↻ 메모장 불러오기]로 새로 읽은 뒤 다시 시도해 주세요."}
    lines = text.splitlines()
    if 0 <= target["index"] < len(lines):
        del lines[target["index"]]
    return _account_write(lines, "delete", account=target["account"])


def log_payload(since: int = 0) -> dict:
    with STATE["lock"]:
        lines = list(STATE["console"])
        job = STATE["job"]
        running = bool(job and job.get("thread") and job["thread"].is_alive()) \
            or STATE["phase"] == "running"
        payload = {
            "lines": lines[max(0, int(since)):],
            "total": len(lines),
            "running": running,
            "phase": STATE["phase"],
            "started_at": STATE["started_at"],
            "finished_at": STATE["finished_at"],
            "summary": STATE["summary"],
        }
    return payload


# ---------------------------------------------------------------------------
# 1. 노션 설정 · 상태
# ---------------------------------------------------------------------------
def secret_path() -> Path:
    return Path(main.NOTION_SECRET_FILE)


def read_secret() -> dict:
    """notion_secret.json 을 그대로 읽는다(토큰은 화면으로 내보내지 않는다)."""
    p = secret_path()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def save_column(column: str) -> dict:
    """담당자 열 이름만 notion_secret.json 에 저장한다(토큰·DB ID 는 그대로 둔다).

    실행할 때 고른 열을 기억해 두는 데도 쓴다(다음에 열면 그 열이 기본값).
    """
    column = (column or "").strip()
    if not column:
        return {"ok": False, "error": "열 이름이 비어 있습니다."}
    p = secret_path()
    if not p.is_file():
        return {"ok": False, "error": "notion_secret.json 이 없습니다. PC에서 python main.py --setup-notion 으로 먼저 설정해 주세요."}
    data = read_secret()
    if not data:
        return {"ok": False, "error": "notion_secret.json 을 읽지 못했습니다(형식 확인)."}
    if str(data.get("column") or "").strip() == column:
        return {"ok": True, "column": column, "unchanged": True}
    data["column"] = column
    try:
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        return {"ok": False, "error": f"저장 실패({type(exc).__name__})"}
    add_line(f"[설정] 참가자 열을 '{column}' 로 저장했습니다.")
    return {"ok": True, "column": column}


def remember_column(column: str | None) -> None:
    """실행·미리보기에 쓴 열을 파일에 기억해 둔다(다음 실행의 기본값 = 직전에 고른 열)."""
    column = (column or "").strip()
    if column:
        save_column(column)


# ---------------------------------------------------------------------------
# 1-B. 카카오 닉네임 → 노션 담당자 열 자동 선택
#   로그인한 계정의 닉네임(예: 이신엽·오정원)과 비슷한 담당자 열(메인.엽·서브.오)을 찾아
#   이번에 기록할 열을 자동으로 고른다.
#   · 같은 계정을 쓰는 동안에는 사용자가 직접 고른 열을 덮어쓰지 않는다(_auto_column 기록).
#   · 열 목록을 새로 읽었을 때는 '지정한 열이 사라졌거나 아직 자동 선택값 그대로'일 때만 다시 맞춘다.
# ---------------------------------------------------------------------------
AUTO_COLUMN_KEY = "_auto_column"   # notion_secret.json 에 남기는 자동 선택 기록(토큰·DB ID 와 별개)


def _login_account(login: dict | None) -> dict:
    """로그인 상태 dict → 계정 정보 dict(없으면 빈 dict)."""
    account = (login or {}).get("account") if isinstance(login, dict) else None
    return account if isinstance(account, dict) else {}


def _login_nickname(login: dict | None) -> str:
    return str(_login_account(login).get("nickname") or "").strip()


def account_signature(login: dict | None) -> str | None:
    """로그인 계정을 구분하는 짧은 지문 — 닉네임 + (가린) 계정 ID 끝 4자리.

    닉네임이 같은 두 계정도 ID 끝 4자리로 구분된다(비밀번호·토큰은 들어가지 않는다).
    """
    account = _login_account(login)
    nick = str(account.get("nickname") or "").strip()
    key = str(account.get("masked_key") or "").strip()
    if not nick and not key:
        return None
    return f"{nick}|{key}"


def auto_column_record() -> dict:
    """notion_secret.json 에 남은 마지막 자동 선택 기록(없으면 빈 dict)."""
    rec = read_secret().get(AUTO_COLUMN_KEY)
    return dict(rec) if isinstance(rec, dict) else {}


def _write_auto_column(record: dict | None) -> bool:
    """자동 선택 기록만 갱신한다(토큰·DB ID·column 등 다른 값은 그대로)."""
    with _AUTO_LOCK:
        data = read_secret()
        if not data:
            return False
        if record:
            data[AUTO_COLUMN_KEY] = dict(record)
        else:
            data.pop(AUTO_COLUMN_KEY, None)
        return _write_secret(data) is None


def mark_manual_column(column: str) -> None:
    """사용자가 화면에서 직접 고른 열을 기록한다 — 같은 계정에서는 자동 선택이 덮어쓰지 않는다."""
    column = (column or "").strip()
    if not column:
        return
    with STATE["lock"]:
        login = STATE.get("login")
    record = {"account": account_signature(login) or "", "nickname": _login_nickname(login),
              "column": column, "auto": False,
              "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    if _write_auto_column(record):
        with STATE["lock"]:
            STATE["auto_column"] = record


def _auto_column_info(current_column: str | None, login: dict | None) -> dict:
    """화면에 보여 줄 자동 선택 상태 — 지금 담당자 열이 자동으로 고른 값인지(active).

    active=true 면 화면이 열 이름 옆에 '(자동 선택됨)'을 붙이고, 툴팁으로 계정·이유를 보여 준다.
    """
    rec = auto_column_record()
    if not rec:
        return {"column": None, "nickname": None, "score": None, "auto": False,
                "active": False, "note": None}
    sig = account_signature(login)
    col = rec.get("column") or None
    active = bool(rec.get("auto") and col and current_column and col == str(current_column).strip()
                  and (sig is None or not rec.get("account") or rec.get("account") == sig))
    return {"column": col, "nickname": rec.get("nickname") or None, "score": rec.get("score"),
            "auto": bool(rec.get("auto")), "active": active,
            "note": rec.get("reason") if not rec.get("auto") else None}


def apply_auto_column(login=None, columns=None, trigger: str = "login") -> dict | None:
    """지금 로그인한 카카오 계정의 닉네임과 비슷한 담당자 열을 골라 저장한다.

    trigger="login"   로그인을 새로 확인했을 때 — 같은 계정이 이미 기록에 있으면 아무것도 하지 않는다
                      (그 사이 손으로 고른 열을 덮어쓰지 않기 위해서다).
    trigger="columns" 담당자 열 목록을 새로 읽었을 때 — 저장된 열이 새 목록에 없거나,
                      지금 열이 '자동으로 고른 값 그대로'일 때만 다시 맞춘다(손으로 고른 열은 유지).

    돌려주는 값: {"ok", "column", "nickname", "score", "changed", "skipped"} ·
                 로그인 전이거나 노션 설정이 없으면 None.
    """
    with STATE["lock"]:
        login = login if isinstance(login, dict) else STATE.get("login")
    if not isinstance(login, dict) or login.get("state") != "ok":
        return None
    cfg = main.load_notion_config()
    if not cfg:
        return None

    nick = _login_nickname(login)
    sig = account_signature(login)
    current = str(cfg.get("column") or "").strip()
    if columns is None:
        cols = [str(c).strip() for c in (STATE.get("columns") or []) if str(c).strip()]
        if not cols:
            cols = [str(c).strip() for c in (cfg.get("columns") or []) if str(c).strip()]
        if not cols:
            cols = [c for c in (notion_columns() or []) if c]
    else:
        cols = [str(c).strip() for c in columns if str(c).strip()]

    def done(**kw) -> dict:
        out = {"ok": True, "column": current, "nickname": nick, "score": 0,
               "changed": False, "skipped": None}
        out.update(kw)
        with STATE["lock"]:
            STATE["auto_column"] = {**out, "account": sig, "trigger": trigger}
        return out

    rec = auto_column_record()
    if trigger == "login":
        if rec.get("account") and rec.get("account") == sig:
            return done(skipped="같은 계정 — 열을 다시 맞추지 않습니다(손으로 고른 열 보호)",
                        column=current or (rec.get("column") or None))
    else:
        still_auto = bool(rec.get("auto")) and str(rec.get("column") or "") == current
        if current and current in cols and not still_auto:
            return done(skipped="저장된 열을 그대로 둡니다(직접 고른 열)")
    if not nick:
        return done(skipped="카카오 계정 닉네임을 읽지 못해 저장된 열을 그대로 씁니다")
    if not cols:
        return done(skipped="담당자 열 목록을 읽지 못해 저장된 열을 그대로 씁니다")

    detail = main.match_notion_column_detail(nick, cols, account_id=sig)
    column = detail.get("column")
    login_id = main.session_account()
    if login_id and column and (detail.get("score") or 0) > 0:
        learn_account_column(login_id, column, nick, "nickname")
    if not column:
        add_line(f"[자동 선택] 카카오 계정 '{nick}' — {detail.get('reason') or '맞는 담당자 열 없음'}"
                 + (f" 저장된 열 '{current}'을(를) 그대로 씁니다." if current else ""))
        _write_auto_column({"account": sig or "", "nickname": nick, "column": None,
                            "auto": False, "score": 0, "reason": detail.get("reason"),
                            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        return done(skipped=detail.get("reason") or "맞는 담당자 열 없음")

    changed = column != current
    if changed:
        if not save_column(column):
            return done(skipped="열을 저장하지 못했습니다(notion_secret.json 확인)")
        add_line(f"[자동 선택] 카카오 계정 '{nick}' → 담당자 열 '{column}' 로 바꿨습니다"
                 f"(점수 {detail.get('score')} · {detail.get('reason')}).")
    record = {"account": sig or "", "nickname": nick, "column": column, "auto": True,
              "score": detail.get("score"),
              "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    if not _write_auto_column(record):
        add_line("[안내] 자동 선택 결과를 notion_secret.json 에 기록하지 못했습니다(다음에 다시 맞춥니다).")
    return done(column=column, score=detail.get("score"), changed=changed)


def _public_databases(entries, current_id: str = "") -> list:
    """저장해 둔 DB 목록 → 화면에 보낼 모양(토큰 없음)."""
    out = []
    current = main.normalize_notion_db_id(current_id)
    for db in entries or []:
        if not isinstance(db, dict):
            continue
        db_id = main.normalize_notion_db_id(db.get("id"))
        if not db_id:
            continue
        cols = [str(c).strip() for c in (db.get("columns") or []) if str(c).strip()]
        out.append({"id": db_id, "title": str(db.get("title") or "(제목 없는 DB)"),
                    "columns": len(cols), "current": db_id == current})
    return out


def _write_secret(data: dict) -> str | None:
    """notion_secret.json 저장(토큰이 든 파일이라 권한 600). 실패 사유를 돌려준다."""
    p = secret_path()
    try:
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except Exception:
            pass
    except Exception as exc:
        return f"저장 실패({type(exc).__name__})"
    return None


def save_notion_settings(token: str, db_id: str = "", column: str = "") -> dict:
    """⚙ 설정 변경(접힘 메뉴): 토큰만 넣어도 되고 DB ID 는 비워 둬도 된다.

    DB ID 가 비어 있으면 토큰으로 연결된 노션 DB 를 자동으로 찾아(POST /v1/search)
    담당자 열이 있는 DB 를 골라 저장한다(1개면 그 DB, 여러 개면 가장 맞는 DB를 기본으로).
    DB ID 는 페이지/DB 전체 URL·하이픈 없는 32자로 붙여넣어도 ID 만 뽑아 저장한다.
    토큰은 화면·로그로 돌려주지 않는다.
    """
    token = (token or "").strip()
    raw_db = (db_id or "").strip()
    db_id = main.normalize_notion_db_id(raw_db)
    if not token:
        return {"ok": False, "error": "노션 API 토큰을 넣어 주세요. (DB ID 는 비워 두면 자동으로 찾습니다)"}
    old = read_secret()
    old_token = str(old.get("token") or "").strip()
    old_db = main.normalize_notion_db_id(old.get("db_id"))
    col = (column or "").strip() or str(old.get("column") or main.NOTION_DEFAULT_COLUMN).strip()
    databases = [d for d in (old.get("_databases") or []) if isinstance(d, dict) and d.get("id")]
    note = ""
    found_now = []
    if not db_id:
        # 토큰만으로 연결된 DB 를 찾는다
        add_line("[설정] DB ID 없이 진행 — 토큰으로 연결된 노션 DB 를 찾습니다…")
        found_now = main.notion_discover_databases(token) or []
        if found_now:
            databases = found_now
        usable = [d for d in databases if d.get("columns")]
        pick = main.pick_notion_database(databases, prefer_id=old_db)
        if pick:
            db_id = pick["id"]
            note = f"DB ID 없이 저장 — 토큰으로 연결된 DB에서 '{pick.get('title')}'를 골랐습니다."
            if len(usable) > 1:
                note += (f" 연결된 DB가 {len(usable)}개라 가장 맞는 DB를 기본으로 골랐습니다"
                         " — 다른 DB로 바꾸려면 ⚙ 설정 변경의 [DB]에서 고르세요.")
        elif old_db:
            db_id = old_db
            note = "노션에서 DB를 자동으로 찾지 못해 저장된 DB ID로 저장했습니다."
        else:
            # DB 를 못 찾아도 토큰은 저장해 둔다 — 노션에서 DB에 통합을 추가한 뒤 [↻ DB 목록]으로 이어갈 수 있게
            data = dict(old)
            data.update({"enabled": True, "token": token, "db_id": "", "column": col})
            data.pop("_단계", None)
            write_err = _write_secret(data)
            if write_err:
                return {"ok": False, "error": write_err}
            STATE["columns"] = []
            STATE["columns_error"] = ("노션에서 이 API 연결(Integration)을 DB 페이지에 추가했는지 확인해 주세요."
                                      " 토큰은 저장해 두었으니, DB에 연결한 뒤 [↻ DB 목록]을 누르면 이어집니다.")
            add_line(f"[경고] {STATE['columns_error']}")
            return {"ok": False, "token_saved": True, "error": STATE["columns_error"],
                    "columns": [], "columns_error": STATE["columns_error"]}

    changed = not (token == old_token and db_id == old_db)
    cols = main.notion_list_columns(db_id, token) or []
    if cols:
        if col not in cols:
            col = cols[0]
    elif changed:
        note = (note + " " if note else "") + "저장은 했지만 노션에서 열 목록을 확인하지 못했습니다(토큰·DB 연결 권한 확인)."
        # 직접 넣은 DB에서 못 읽었어도, 연결된 다른 DB가 있으면 알려 준다
        other = [d for d in databases if d.get("columns") and d.get("id") != db_id]
        if not other and not found_now:
            other = [d for d in (main.notion_discover_databases(token) or [])
                     if d.get("columns") and d.get("id") != db_id]
        if other:
            names = ", ".join(f"'{d.get('title')}'" for d in other[:3])
            note += f" 이 토큰으로 열을 읽을 수 있는 DB가 있습니다: {names}."
            databases = databases or other
    data = dict(old)
    data.update({"enabled": True, "token": token, "db_id": db_id, "column": col})
    data.pop("_단계", None)
    if databases:
        data["_databases"] = [{"id": d.get("id"), "title": d.get("title"), "columns": list(d.get("columns") or [])}
                              for d in databases]
    if cols:
        data["_columns"] = list(cols)
    elif changed:
        data.pop("_columns", None)   # 다른 DB·토큰인데 못 읽었으면 이전 DB 의 열 목록은 버린다
    err = _write_secret(data)
    if err:
        return {"ok": False, "error": err}
    # 저장 직후 화면이 바로 새 열 목록을 쓰도록 캐시를 맞춘다(토큰/DB 가 바뀌었는데 못 읽었으면 비운다).
    if cols:
        STATE["columns"] = list(cols)
        STATE["columns_error"] = None
    else:
        STATE["columns"] = [] if changed else \
            [str(c).strip() for c in (data.get("_columns") or []) if str(c).strip()]
        STATE["columns_error"] = main.notion_last_error() or \
            "노션에서 열 목록을 읽지 못했습니다(토큰·DB ID·DB 연결 권한 확인)."
    add_line(f"[설정] 노션 설정을 저장했습니다. (담당자 열: {col}) — 다음부터 이 설정을 그대로 씁니다.")
    if cols:
        add_line(f"[설정] 노션에서 담당자 열 {len(cols)}개를 읽었습니다: {', '.join(cols)}")
    elif STATE["columns_error"]:
        add_line(f"[경고] {STATE['columns_error']}")
    if raw_db and raw_db != db_id:
        add_line(f"[설정] 붙여넣은 주소에서 DB ID 만 추출했습니다: {db_id}")
    if cols:
        auto = apply_auto_column(columns=cols, trigger="columns")
        if auto and auto.get("changed") and auto.get("column"):
            col = auto["column"]
    return {"ok": True, "column": col, "columns": list(STATE["columns"] or []),
            "columns_error": STATE["columns_error"],
            "databases": _public_databases(data.get("_databases"), db_id),
            "normalized_db": db_id if raw_db and raw_db != db_id else None,
            "note": note}


def switch_notion_db(db_id: str) -> dict:
    """[DB] 선택 변경: 저장된 토큰으로 그 DB 의 담당자 열을 다시 읽어 설정을 바꾼다."""
    data = read_secret()
    token = str(data.get("token") or "").strip()
    if not token:
        return {"ok": False, "error": "저장된 노션 토큰이 없습니다. ⚙ 설정 변경에서 토큰을 먼저 저장해 주세요."}
    new_id = main.normalize_notion_db_id(db_id)
    if not new_id:
        return {"ok": False, "error": "DB ID 를 확인해 주세요."}
    cols = main.notion_list_columns(new_id, token) or []
    err = None if cols else (main.notion_last_error() or "노션에서 열 목록을 읽지 못했습니다.")
    col = str(data.get("column") or main.NOTION_DEFAULT_COLUMN).strip()
    if cols and col not in cols:
        col = cols[0]
    data.update({"db_id": new_id, "column": col, "enabled": True})
    data.pop("_단계", None)
    if cols:
        data["_columns"] = list(cols)
    else:
        data.pop("_columns", None)
    write_err = _write_secret(data)
    if write_err:
        return {"ok": False, "error": write_err}
    STATE["columns"] = list(cols)
    STATE["columns_error"] = err
    title = next((str(d.get("title")) for d in (data.get("_databases") or [])
                  if main.normalize_notion_db_id((d or {}).get("id")) == new_id), "")
    add_line(f"[설정] 노션 DB 를 바꿨습니다: {title or new_id[-6:]} · 담당자 열 {len(cols)}개")
    if cols:
        auto = apply_auto_column(columns=cols, trigger="columns")
        if auto and auto.get("changed") and auto.get("column"):
            col = auto["column"]
    return {"ok": True, "db_id": new_id, "column": col, "columns": list(cols),
            "columns_error": err, "databases": _public_databases(data.get("_databases"), new_id)}


def refresh_databases() -> dict:
    """[↻ DB 목록]: 저장된 토큰으로 연결된 노션 DB 목록을 다시 읽는다(DB ID 가 비어 있으면 자동 선택)."""
    data = read_secret()
    token = str(data.get("token") or "").strip()
    if not token:
        return {"ok": False, "error": "저장된 노션 토큰이 없습니다. ⚙ 설정 변경에서 토큰을 먼저 저장해 주세요."}
    found = main.notion_discover_databases(token)
    if found is None:
        err = main.notion_last_search_error() or "노션 DB 목록을 읽지 못했습니다(토큰 확인)."
        return {"ok": False, "error": err, "databases": _public_databases(data.get("_databases"),
                                                                          data.get("db_id"))}
    if found:
        data["_databases"] = [{"id": d["id"], "title": d.get("title"), "columns": list(d.get("columns") or [])}
                              for d in found]
    cur = main.normalize_notion_db_id(data.get("db_id"))
    pick = main.pick_notion_database(found, prefer_id=cur) if found else None
    note = ""
    if pick and not cur:
        # DB ID 가 비어 있던 설정 — 찾은 DB 중 기본 DB 로 바로 이어 준다
        data.update({"db_id": pick["id"], "enabled": True})
        cur = pick["id"]
        cols = list(pick.get("columns") or [])
        col = str(data.get("column") or main.NOTION_DEFAULT_COLUMN).strip()
        data["column"] = col if col in cols else (cols[0] if cols else col)
        if cols:
            data["_columns"] = cols
        note = f"DB ID 없이 '{pick.get('title')}' DB 를 골라 저장했습니다."
    write_err = _write_secret(data)
    if write_err:
        return {"ok": False, "error": write_err}
    databases = _public_databases(data.get("_databases"), cur)
    if not found:
        return {"ok": False, "databases": databases,
                "error": "이 API 연결(Integration)이 추가된 DB 를 찾지 못했습니다. "
                         "노션 DB 화면 ⋯ → 연결 에서 통합을 추가했는지 확인해 주세요."}
    if cur:
        cols = [str(c).strip() for c in (data.get("_columns") or []) if str(c).strip()]
        if cols:
            STATE["columns"] = cols
            STATE["columns_error"] = None
    add_line(f"[설정] 노션 DB 목록 새로고침 — {len(databases)}개" + (f" · {note}" if note else ""))
    column = data.get("column")
    if cur and STATE.get("columns"):
        auto = apply_auto_column(columns=STATE["columns"], trigger="columns")
        if auto and auto.get("changed") and auto.get("column"):
            column = auto["column"]
    return {"ok": True, "databases": databases, "count": len(databases), "note": note,
            "columns": list(STATE["columns"] or []), "column": column,
            "columns_error": STATE.get("columns_error")}


def disable_notion() -> dict:
    """노션 기록을 끈다(파일은 지우지 않고 enabled=false — 토큰·DB ID 는 남겨 둔다)."""
    data = read_secret()
    if not data:
        return {"ok": False, "error": "저장된 노션 설정이 없습니다."}
    data["enabled"] = False
    p = secret_path()
    try:
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        return {"ok": False, "error": f"저장 실패({type(exc).__name__})"}
    add_line("[설정] 노션 기록을 껐습니다(CSV 저장은 그대로). 다시 켜려면 ⚙ 설정 변경에서 저장하세요.")
    return {"ok": True}


def notion_columns(force: bool = False) -> list:
    """노션 DB 스키마에서 참가자 열 후보를 읽는다(한 번 읽어 캐시).

    실시간 읽기가 실패하면 notion_secret.json 에 저장해 둔 `_columns` 로 폴백한다.
    이때는 STATE["columns_error"] 에 사유를 남겨 화면이 '열 목록을 못 읽었음'을 보여 준다.
    """
    if STATE["columns"] and not force:
        return list(STATE["columns"])
    cfg = main.load_notion_config()
    if not cfg:
        STATE["columns"] = []
        STATE["columns_error"] = None
        return []
    cols = main.notion_list_columns(cfg["db_id"], cfg["token"])
    if cols:
        STATE["columns"] = list(cols)
        STATE["columns_error"] = None
        return list(cols)
    reason = main.notion_last_error() or "노션에서 열 목록을 읽지 못했습니다(토큰·DB ID·DB 연결 권한 확인)."
    cached = [str(c).strip() for c in (cfg.get("columns") or []) if str(c).strip()]
    if cached:
        STATE["columns"] = list(cached)
        STATE["columns_error"] = f"{reason} 저장해 둔 열 {len(cached)}개로 표시 중입니다."
        return list(cached)
    STATE["columns"] = []
    STATE["columns_error"] = reason
    return []


def reload_columns() -> dict:
    """[↻ 새로고침]: 노션에서 담당자 열 목록을 지금 다시 읽어 온다(캐시 무시)."""
    cols = notion_columns(force=True)
    err = STATE.get("columns_error")
    add_line(f"[설정] 담당자 열 새로고침 — {len(cols)}개" + (f" ({err})" if err else ""))
    if cols:
        apply_auto_column(columns=cols, trigger="columns")   # 열 이름이 바뀌었으면 다시 맞춘다
    return {"ok": not err, "columns": list(cols),
            "column": (main.load_notion_config() or {}).get("column"),
            "error": err}


def check_login() -> dict:
    """로그인 상태 + 지금 로그인된 계정 닉네임을 읽어 화면 상태에 넣는다(닉네임으로 담당자 열 자동 선택)."""
    state = main.login_state()
    with STATE["lock"]:
        STATE["login"] = state
        STATE["login_checked_at"] = now_text()
    if state.get("state") == "ok" and not STATE["batch"]["running"]:
        apply_auto_column(login=state, trigger="login")
    return state


def logout_kakao() -> dict:
    """카카오 로그아웃: 저장된 세션(쿠키 백업 + 브라우저 프로필)을 지운다.

    다음에 [🔑 로그인]으로 다른 계정에도 로그인할 수 있다.
    신청이 도는 중에는 세션이 필요하므로 거부한다.
    """
    if job_running():
        return {"ok": False, "error": "자동 신청이 도는 중입니다. [중단]으로 멈춘 뒤에 로그아웃해 주세요."}
    proc = STATE.get("proc")
    if proc is not None and proc.poll() is None:
        return {"ok": False, "error": "로그인 창이 열려 있습니다. 그 창을 닫은 뒤에 다시 눌러 주세요."}
    res = main.logout(quiet=True)
    state = {"state": "none",
             "detail": "로그아웃됨 — [🔑 로그인]으로 다시 로그인해 주세요."}
    with STATE["lock"]:
        STATE["login"] = state
        STATE["login_checked_at"] = now_text()
    if res.get("ok"):
        add_line(f"[로그아웃] 저장된 카카오 세션을 지웠습니다(쿠키 {res.get('cookies', 0)}개)"
                 + (f" · 지운 항목: {', '.join(res.get('removed') or [])}" if res.get("removed") else ""))
    else:
        add_line(f"[로그아웃] 일부 실패 — {res.get('detail')}")
    return {"ok": bool(res.get("ok")), "state": state, **{k: res.get(k) for k in ("removed", "failed", "cookies")},
            "error": None if res.get("ok") else res.get("detail")}


def sort_participation(columns: list) -> list:
    def sort_key(column):
        pct = column.get("pct")
        return pct is None, pct if pct is not None else 0, column["name"]

    return sorted(columns, key=sort_key)


def notion_stats(refresh: bool = False) -> dict:
    """📊 계정별 참여율 — 노션 계정 열별 체크율(%)만 돌려준다(30초 캐시, 실패는 캐시 안 함)."""
    cfg = main.load_notion_config()
    if not cfg:
        return {"ok": False, "error": "노션 설정이 없습니다 — ⚙ 설정 변경에서 먼저 저장해 주세요."}
    try:
        res = main.notion_participation_cached(cfg, max_age=0 if refresh else None)
    except Exception as exc:
        res = {"ok": False, "error": f"노션 조회 실패: {type(exc).__name__}: {str(exc)[:120]}"}
    if res.get("ok"):
        res = {**res, "columns": sort_participation(res.get("columns") or [])}
        add_line(f"[참여율] {main.stats_line(res)}")
    else:
        add_line(f"[참여율] {res.get('error')}")
    return res


def _accounts_with_stats(rows: list, stats: dict) -> list:
    by_column = {column["name"]: column for column in stats.get("columns", [])}
    mapping = main.load_account_map()
    accounts = []
    for row in rows:
        entry = mapping.get(row["account"].casefold(), {})
        column = entry.get("column")
        counts = by_column.get(column, {})
        accounts.append({**row, "column": column, "column_source": entry.get("source"),
                         **{name: counts.get(name) for name in ("pct", "checked", "total")}})
    return accounts


def _known_account_columns(stats: dict) -> list[str]:
    cfg = main.load_notion_config() or {}
    return list(dict.fromkeys(value for value in [
        *[column["name"] for column in stats.get("columns", [])],
        *(STATE.get("columns") or cfg.get("columns") or []),
    ] if value))


def accounts_overview(refresh: bool = False) -> dict:
    rows = read_accounts()
    stats = notion_stats(refresh)
    return {"ok": rows["ok"], "accounts": _accounts_with_stats(rows["accounts"], stats),
            "columns": _known_account_columns(stats), "stats": stats}


def _cached_account_stats() -> dict:
    cfg = main.load_notion_config()
    if not cfg:
        return {}
    cache = main.NOTION_STATS_CACHE
    if cache.get("key") == main._notion_stats_cache_key(cfg):
        return cache.get("value") or {}
    return {}


def save_account_column(account, column) -> dict:
    account = normalize_login_id(account)
    if not account or not isinstance(column, str):
        return {"ok": False, "error": "아이디와 담당자 열을 확인해 주세요."}
    column = column.strip()
    try:
        main.save_account_column(account, column)
    except OSError:
        return {"ok": False, "error": "계정과 담당자 열 연결을 저장하지 못했습니다."}
    result = {"ok": True, "mapping": main.load_account_map(), "account": account, "column": column}
    if column and column not in _known_account_columns(_cached_account_stats()):
        result["warning"] = "현재 담당자 열 목록에 없는 이름을 저장했습니다."
    return result


def learn_account_column(account, column, nickname, source) -> None:
    try:
        main.save_account_column(account, column, nickname=nickname, source=source)
    except OSError:
        add_line("[노션] 계정과 담당자 열 연결을 저장하지 못했습니다.")


# ---------------------------------------------------------------------------
# 3-A2. 자동 로그인 — 한 번 누르면 아이디·비밀번호로 로그인하고 세션을 저장한다
#   · 비밀번호는 화면·로그·응답 어디에도 남기지 않고 main.run_auto_login 으로만 넘긴다.
#   · 저장은 사용자가 체크했을 때만(Windows DPAPI · credentials.dat · 이 PC에만).
# ---------------------------------------------------------------------------
def login_branch(login_id) -> dict:
    login_id = normalize_login_id(login_id)
    saved = bool(login_id and main.load_credentials(login_id))
    if not login_id:
        mode, detail = "pick", "로그인할 아이디를 골라 주세요."
    elif saved:
        mode, detail = "auto", "이 PC에 저장된 암호로 바로 로그인합니다."
    else:
        mode, detail = "password", "저장된 암호가 없습니다 — 비밀번호를 입력해 주세요."
    return {"ok": True, "login_id": login_id, "mode": mode, "saved": saved, "detail": detail}


def _auto_blocked(action: str = "자동 로그인") -> str | None:
    if job_running():
        return f"자동 신청이 도는 중입니다. 끝난 뒤에 {action}해 주세요."
    with WISH["lock"]:
        if WISH.get("phase") == "running":
            return f"위시 정리가 도는 중입니다. 끝난 뒤에 {action}해 주세요."
    proc = STATE.get("proc")
    if proc is not None and proc.poll() is None:
        return "로그인 창이 이미 열려 있습니다. 그 창을 닫은 뒤에 다시 눌러 주세요."
    if (STATE.get("auto") or {}).get("thread") and STATE["auto"]["thread"].is_alive():
        return "자동 로그인이 이미 도는 중입니다. 끝날 때까지 기다려 주세요."
    return None


def start_auto_login(login_id: str = "", password: str = "", save: bool = False) -> dict:
    """웹 [🔑 로그인] — 백그라운드 스레드로 main.run_auto_login 을 돌린다.

    반환값에는 비밀번호를 담지 않는다. 화면은 로그(/api/log)로 진행 상황을 본다.
    """
    blocked = _auto_blocked()
    if blocked:
        return {"ok": False, "error": blocked}
    login_id = normalize_login_id(login_id)
    if not login_id:
        saved_ids = [a["account"] for a in (read_accounts().get("accounts") or [])]
        if len(saved_ids) == 1:
            login_id = saved_ids[0]
        else:
            return {"ok": False, "error": "아이디를 골라 주세요(accounts.txt 에 아이디가 여러 개 있습니다)."}
    password = str(password or "")
    if not password and not main.load_credentials(login_id):
        return {"ok": False, "error": "비밀번호를 입력해 주세요(이 아이디로 저장된 암호가 없습니다)."}
    save = bool(save)
    with STATE["lock"]:
        STATE["auto"] = {"thread": None, "started_at": now_text(), "login_id": login_id}
    add_line(f"[자동 로그인] {login_id} 로 로그인을 시작합니다" + (" · 성공하면 이 PC에만 암호 저장" if save else ""))

    def run():
        secret = password
        if not secret:
            secret = (main.load_credentials(login_id) or {}).get("password", "")
        writer = LineWriter(lambda line: add_line(line.replace(secret, "●●●●") if secret else line))
        rc = -1
        old_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO("")      # 웹에서는 getpass 로 묻지 않는다
            with contextlib.redirect_stdout(writer):
                rc = main.run_auto_login(login_id=login_id, password=secret or None, save=save)
        except Exception as exc:
            add_line(f"[자동 로그인] 오류: {type(exc).__name__}")
        finally:
            sys.stdin = old_stdin
            writer.flush()
            state = check_login()
            with STATE["lock"]:
                if isinstance(STATE.get("auto"), dict):
                    STATE["auto"]["thread"] = None
            add_line(f"[자동 로그인] 끝(코드 {rc}) · 로그인 상태: {state.get('state')} ({state.get('detail')})")

    thread = threading.Thread(target=run, daemon=True, name="auto-login")
    with STATE["lock"]:
        STATE["auto"]["thread"] = thread
    thread.start()
    return {"ok": True, "login_id": login_id, "save": save}


def save_saved_password(login_id: str, password: str) -> dict:
    login_id = normalize_login_id(login_id)
    if not login_id or not isinstance(password, str) or not password:
        return {"ok": False, "error": "아이디와 비밀번호를 입력해 주세요."}
    try:
        result = main.save_credentials(login_id, password)
    except Exception:
        result = {"ok": False}
    if result.get("ok"):
        return {"ok": True, "count": result.get("count", 0), "masked": main._mask_login_id(login_id)}
    error = ("이 PC(Windows)에서만 DPAPI로 암호를 저장할 수 있습니다."
             if not main.dpapi_available() else "암호를 저장하지 못했습니다.")
    return {"ok": False, "error": error}


def delete_saved_password(login_id: str = "") -> dict:
    """[저장된 암호 삭제] — 그 계정의 암호(없으면 credentials.dat 전체)만 지운다(로그인 세션은 그대로)."""
    if job_running():
        return {"ok": False, "error": "자동 신청이 도는 중입니다. 끝난 뒤에 지워 주세요."}
    login_id = normalize_login_id(login_id)
    res = main.delete_credentials(login_id or None)
    if res.get("ok"):
        who = f"{login_id} 의 " if login_id else ""
        add_line(f"[저장된 암호] {who}{res.get('detail')}")
    else:
        add_line(f"[저장된 암호] {res.get('error')}")
    return res


# ---------------------------------------------------------------------------
# 3-B. 위시 정리(발표 완료) — 내 브라우저 세션으로 위시 목록을 읽어 노션 차집합만 지운다
#   ① 미리보기: 위시 읽기 → 노션 행·모집 중 목록과 대조 → 삭제 후보만 표시(지우지 않음)
#   ② 삭제: 미리보기 지문(token)이 그대로일 때만, 확인 문구를 받은 경우에만 삭제
#   · 로그인 세션이 없거나 노션 조회가 실패·소수건이면 멈춘다(전량 삭제 사고 방지).
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def _open_wish_browser():
    """저장된 카카오 세션으로 헤드리스 브라우저를 열어 page 를 넘긴다(테스트는 이 함수를 바꿔 쓴다)."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = main._launch(p, headless=True, mode="mobile")
        try:
            if not main._ensure_session(ctx):
                raise main.LoginRequired()
            yield ctx.pages[0] if ctx.pages else ctx.new_page()
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def _wish_fail(message: str, kind: str = "") -> dict:
    wish_add_line(f"[위시] {message}")
    with WISH["lock"]:
        WISH["result"] = {"kind": kind, "error": message, "deleted": 0, "failed": 0, "skipped": 0}
    return {"ok": False, "error": message}


def _wish_begin(kind: str):
    with WISH["lock"]:
        WISH.update({"phase": "running", "lines": [], "total": 0, "result": None,
                     "started_at": now_text(), "finished_at": None})
    wish_add_line(f"[위시] {now_text()} · "
                  + ("미리보기 시작(지우지 않음)" if kind == "preview" else "발표 완료 위시 삭제 시작"))


def _wish_end():
    with WISH["lock"]:
        WISH["phase"] = "idle"
        WISH["finished_at"] = now_text()


def _wish_work(kind: str, token: str = "", confirm_text: str = "") -> dict:
    with _open_wish_browser() as page:
        wish_add_line("[위시] 위시 목록을 읽는 중…")
        items = main.fetch_wish_list(page)
        if items is None:
            reason = main.get_last_wish_error()
            message = "위시 목록을 읽지 못했습니다(로그인·위시 화면 확인). 지우지 않았습니다."
            return _wish_fail(f"{message} ({reason})" if reason else message, kind)
        wish_add_line(f"[위시] 위시 {len(items)}개를 읽었습니다.")

        cfg = main.load_notion_config()
        if not cfg:
            return _wish_fail("노션 설정(notion_secret.json)이 없습니다 — 대조할 노션 DB가 필요해 지우지 않았습니다. "
                              "⚙ 설정 변경에서 저장해 주세요.", kind)
        rows = main.notion_rows(cfg)
        live = main.collect_campaigns(10)
        plan = main.wish_cleanup_plan(items, rows, live)
        if not plan.get("ok"):
            return _wish_fail(plan.get("error") or "노션과 대조하지 못했습니다.", kind)

        wish_add_line(f"[노션] '{cfg.get('column')}' · DB {plan['notion_rows']}행 · 지금 모집 중 {plan['live_count']}건")
        wish_add_line(f"[위시] {plan['summary']}")
        for cand in plan["candidates"][:300]:
            wish_add_line(f"  · 지울 후보: {cand.get('title') or '(상품명 없음)'} (상품 {cand['productId']})")
        for keep in plan["kept"][:30]:
            wish_add_line(f"  · 보존: {keep.get('title') or '(상품명 없음)'} — {keep.get('reason')}")

        with WISH["lock"]:
            WISH["plan"] = plan
            previous_token = WISH.get("token")

        if kind == "preview":
            with WISH["lock"]:
                WISH["token"] = plan["token"]
                WISH["result"] = {"kind": "preview", "candidates": len(plan["candidates"])}
            if not plan["candidates"]:
                wish_add_line("[위시] 지울 품목이 없습니다 — 위시와 노션이 이미 맞습니다.")
            else:
                wish_add_line("[위시] 미리보기만 했습니다. 목록을 확인한 뒤 [선택 항목 위시에서 삭제]를 눌러 주세요.")
            return {"ok": True, "plan": plan}

        if not token or token != (previous_token or ""):
            return _wish_fail("미리보기 확인 후에만 삭제할 수 있습니다. [🧹 발표 완료 위시 정리]를 먼저 눌러 목록을 확인해 주세요.",
                              kind)
        if token != plan["token"]:
            return _wish_fail("위시 목록이 미리보기 때와 달라졌습니다. [🧹 발표 완료 위시 정리]를 다시 눌러 확인해 주세요. 지우지 않았습니다.",
                              kind)
        if plan["risk"] and str(confirm_text or "").strip() != "삭제":
            return _wish_fail("삭제 후보가 전체 위시의 대부분입니다. 계속하려면 확인 문구 '삭제'를 입력해 주세요.", kind)

        candidates = plan["candidates"]
        if not candidates:
            with WISH["lock"]:
                WISH["result"] = {"kind": "cleanup", "deleted": 0, "failed": 0, "skipped": 0,
                                  "done": True, "details": []}
                WISH["token"] = plan["token"]
            wish_add_line("[위시] 지울 품목이 없습니다 — 아무것도 지우지 않았습니다.")
            return {"ok": True, "result": WISH["result"]}

        deleted = failed = 0
        details = []
        streak_fail = 0
        for idx, cand in enumerate(candidates, 1):
            if main.stop_requested():
                wish_add_line("[위시] 중단 요청 — 남은 품목은 그대로 두었습니다.")
                break
            if streak_fail >= 3:
                wish_add_line("[위시] 연속 3건 실패 — 서버가 막았을 수 있어 남은 품목은 두고 멈췄습니다.")
                break
            wish_add_line(f"({idx}/{len(candidates)}) {str(cand.get('title') or '')[:42]} … ")
            try:
                res = main.wish_remove(page, cand["productId"])
            except main.LoginRequired:
                return _wish_fail("로그인이 풀려 멈췄습니다. [🔑 로그인]으로 다시 로그인해 주세요.", kind)
            if res.get("ok"):
                deleted += 1
                streak_fail = 0
                wish_add_line("  → 위시에서 지웠습니다." if res.get("verified") is not False
                              else "  → 삭제 요청 성공(서버 반영은 확인 못함).")
            else:
                failed += 1
                streak_fail += 1
                wish_add_line(f"  → 실패: {res.get('error') or '알 수 없음'}")
            details.append({"productId": cand["productId"], "title": cand.get("title"),
                            "ok": bool(res.get("ok")), "error": res.get("error")})
            if idx < len(candidates):
                time.sleep(random.uniform(0.6, 1.1))    # 손으로 누르는 것과 비슷한 간격

        skipped = len(candidates) - deleted - failed
        result = {"kind": "cleanup", "deleted": deleted, "failed": failed, "skipped": skipped,
                  "done": True, "details": details}
        with WISH["lock"]:
            WISH["result"] = result
            WISH["token"] = plan["token"]   # 같은 미리보기로 다시 지우지 못하게(지운 뒤에는 새 미리보기)
        wish_add_line(f"[위시] 정리 끝 — 삭제 {deleted}건 / 실패 {failed}건 / 건너뜀 {skipped}건")
        return {"ok": True, "result": result}


def _wish_blocked() -> str | None:
    """위시 정리를 지금 시작하면 안 되는 이유(없으면 None).

    신청 작업·로그인 창과 같은 브라우저 프로필을 쓰므로 동시에 열면 프로필이 잠긴다.
    """
    if job_running():
        return "자동 신청이 도는 중입니다. 끝난 뒤에 위시 정리를 해 주세요."
    proc = STATE.get("proc")
    if proc is not None and proc.poll() is None:
        return "로그인 창이 열려 있습니다. 그 창을 닫은 뒤에 위시 정리를 해 주세요."
    return None


def wish_preview() -> dict:
    """미리보기(동기) — 위시와 노션을 대조해 삭제 후보만 보여 준다. 지우지는 않는다."""
    blocked = _wish_blocked()
    if blocked:
        return {"ok": False, "error": blocked}
    _wish_begin("preview")
    try:
        return _wish_work("preview")
    except main.LoginRequired as exc:
        message = "로그인 세션이 없습니다 — [🔑 로그인]으로 먼저 로그인해 주세요."
        return _wish_fail(f"{message} ({exc})" if str(exc) else message, "preview")
    except Exception as exc:
        return _wish_fail(f"위시 미리보기 중 오류: {type(exc).__name__}: {str(exc)[:120]}", "preview")
    finally:
        _wish_end()


def wish_cleanup(token: str = "", confirm_text: str = "") -> dict:
    """삭제(동기) — 미리보기 지문이 그대로일 때만 실제로 지운다(위험 비율이면 확인 문구 필요)."""
    blocked = _wish_blocked()
    if blocked:
        return {"ok": False, "error": blocked}
    with WISH["lock"]:
        preview_token = WISH.get("token")
    if not token or token != preview_token:
        return {"ok": False, "error": "미리보기 확인 후에만 삭제할 수 있습니다. "
                                        "[🧹 발표 완료 위시 정리]를 먼저 눌러 목록을 확인해 주세요."}
    _wish_begin("cleanup")
    try:
        return _wish_work("cleanup", token, confirm_text)
    except main.LoginRequired as exc:
        message = "로그인 세션이 없습니다 — [🔑 로그인]으로 먼저 로그인해 주세요."
        return _wish_fail(f"{message} ({exc})" if str(exc) else message, "cleanup")
    except Exception as exc:
        return _wish_fail(f"위시 정리 중 오류: {type(exc).__name__}: {str(exc)[:120]}", "cleanup")
    finally:
        _wish_end()


def start_wish_job(kind: str = "preview", token: str = "", confirm_text: str = "") -> dict:
    """웹 버튼용 — 위시 미리보기/삭제를 백그라운드 스레드로 시작한다(화면은 /api/wish-status 로 읽는다)."""
    blocked = _wish_blocked()
    if blocked:
        return {"ok": False, "error": blocked}
    with WISH["lock"]:
        if WISH["phase"] == "running":
            return {"ok": False, "error": "위시 정리가 이미 도는 중입니다. 끝날 때까지 기다려 주세요."}
        preview_token = WISH.get("token")
    if kind == "cleanup" and (not token or token != preview_token):
        return {"ok": False, "error": "미리보기 확인 후에만 삭제할 수 있습니다. "
                                        "[🧹 발표 완료 위시 정리]를 먼저 눌러 목록을 확인해 주세요."}
    target = wish_preview if kind == "preview" else (lambda: wish_cleanup(token, confirm_text))

    def run():
        try:
            target()
        finally:
            # 대상이 시작 전에 거부되어 끝나지 않은 경우에도 '정리 중'이 남지 않게 한다
            with WISH["lock"]:
                if WISH["phase"] == "running":
                    WISH["phase"] = "idle"
                    WISH["finished_at"] = now_text()

    with WISH["lock"]:
        WISH["phase"] = "running"        # 두 번 눌러 두 작업이 겹치지 않게 먼저 잡아 둔다
        WISH["started_at"] = now_text()
    thread = threading.Thread(target=run, daemon=True, name="wish-job")
    thread.start()
    return {"ok": True, "kind": kind}


def api_status() -> dict:
    raw = read_secret()
    cfg = main.load_notion_config()
    state = main.notion_secret_state()
    notion_state = "saved" if cfg else (state if state in ("missing", "disabled", "incomplete") else "missing")
    token_saved = bool(str(raw.get("token") or "").strip())
    columns = notion_columns() if cfg else []
    columns_error = STATE.get("columns_error") if cfg else None
    if not cfg and token_saved and notion_state != "disabled":
        # 토큰만 저장된 상태 — DB ID 를 못 정한 이유를 화면에서 바로 알 수 있게
        columns_error = ("DB ID 가 아직 비어 있습니다 — ⚙ 설정 변경의 [↻ DB 목록]을 누르면 "
                         "이 토큰에 연결된 DB 를 찾아 저장합니다.")
    databases = _public_databases(raw.get("_databases"), raw.get("db_id"))
    if not databases and cfg:
        # 목록을 아직 못 읽었어도 지금 쓰는 DB 는 보여 준다([↻ DB 목록]을 누르면 전체를 읽어 온다)
        databases = [{"id": cfg["db_id"], "title": f"저장된 DB (…{cfg['db_id'][-6:]})",
                      "columns": len(columns), "current": True}]
    notion = {
        "enabled": bool(cfg),
        "state": notion_state,
        "column": (cfg or {}).get("column") or raw.get("column"),
        "columns": columns,
        "columns_error": columns_error,
        "databases": databases,
        "db_tail": (main.normalize_notion_db_id(raw.get("db_id"))[-6:] or None),
        "file": bool(secret_path().is_file()),
        "token_saved": token_saved,
    }
    with STATE["lock"]:
        login = STATE["login"]
        checked_at = STATE["login_checked_at"]
    notion["auto"] = _auto_column_info(notion["column"], login)
    if login is None:
        login = {"state": "unknown", "detail": "아직 확인하지 않았습니다."}
    job = log_payload(0)
    job.pop("lines", None)
    auto = STATE.get("auto") or {}
    auto_running = bool(auto.get("thread") and auto["thread"].is_alive())
    return {
        "version": APP_VERSION,
        "login": {**login, "checked_at": checked_at},
        "credential": {key: value for key, value in main.credentials_state().items()
                       if key in ("saved", "login_id", "masked", "file", "dpapi", "ids", "count")},
        "settings": main.load_settings(),
        "batch": batch_status(),
        "auto_login": {"running": auto_running, "login_id": auto.get("login_id"),
                        "started_at": auto.get("started_at")},
        "notion": notion,
        "job": job,
    }


# ---------------------------------------------------------------------------
# 2. 미리보기 (신청 없이 후보만 선정)
# ---------------------------------------------------------------------------
def plan_summary(mode: str, stat: dict, total: int, applied_checked: bool,
                 applied_count: int | None = None) -> str:
    if mode == "notion":
        parts = [f"노션 DB {stat.get('rows', 0)}행",
                 f"내 열 체크 완료 {stat.get('checked', 0)}행 제외",
                 f"미체크 {stat.get('pending', 0)}건",
                 f"지금 모집 중 {stat.get('live', 0)}건",
                 f"모집 종료·삭제 {stat.get('ended', 0)}건 제외"]
        if stat.get("deny"):
            parts.append(f"카테고리 기준 제외 {stat['deny']}건")
        if stat.get("hold"):
            parts.append(f"카테고리 미확인 보류 {stat['hold']}건")
        if stat.get("applied"):
            parts.append(f"이미 신청 {stat['applied']}건 제외")
        if not applied_checked:
            parts.append("신청 이력 확인 불가(로그인 필요)")
        return " · ".join(parts) + f" → 신청 대상 {total}건"
    parts = [f"카카오 목록 허용 {total}건",
             f"보류 {stat.get('held', 0)}"]
    if applied_count:
        parts.append(f"제외 {stat.get('denied', 0)}건(이미 신청 {applied_count}건 포함)")
    else:
        parts.append(f"제외 {stat.get('denied', 0)}건")
    if not applied_checked:
        parts.append("신청 이력 확인 불가(로그인 필요)")
    return " · ".join(parts) + f" → 신청 대상 {total}건"


def normalize_limit(limit, default: int | None = None) -> int:
    """개수 값을 정리한다. 0/'all'/'전체' = 제한 없음(0), 빈 값 = 기본값."""
    if default is None:
        default = main.LIMIT_DEFAULT
    if limit is None:
        return default
    if isinstance(limit, str):
        text = limit.strip()
        if text == "":
            return default
        if text.lower() in ("all", "전체", "전부", "모두"):
            return 0
        try:
            limit = int(float(text))
        except ValueError:
            return default
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return default
    return 0 if value <= 0 else value


def preview(mode: str = "notion", limit=main.LIMIT_DEFAULT, column: str | None = None,
            sort: str = "popular", include_unknown: bool = False,
            notion_all: bool = False, max_pages: int = 30) -> dict:
    """후보만 읽어 온다(실제 신청 없음). 오류는 dict 로 돌려준다. limit 0 = 전체."""
    mode = "notion" if mode == "notion" else "list"
    limit = normalize_limit(limit, main.LIMIT_DEFAULT)
    notion_cfg = None
    if mode == "notion":
        remember_column(column)          # 이번에 고른 열을 다음 실행의 기본값으로 기억
        notion_cfg = main.load_notion_config(column=column)
        if not notion_cfg:
            raw = read_secret()
            if str(raw.get("token") or "").strip():
                return {"ok": False, "error": "노션 DB 가 아직 정해지지 않았습니다 — ⚙ 설정 변경의 [↻ DB 목록]을 "
                                              "누르면 이 토큰에 연결된 DB 를 찾아 저장합니다."}
            return {"ok": False, "error": "노션 연동 설정(notion_secret.json)이 없습니다. "
                                          "PC에서 python main.py --setup-notion 으로 먼저 설정해 주세요."}
    items = main.collect_campaigns(max_pages)
    if not items:
        return {"ok": False, "error": "진행 중인 체험단을 가져오지 못했습니다. 인터넷 연결을 확인해 주세요."}
    applied = main.collect_applied_ids()
    # 신청 이력에서 걸러 낸 건수 — 로그인 전(이력 확인 불가)이면 None
    applied_count = len(applied) if applied is not None else None
    applied_in_list = 0
    if applied:
        live_ids = {it.get("campaignId") for it in items if it.get("campaignId")}
        applied_in_list = len(live_ids & applied)
    flt = main.load_filter()
    if mode == "notion":
        rows = main.notion_rows(notion_cfg)
        if rows is None:
            return {"ok": False, "error": "노션 DB 를 읽지 못했습니다(토큰·DB ID·연결 권한 확인)."}
        picked, held, stat = main.select_notion_targets(
            rows, items, applied=applied, flt=flt, sort_mode=sort,
            include_unknown=include_unknown, ignore_categories=notion_all)
    else:
        picked, held, denied = main.build_candidates(
            items, flt, sort, applied, include_unknown=include_unknown)
        stat = {"passed": len(picked), "held": len(held), "denied": denied}
    return {
        "ok": True, "mode": mode, "limit": limit, "total": len(picked),
        "applied_checked": applied is not None,
        "applied_count": applied_count,
        "applied_in_list": applied_in_list,
        "summary": plan_summary(mode, stat, len(picked), applied is not None, applied_in_list),
        "stat": stat,
        "items": [main.candidate_row(i) for i in (picked[:limit] if limit > 0 else picked)],
        "held": [main.candidate_row(i) for i in held[:20]],
    }


def preview_delete(campaign_ids, details=None) -> dict:
    """미리보기에서 고른 상품을 로컬 제외 목록에 저장하고 노션 행을 archived 처리한다."""
    empty = {"ok": False, "campaign_ids": [], "excluded_added": 0, "notion_archived": 0,
             "notion_failed": 0, "notion_skipped": False}
    try:
        ids, seen = [], set()
        for x in campaign_ids if isinstance(campaign_ids, list) else []:
            cid = str(x).strip() if x is not None else ""
            if cid and cid not in seen:
                seen.add(cid)
                ids.append(cid)
        if not ids:
            return {**empty, "message": "선택한 항목이 없습니다."}
        added = main.add_excluded_campaign_ids(ids, details=details)
        cfg = main.load_notion_config()
        archived = failed = 0
        skipped = not cfg
        if cfg:
            res = main.archive_notion_rows_by_campaign_ids(cfg, ids)
            archived = int(res.get("archived") or 0)
            failed = int(res.get("failed") or 0)
            if not res.get("ok") and res.get("error"):
                failed = max(failed, 1)
        msg = f"선택한 {len(ids)}건을 제외 목록에 저장했습니다."
        if skipped:
            msg += " 노션 연동이 없어 노션은 건드리지 않았습니다."
        else:
            msg += f" 노션 {archived}건 삭제."
            if failed:
                msg += f" 노션 {failed}건 실패(나중에 다시 시도)."
        return {"ok": True, "campaign_ids": ids, "excluded_added": added,
                "notion_archived": archived, "notion_failed": failed,
                "notion_skipped": skipped, "message": msg}
    except Exception as exc:
        return {**empty, "message": f"삭제 중 오류: {type(exc).__name__}: {str(exc)[:80]}"}


def excluded_overview() -> dict:
    path = Path(main.EXCLUDED_FILE)
    result = {"ok": True, "count": 0, "items": [], "path": str(path), "note": ""}
    try:
        ids, details = main._read_excluded_state(path)
    except FileNotFoundError:
        result["note"] = "제외한 상품이 아직 없습니다."
        return result
    except (OSError, ValueError):
        result["note"] = "제외 목록 파일을 읽지 못했습니다."
        return result

    items = []
    for cid in sorted(ids):
        row = details.get(cid)
        row = row if isinstance(row, dict) else {}
        items.append({"campaignId": cid, "title": str(row.get("title") or ""),
                      "excluded_at": str(row.get("excluded_at") or "")})
    items.sort(key=lambda item: item["excluded_at"], reverse=True)
    result.update(count=len(items), items=items)
    return result


def restore_excluded(campaign_ids) -> dict:
    candidates = campaign_ids if isinstance(campaign_ids, list) else []
    ids = list(dict.fromkeys(str(cid).strip() for cid in candidates
                             if isinstance(cid, (str, int, float)) and str(cid).strip()))
    with main._LOCAL_STATE_LOCK:
        if not ids:
            return {"ok": False, "restored": 0, "count": len(main.load_excluded_campaign_ids()),
                    "message": "되돌릴 항목을 고르지 않았습니다."}
        restored = main.remove_excluded_campaign_ids(ids)
        count = len(main.load_excluded_campaign_ids())
    return {"ok": True, "restored": restored, "count": count,
            "message": f"{restored}건을 제외 목록에서 되돌렸습니다. [후보 목록 불러오기]를 다시 누르면 목록에 나옵니다."}


def clear_excluded() -> dict:
    with main._LOCAL_STATE_LOCK:
        count = len(main.load_excluded_campaign_ids())
        if not count:
            return {"ok": True, "cleared": 0, "count": 0, "backup": None,
                    "message": "제외 목록이 이미 비어 있습니다."}
        cleared = main.clear_excluded_campaign_ids()
    if not cleared:
        return {"ok": False, "cleared": 0, "count": count, "backup": None,
                "message": "제외 목록을 비우지 못했습니다."}
    backup = Path(main.EXCLUDED_FILE).name + ".bak"
    return {"ok": True, "cleared": cleared, "count": 0, "backup": backup,
            "message": f"제외 목록 {cleared}건을 모두 비웠습니다(백업: {backup})"}


# ---------------------------------------------------------------------------
# 3. 실행 · 중단 · 로그인 창
# ---------------------------------------------------------------------------
def build_argv(payload: dict) -> list:
    mode = "notion" if (payload.get("mode") or "notion") == "notion" else "list"
    remember_column(payload.get("column"))   # 고른 열을 기억(다음 실행 기본값)
    steps = payload.get("steps")
    if isinstance(steps, dict):
        selected = [step for step in main.STEPS if steps.get(step)]
    elif isinstance(steps, list):
        selected = [step for step in main.STEPS if step in steps]
    else:
        selected = main.STEPS
    # main.parse_steps는 빈 문자열을 기본값으로 읽고 "none"을 빈 단계 목록으로 읽는다.
    argv = ["--steps", ",".join(selected) or "none"]
    if mode == "notion":
        argv.append("--notion-pending")
        if payload.get("notion_all"):
            argv.append("--notion-all")
    argv += ["--limit", str(normalize_limit(payload.get("limit"), main.LIMIT_DEFAULT))]
    if payload.get("column"):
        argv += ["--notion-column", str(payload["column"]).strip()]
    if str(payload.get("sort") or "popular") == "deadline":
        argv += ["--sort", "deadline"]
    if payload.get("include_unknown"):
        argv.append("--include-unknown")
    if payload.get("skip_wishlist"):
        argv.append("--skip-wishlist")
    for key, opt in (("delay_min", "--delay-min"), ("delay_max", "--delay-max")):
        if payload.get(key) is not None and str(payload.get(key)) != "":
            try:
                argv += [opt, str(float(payload[key]))]
            except (TypeError, ValueError):
                pass
    return argv


def _parse_summary(lines: list) -> dict:
    out = {}
    for line in lines:
        m = re.search(r"결과 요약: 성공 (\d+)건 / 스킵 (\d+)건 / 실패·불확실 (\d+)건", line)
        if m:
            out.update(ok=int(m.group(1)), skip=int(m.group(2)), fail=int(m.group(3)))
        m = re.search(r"노션 기록: (\d+)건 성공 / (\d+)건 실패", line)
        if m:
            out["notion"] = [int(m.group(1)), int(m.group(2))]
        m = re.search(r"\[위시\] 정리 끝 — 삭제 (\d+)건 / 실패 (\d+)건", line)
        if m:
            out["wish"] = [int(m.group(1)), int(m.group(2))]
        m = re.search(r"\[당첨\] 신청 .* 당첨 (\d+)건\(새 당첨 (\d+)건\)", line)
        if m:
            out["win"] = [int(m.group(1)), int(m.group(2))]
    return out


def _run_main(argv: list):
    """main.py 를 같은 프로세스에서 실행하고 출력을 로그 창으로 옮긴다."""
    writer = LineWriter(add_line)
    rc = -1
    old_stdin = sys.stdin
    try:
        sys.stdin = io.StringIO("")     # 웹에서는 묻지 않고 인자대로만 실행한다
        with contextlib.redirect_stdout(writer):
            rc = main.main(argv)
    except SystemExit as exc:
        rc = int(exc.code or 0)
    except Exception as exc:
        add_line(f"[오류] {type(exc).__name__}: {str(exc)[:160]}")
    finally:
        sys.stdin = old_stdin
        writer.flush()
    with STATE["lock"]:
        lines = list(STATE["console"])
        STATE["phase"] = "idle"
        STATE["finished_at"] = now_text()
        # stopped: 사용자가 [중단]을 눌러 멈춘 실행인지 — 완료 알람 제목·본문에 쓴다.
        STATE["summary"] = {"rc": rc, "stopped": bool(main.stop_requested()), **_parse_summary(lines)}
    add_line(f"[종료] 코드 {rc}")


def _run_main_collect(argv: list, sink=None) -> tuple[int, list[str]]:
    """main.py 를 실행하며 줄을 모은다.

    sink 를 주면 그쪽이 화면 로그까지 맡는다(_batch_account.collect 처럼 add_line 을 부른다).
    여기서 add_line 까지 하면 같은 줄이 작업 로그에 두 번 찍힌다(v3.6.0 수정).
    """
    lines = []

    def collect(line):
        lines.append(line)
        if sink is None:
            add_line(line)
        else:
            sink(line)

    writer = LineWriter(collect)
    rc = -1
    old_stdin = sys.stdin
    try:
        sys.stdin = io.StringIO("")
        with contextlib.redirect_stdout(writer):
            rc = main.main(argv)
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
    except Exception as exc:
        collect(f"[오류] {type(exc).__name__}: {str(exc)[:160]}")
    finally:
        sys.stdin = old_stdin
        writer.flush()
    return rc, lines


def _eligible_accounts(rows) -> list[str]:
    eligible = []
    seen = set()
    for row in rows:
        account = row["account"]
        key = account.casefold()
        if key not in seen and row["saved"]:
            eligible.append(account)
            seen.add(key)
    return eligible


def batch_targets() -> list[str]:
    return main.selected_batch_accounts(_eligible_accounts(read_accounts()["accounts"]))


def participate_select(account="", selected=True, all=False, targets=None) -> dict:
    if not isinstance(selected, bool):
        return {"ok": False, "error": "참여 선택 값을 확인해 주세요."}
    eligible = _eligible_accounts(read_accounts()["accounts"])
    key = normalize_login_id(account).casefold()
    keys = {item.casefold() for item in eligible}
    picked = ({normalize_login_id(item).casefold() for item in targets if isinstance(item, str)}
              if isinstance(targets, list) else None)
    if picked is None and all is not True and key not in keys:
        return {"ok": False, "error": "아이디 목록에 있고 저장된 암호가 있는 계정만 선택할 수 있습니다."}
    try:
        with main._LOCAL_STATE_LOCK:
            excluded = set(main.load_settings()["participate_exclude"])
            if picked is not None:
                # 모달에서 체크한 목록 그대로 — 목록 밖 계정의 제외 상태는 건드리지 않는다.
                excluded = (excluded - keys) | (keys - picked)
            elif all is True:
                excluded = set() if selected else excluded | keys
            elif selected:
                excluded.discard(key)
            else:
                excluded.add(key)
            settings = main.save_settings({"participate_exclude": sorted(excluded)})
    except OSError:
        return {"ok": False, "error": "참여 대상을 저장하지 못했습니다."}
    targets_now = main.selected_batch_accounts(eligible, settings)
    return {"ok": True, "exclude": settings["participate_exclude"], "targets": targets_now, "count": len(targets_now)}


def save_batch_settings(payload: dict) -> dict:
    try:
        return main.save_settings(payload)
    except OSError:
        return {"ok": False, "error": "실행 설정을 저장하지 못했습니다."}


def _payload_accounts(payload: dict) -> tuple:
    """(이번 실행 대상, 저장된 암호가 있는 전체 계정).

    모달에서 고른 목록(payload["accounts"])이 오면 그것만, 없으면 저장된 참여 설정을 따른다.
    """
    eligible = _eligible_accounts(read_accounts().get("accounts") or [])
    wanted = payload.get("accounts")
    if isinstance(wanted, list):
        canonical = {normalize_login_id(account).casefold(): account for account in eligible}
        picked = dict.fromkeys(normalize_login_id(item).casefold() for item in wanted if isinstance(item, str))
        return [canonical[key] for key in picked if key in canonical], eligible
    return main.selected_batch_accounts(eligible), eligible


def _remember_batch_targets(accounts: list, eligible: list) -> None:
    """이번에 고른 계정을 다음 모달의 기본값으로 기억한다(목록 밖 계정의 설정은 그대로)."""
    picked = {account.casefold() for account in accounts}
    untouched = {account.casefold() for account in eligible} - picked
    try:
        with main._LOCAL_STATE_LOCK:
            outside = set(main.load_settings()["participate_exclude"]) - {a.casefold() for a in eligible}
            main.save_settings({"participate_exclude": sorted(outside | untouched)})
    except OSError:
        pass


def start_batch(payload: dict) -> dict:
    with STATE["lock"]:
        if STATE["batch"]["running"]:
            return {"ok": False, "error": "일괄 신청이 이미 도는 중입니다. 끝날 때까지 기다려 주세요."}
        blocked = _auto_blocked("일괄 신청")
        if blocked:
            return {"ok": False, "error": blocked}
        accounts, eligible = _payload_accounts(payload)
        if not accounts:
            return {"ok": False, "error": "참여할 아이디를 하나 이상 체크해 주세요(이 PC에 암호가 저장된 계정만 참여할 수 있습니다)."}

        main.reset_stop()
        started_at = now_text()
        batch = _batch_state()
        batch.update(running=True, started_at=started_at, accounts=accounts)
        # gap_sec 은 이제 '초' 단위 숫자다 — 예전에는 분으로 읽혀 6분이 60분이 되는 버그가 있었다.
        gap = main.gap_seconds(payload.get("gap_sec") if payload.get("gap_sec") is not None
                               else main.load_settings()["batch_gap_sec"], "sec")
        if isinstance(payload.get("accounts"), list):
            _remember_batch_targets(accounts, eligible)
        thread = threading.Thread(target=_run_batch, args=(accounts, {**payload, "gap_sec": gap}),
                                  daemon=True, name="batch-job")
        STATE.update(batch=batch, console=[], summary=None, phase="running", started_at=started_at,
                     finished_at=None, job={"kind": "batch", "thread": thread, "argv": []})
        try:
            thread.start()
        except RuntimeError as exc:
            error = f"일괄 신청을 시작하지 못했습니다({type(exc).__name__})."
            batch.update(running=False, finished_at=now_text(), error=error)
            STATE.update(phase="idle", job=None, finished_at=batch["finished_at"])
            STATE["console"].append(f"[일괄] {error}")
            return {"ok": False, "error": error}
    return {"ok": True, "accounts": accounts, "count": len(accounts)}


def batch_status() -> dict:
    with STATE["lock"]:
        batch = STATE["batch"]
        return {**{key: batch[key] for key in ("running", "stopped", "started_at",
                                              "finished_at", "summary", "error", "wait")},
                "accounts": list(batch["accounts"]), "results": [dict(row) for row in batch["results"][:50]]}


def _batch_stop_requested() -> bool:
    return STATE["batch"]["stop"] or main.stop_requested()


def _batch_logout() -> None:
    result = main.logout(quiet=True)
    with STATE["lock"]:
        STATE.update(login=None, login_checked_at=None)
    if result is not None and not result.get("ok"):
        raise RuntimeError("카카오 세션을 지우지 못했습니다.")
    add_line("[로그아웃] 다음 계정을 위해 세션을 지웠습니다.")


def _batch_account(account: str, payload: dict, result: dict, log_file=None) -> None:
    lines: list[str] = []

    def collect(line: str):
        lines.append(line)
        add_line(line)

    cred = None
    try:
        cred = main.load_credentials(account)
        if not cred:
            result["error"] = "저장된 암호 없음"
            return
        secret = cred["password"]
        writer = LineWriter(lambda line: collect(line.replace(secret, "●●●●") if secret else line))
        try:
            with contextlib.redirect_stdout(writer):
                rc = main.run_auto_login(login_id=account, password=cred["password"], save=False)
        finally:
            writer.flush()
        if rc != 0:
            # 캔차·2단계 인증·비밀번호 오류 같은 사유를 로그에서 골라 결과표에 남긴다(비밀번호는 마스킹된 값만)
            reason = ""
            for line in reversed(lines):
                if "[자동 로그인]" in line and ("실패" in line or "비밀번호가 없습니다" in line):
                    reason = line.split("—", 1)[1].strip() if "—" in line else line.strip()
                    break
            result.update(rc=rc, error=f"로그인 실패(코드 {rc})" + (f" — {reason[:140]}" if reason else ""))
            return
        login = check_login()
        if login.get("state") != "ok":
            result["error"] = "로그인 세션을 확인하지 못했습니다."
            return
        result["login"] = True
        if _batch_stop_requested():
            return
        nick = _login_nickname(login)
        cfg = main.load_notion_config() or {}
        columns = STATE.get("columns") or cfg.get("columns") or []
        column = main.account_map_column(account)
        if not column and nick and columns:
            detail = main.match_notion_column_detail(nick, columns)
            if detail.get("column") and (detail.get("score") or 0) > 0:
                column = detail["column"]
                learn_account_column(account, column, nick, "nickname")
        if column:
            collect(f"[노션] {account} → 담당자 열 '{column}' 에 기록합니다.")
        argv = build_argv({**payload, "column": column})
        if _batch_stop_requested():
            return
        collect(f"[2/3] 자동 신청 실행 — python main.py {' '.join(argv)}")
        apply_start = len(lines)
        rc, _ = _run_main_collect(argv, sink=collect)
        for line in reversed(lines[apply_start:] if column else []):
            matched = re.search(r"담당자 열 '([^']+)'", line)
            if matched:
                learn_account_column(account, matched[1], nick, "run")
                break
        result.update(_parse_summary(lines), rc=rc)
        if rc != 0:
            result["error"] = f"자동 신청 실패(코드 {rc})"
    except (Exception, SystemExit) as exc:
        result["error"] = f"계정 처리 중 오류({type(exc).__name__})"
    finally:
        if log_file is not None:
            try:
                log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            except OSError:
                pass
        if cred:
            _batch_logout()


def _wait_for_batch_account(batch: dict, seconds: float, account: str) -> None:
    deadline = time.monotonic() + seconds
    with STATE["lock"]:
        batch["wait"] = {"until": time.time() + seconds, "sec": seconds, "next": account}
    try:
        add_line(f"[대기] 다음 계정까지 약 {main.format_gap(seconds)} 대기합니다 — {account} (로그아웃한 뒤 쉽니다).")
        previous = math.ceil(seconds)
        while not _batch_stop_requested():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            current = math.ceil(remaining)
            if current < previous and (current % 10 == 0 or current <= 3):
                add_line(f"[대기] 다음 계정까지 약 {main.format_gap(current)} 남았습니다.")
            previous = current
            time.sleep(min(0.5, remaining))
        if not _batch_stop_requested():
            add_line(f"[대기] 끝 — {account} 로그인을 시작합니다.")
    finally:
        with STATE["lock"]:
            batch["wait"] = None


def _run_batch(accounts: list, payload: dict) -> None:
    with STATE["lock"]:
        batch = STATE["batch"]
        batch.update(accounts=list(accounts), running=True)
    gap = main.gap_seconds(payload.get("gap_sec") if payload.get("gap_sec") is not None
                           else main.load_settings()["batch_gap_sec"], "sec")
    totals = {"ok": 0, "skip": 0, "fail": 0}
    succeeded = 0
    error = None
    log_dir = ROOT / "logs" / f"batch_{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        log_dir = None
    try:
        add_line(f"[일괄] 대상 {len(accounts)}개(체크한 계정만) — 로그인 → 참여 → 로그아웃을 차례로 시작합니다.")
        if log_dir is not None:
            add_line(f"[일괄] 계정별 로그: {log_dir.relative_to(ROOT)} 폴더 (01_계정.txt 형식)")
        # 자동 로그인은 기존 세션을 재사용하므로 첫 계정도 새로운 세션에서 시작한다.
        state_file = Path(main.STATE_FILE)
        profile_dir = Path(main.PROFILE_DIR)
        state_file = state_file if state_file.is_absolute() else ROOT / state_file
        profile_dir = profile_dir if profile_dir.is_absolute() else ROOT / profile_dir
        if not _batch_stop_requested() and (state_file.exists() or profile_dir.exists()):
            _batch_logout()
        for index, account in enumerate(accounts, 1):
            if _batch_stop_requested():
                break
            result = {"account": account, "login": False, "rc": None, "ok": 0, "skip": 0, "fail": 0,
                      "wish": None, "win": None, "error": None, "started": now_text()}
            add_line(f"[1/3] 계정 {account} — 로그인 중…")
            log_file = None
            if log_dir is not None:
                safe = re.sub(r"[^0-9A-Za-z가-힣@._-]", "_", account)[:60] or "account"
                log_file = log_dir / f"{index:02d}_{safe}.txt"
            try:
                _batch_account(account, payload, result, log_file=log_file)
            except Exception as exc:
                error = f"세션 정리 중 오류({type(exc).__name__}) — 카카오 세션을 확인해 주세요."
                result["error"] = " · ".join(filter(None, (result["error"], error)))
            finally:
                result.update(finished=now_text(), stopped=bool(_batch_stop_requested()))
                with STATE["lock"]:
                    batch["results"].append(result)
            succeeded += int(result["login"] and result["rc"] == 0 and not result["error"])
            for key in ("ok", "skip", "fail"):
                totals[key] += result[key]
            for key in ("notion", "wish", "win"):
                if result.get(key) is not None:
                    pair = totals.setdefault(key, [0, 0])
                    pair[0] += result[key][0]
                    pair[1] += result[key][1]
            if error or _batch_stop_requested():
                break
            if gap and index < len(accounts):
                _wait_for_batch_account(batch, gap, accounts[index])
    except (Exception, SystemExit) as exc:
        error = f"일괄 신청 중 오류({type(exc).__name__})"
    finally:
        if error:
            add_line(f"[일괄] {error}")
        summary = (f"[일괄] 끝 — 계정 {len(accounts)}개 중 성공 {succeeded}개 · "
                   f"응모 성공 {totals['ok']} / 스킵 {totals['skip']} / 실패 {totals['fail']}")
        add_line(summary)
        for row in batch["results"]:
            detail = row["error"] or ("중단됨" if row["stopped"] else
                                      f"응모 성공 {row['ok']} / 스킵 {row['skip']} / 실패 {row['fail']}")
            add_line(f"[일괄] {row['account']} — {detail}")
        with STATE["lock"]:
            stopped = bool(_batch_stop_requested())
            finished_at = now_text()
            rc = int(bool(error or any(row["error"] for row in batch["results"])))
            STATE.update(summary={"rc": rc, "stopped": stopped, "batch": True, **totals},
                         phase="idle", finished_at=finished_at)
            batch.update(running=False, stopped=stopped, finished_at=finished_at, summary=summary, error=error)


def job_running() -> bool:
    job = STATE["job"]
    return STATE["batch"]["running"] or bool(job and job.get("thread") and job["thread"].is_alive())


def start_job(payload: dict) -> dict:
    with STATE["lock"]:
        if job_running():
            return {"ok": False, "error": "이미 실행 중입니다. [중단]을 누르거나 끝날 때까지 기다려 주세요."}
        argv = build_argv(payload)
        STATE["console"] = []
        STATE["summary"] = None
        STATE["finished_at"] = None
        STATE["phase"] = "running"
        STATE["started_at"] = now_text()
        main.reset_stop()
        thread = threading.Thread(target=_run_main, args=(argv,), daemon=True, name="apply-job")
        STATE["job"] = {"kind": "apply", "thread": thread, "argv": argv}
    thread.start()
    add_line(f"[시작] {now_text()} · python main.py {' '.join(argv)}")
    return {"ok": True, "argv": argv}


def stop_job() -> dict:
    with STATE["lock"]:
        main.request_stop()
        batch_running = STATE["batch"]["running"]
        if batch_running:
            STATE["batch"]["stop"] = True
    proc = STATE.get("proc")
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
    if batch_running:
        add_line("[안내] 중단 요청 — 지금 신청 중인 계정의 응모만 마치고 로그아웃한 뒤 멈춥니다.")
    else:
        add_line("[안내] 중단 요청 — 지금 신청 중인 상품까지만 마치고 멈춥니다.")
    return {"ok": True}


def login_argv(login_id: str = "") -> list:
    """로그인 창을 여는 main.py 실행 인자 — 고른 아이디가 있으면 --login-id 로 넘긴다."""
    argv = [sys.executable or "python", str(ROOT / "main.py"), "--login"]
    if login_id:
        argv += ["--login-id", login_id]
    return argv


def start_login(login_id: str = "") -> dict:
    if STATE["batch"]["running"]:
        return {"ok": False, "error": "일괄 신청이 도는 중입니다. 끝난 뒤에 로그인해 주세요."}
    proc = STATE.get("proc")
    if proc is not None and proc.poll() is None:
        return {"ok": False, "error": "이미 로그인 창이 열려 있습니다."}
    login_id = normalize_login_id(login_id)
    argv = login_argv(login_id)

    def run():
        add_line("[로그인] 데스크톱 로그인 창을 엽니다. 창에서 카카오 로그인을 끝까지 마쳐 주세요."
                 + (f" (아이디 '{login_id}' 를 미리 채웁니다 · 비밀번호만 입력)" if login_id else ""))
        try:
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            p = subprocess.Popen(argv, cwd=str(ROOT),
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 encoding="utf-8", errors="replace", bufsize=1, env=env)
        except Exception as exc:
            add_line(f"[로그인] 창을 열지 못했습니다: {type(exc).__name__}: {str(exc)[:120]}")
            return
        STATE["proc"] = p
        try:
            for line in p.stdout or []:
                add_line(line.rstrip())
            p.wait()
        finally:
            STATE["proc"] = None
        state = check_login()
        add_line(f"[로그인] 창이 닫혔습니다. 로그인 상태: {state['state']} ({state['detail']})")

    threading.Thread(target=run, daemon=True, name="login-window").start()
    return {"ok": True, "login_id": login_id, "argv": argv}


# ---------------------------------------------------------------------------
# 4. HTTP (127.0.0.1 전용)
# ---------------------------------------------------------------------------
def winners_overview() -> dict:
    """조종판에서 사용할 당첨 기록과 계정별 건수를 반환한다."""
    path = Path(main.WINNER_STATE_FILE)
    result = {"ok": True, "count": 0, "review_done_count": 0, "accounts": [], "items": [],
              "path": str(path), "mtime": "", "note": ""}
    try:
        with path.open(encoding="utf-8") as src:
            mtime = os.fstat(src.fileno()).st_mtime
            result["mtime"] = datetime.fromtimestamp(mtime, timezone.utc).isoformat()
            state = json.load(src)
        winners = state.get("winners") if isinstance(state, dict) else None
        if not isinstance(winners, dict) or any(not isinstance(row, dict) for row in winners.values()):
            raise ValueError("invalid winners state")
    except FileNotFoundError:
        result["note"] = "당첨 기록 파일이 아직 없습니다."
        return result
    except (OSError, ValueError):
        result["note"] = "당첨 기록 파일을 읽지 못했습니다."
        return result

    fields = ("account", "title", "brand", "ship", "due", "checked_at", "first_seen", "link")
    items = []
    for history_id, row in winners.items():
        item = {key: str(row.get(key) or "") for key in fields}
        item["history_id"] = history_id
        item["checked_at"] = item["checked_at"] or item["first_seen"]
        item["review_done"] = bool(row.get("review_done"))
        item["review_done_at"] = str(row.get("review_done_at") or "")
        items.append(item)

    def checked_time(item):
        try:
            value = datetime.fromisoformat(item["checked_at"].replace("Z", "+00:00"))
        except ValueError:
            return datetime.min.replace(tzinfo=timezone.utc)
        return value if value.tzinfo else value.replace(tzinfo=timezone(timedelta(hours=9)))

    items.sort(key=checked_time, reverse=True)
    items.sort(key=lambda item: (not item["account"], item["account"]))
    counts = Counter(item["account"] for item in items)
    result.update(count=len(items), review_done_count=sum(item["review_done"] for item in items), items=items,
                  accounts=[{"name": name, "count": count} for name, count in counts.most_common()])
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = "KakaoTrialPanel/" + APP_VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):    # 콘솔을 조용하게
        return

    # ── 응답 도우미
    def _send(self, code: int, body, ctype: str = "application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else str(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _origin_ok(self) -> bool:
        """다른 웹사이트가 이 패널을 조종하지 못하게 한다(CSRF 방지)."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost")

    def do_GET(self):
        if not self._host_ok():
            self._json({"ok": False, "error": "127.0.0.1 에서만 열 수 있습니다."}, 403)
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._send(200, PAGE_HTML, "text/html; charset=utf-8")
        elif path == "/api/status":
            self._json(api_status())
        elif path == "/api/login-branch":
            query = urllib.parse.parse_qs(parsed.query)
            self._json(login_branch((query.get("id") or [""])[0]))
        elif path == "/api/winners":
            self._json(winners_overview())
        elif path == "/api/excluded":
            self._json(excluded_overview())
        elif path == "/api/log":
            q = urllib.parse.parse_qs(parsed.query)
            try:
                since = int((q.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            self._json(log_payload(since))
        elif path == "/api/accounts":
            self._json(read_accounts())
        elif path == "/api/settings":
            self._json(main.load_settings())
        elif path == "/api/wish-status":
            q = urllib.parse.parse_qs(parsed.query)
            try:
                since = int((q.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            self._json(wish_status(since))
        elif path == "/api/notion-stats":
            refresh = (urllib.parse.parse_qs(parsed.query).get("refresh") or [""])[0] in ("1", "true", "yes")
            self._json(notion_stats(refresh))
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        else:
            self._json({"ok": False, "error": "없는 주소입니다."}, 404)

    def do_POST(self):
        if not self._host_ok() or not self._origin_ok():
            self._json({"ok": False, "error": "이 PC(127.0.0.1)에서만 조종할 수 있습니다."}, 403)
            return
        parsed = urllib.parse.urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(min(length, 1_000_000)) if length > 0 else b""
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}

        path = parsed.path
        if path == "/api/preview":
            self._json(preview(mode=payload.get("mode") or "notion",
                               limit=payload.get("limit"),
                               column=payload.get("column") or None,
                               sort=payload.get("sort") or "popular",
                               include_unknown=bool(payload.get("include_unknown")),
                               notion_all=bool(payload.get("notion_all"))))
        elif path == "/api/preview-delete":
            self._json(preview_delete(payload.get("campaign_ids") or [], details=payload.get("items")))
        elif path == "/api/excluded-restore":
            self._json(restore_excluded(payload.get("campaign_ids")))
        elif path == "/api/excluded-clear":
            self._json(clear_excluded())
        elif path == "/api/winner-review":
            result = main.set_winner_review(payload.get("history_id") or "", payload.get("done"))
            self._json({**winners_overview(), **result} if result["ok"] else result)
        elif path == "/api/start":
            self._json(start_job(payload))
        elif path == "/api/batch-start":
            self._json(start_batch(payload))
        elif path == "/api/stop":
            self._json(stop_job())
        elif path == "/api/login":
            self._json(start_login(payload.get("login_id") or ""))
        elif path == "/api/accounts":
            self._json(save_accounts(payload.get("text") if payload.get("text") is not None else ""))
        elif path == "/api/accounts-add":
            self._json(add_account(payload.get("label") or "", payload.get("account") or ""))
        elif path == "/api/accounts-update":
            self._json(update_account(payload.get("original") or "", payload.get("label") or "",
                                      payload.get("account") or ""))
        elif path == "/api/accounts-delete":
            self._json(delete_account(payload.get("account") or ""))
        elif path == "/api/wish-preview":
            self._json(start_wish_job("preview"))
        elif path == "/api/wish-cleanup":
            self._json(start_wish_job("cleanup", payload.get("token") or "",
                                      payload.get("confirm_text") or ""))
        elif path == "/api/check-login":
            self._json({"ok": True, **check_login()})
        elif path == "/api/notion-stats":
            overview = accounts_overview(bool(payload.get("refresh")))
            self._json({**overview["stats"], "stats": overview["stats"], "accounts": overview["accounts"],
                        "account_columns": overview["columns"]})
        elif path == "/api/settings-save":
            self._json(save_batch_settings(payload))
        elif path == "/api/participate-select":
            self._json(participate_select(payload.get("account"), payload.get("selected"), payload.get("all"),
                                          payload.get("targets")))
        elif path == "/api/account-column":
            self._json(save_account_column(payload.get("account"), payload.get("column")))
        elif path == "/api/credentials-save":
            self._json(save_saved_password(payload.get("login_id"), payload.get("password")))
        elif path == "/api/auto-login":
            self._json(start_auto_login(payload.get("login_id") or "",
                                        payload.get("password") or "",
                                        bool(payload.get("save"))))
        elif path == "/api/credentials-delete":
            self._json(delete_saved_password(payload.get("login_id") or ""))
        elif path == "/api/logout":
            r = logout_kakao()
            self._json({"ok": r["ok"], "state": r.get("state"), "detail": r.get("state", {}).get("detail"),
                        "removed": r.get("removed"), "cookies": r.get("cookies"),
                        "error": r.get("error")})
        elif path == "/api/column":
            r = save_column(payload.get("column") or "")
            if r.get("ok"):
                mark_manual_column(r.get("column") or payload.get("column") or "")   # 손으로 고른 열은 자동 선택이 덮어쓰지 않는다
            self._json(r)
        elif path == "/api/notion-setup":
            self._json(save_notion_settings(payload.get("token") or "",
                                            payload.get("db_id") or "",
                                            payload.get("column") or ""))
        elif path == "/api/notion-columns":
            self._json(reload_columns())
        elif path == "/api/notion-db":
            self._json(switch_notion_db(payload.get("db_id") or ""))
        elif path == "/api/notion-dbs":
            self._json(refresh_databases())
        elif path == "/api/notion-disable":
            self._json(disable_notion())
        else:
            self._json({"ok": False, "error": "없는 주소입니다."}, 404)


def make_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    return httpd


def serve(port: int = DEFAULT_PORT, open_browser: bool = True, host: str = DEFAULT_HOST):
    httpd = make_server(host, port)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print("=" * 60)
    print(" 카카오 체험단 자동 신청 — 웹 조종판")
    print("=" * 60)
    print(f" 주소: {url}")
    print(" 이 PC 에서만 열립니다(외부 접속 불가). 끄려면 이 창에서 Ctrl+C.")
    print("=" * 60)
    add_line(f"[웹 조종판] {url} 에서 시작")
    threading.Thread(target=check_login, daemon=True).start()
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[웹 조종판] 종료합니다.")
    finally:
        httpd.server_close()


# ---------------------------------------------------------------------------
# 5. 화면 (한 장짜리 HTML — 외부 라이브러리 없음)
# ---------------------------------------------------------------------------
PAGE_HTML = r"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>카카오 체험단 자동 신청 — 웹 조종판</title>
<style>
  :root{
    --bg:#f4f5f7; --card:#ffffff; --line:#e4e6eb; --text:#1b1d21; --muted:#6b7280;
    --accent:#f9d90b; --accent-ink:#2b2a12; --ok:#12805c; --ok-bg:#e6f6ef;
    --warn:#9a5b00; --warn-bg:#fff4e0; --bad:#b3261e; --bad-bg:#fdecea;
    --log-bg:#111418; --log-text:#d6e2ea; --shadow:0 1px 2px rgba(16,24,40,.06),0 8px 24px rgba(16,24,40,.06);
  }
  @media (prefers-color-scheme: dark){
    :root{
      --bg:#0f1115; --card:#171a20; --line:#272b33; --text:#e8eaed; --muted:#9aa1ac;
      --accent:#f9d90b; --accent-ink:#26240f; --ok:#54d6a4; --ok-bg:#12322a;
      --warn:#f0b95b; --warn-bg:#33280f; --bad:#ff8d85; --bad-bg:#3a1b19;
      --log-bg:#0b0d10; --log-text:#cfd8e3; --shadow:0 1px 2px rgba(0,0,0,.4),0 10px 30px rgba(0,0,0,.35);
    }
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);
       font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","Apple SD Gothic Neo","Malgun Gothic",sans-serif}
  .wrap{max-width:1040px;margin:0 auto;padding:24px 18px 64px}
  header{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;margin-bottom:18px}
  h1{margin:0;font-size:20px;letter-spacing:-.2px}
  h1 small{display:block;font-weight:400;font-size:12px;color:var(--muted);letter-spacing:0}
  .pills{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
  .pill{display:inline-flex;align-items:center;gap:6px;padding:6px 11px;border-radius:999px;
        border:1px solid var(--line);background:var(--card);font-size:12.5px;white-space:nowrap}
  .pill.ok{background:var(--ok-bg);border-color:transparent;color:var(--ok)}
  .pill.warn{background:var(--warn-bg);border-color:transparent;color:var(--warn)}
  .pill.bad{background:var(--bad-bg);border-color:transparent;color:var(--bad)}
  .dot{width:7px;height:7px;border-radius:50%;background:currentColor;display:inline-block}
  .card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px;
        box-shadow:var(--shadow);margin-bottom:14px}
  .card h2{margin:0 0 12px;font-size:14px;font-weight:700;color:var(--muted);letter-spacing:.02em;text-transform:none}
  .row{display:flex;flex-wrap:wrap;gap:12px;align-items:center}
  .row + .row{margin-top:12px}
  label.field{display:flex;flex-direction:column;gap:5px;font-size:12.5px;color:var(--muted)}
  input[type=number],input[type=text],input[type=password],select{font:inherit;font-size:14px;color:var(--text);background:var(--bg);
        border:1px solid var(--line);border-radius:10px;padding:9px 11px;min-width:96px}
  input[type=number]{width:110px}
  input[type=password]{min-width:240px}
  select{min-width:150px}
  textarea{font:13px/1.65 ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;color:var(--text);
        background:var(--bg);border:1px solid var(--line);border-radius:12px;padding:11px 13px;width:100%;
        min-height:170px;resize:vertical;white-space:pre;overflow:auto}
  textarea:focus{outline:2px solid var(--accent);outline-offset:1px}
  details.admin{margin-top:12px;border-top:1px dashed var(--line);padding-top:10px}
  details.admin summary{cursor:pointer;font-size:12.5px;color:var(--muted);list-style:none}
  details.admin summary::-webkit-details-marker{display:none}
  details.admin summary::before{content:"▸ ";display:inline-block;transition:.15s}
  details.admin[open] summary::before{transform:rotate(90deg)}
  details.admin[open] summary{color:var(--text);margin-bottom:10px}
  .seg{display:inline-flex;background:var(--bg);border:1px solid var(--line);border-radius:11px;padding:3px;gap:3px}
  .seg button{border:0;background:transparent;color:var(--muted);font:inherit;font-size:13.5px;
        padding:8px 14px;border-radius:8px;cursor:pointer}
  .seg button.on{background:var(--accent);color:var(--accent-ink);font-weight:700}
  .seg.chips button{font-size:12.5px;padding:7px 11px}
  button.btn{font:inherit;font-size:14px;font-weight:600;border-radius:11px;padding:10px 16px;cursor:pointer;
        border:1px solid var(--line);background:var(--card);color:var(--text);transition:.15s}
  button.btn:hover:not(:disabled){border-color:var(--muted)}
  button.btn.primary{background:var(--accent);color:var(--accent-ink);border-color:transparent}
  button.btn.danger{background:var(--bad-bg);color:var(--bad);border-color:transparent}
  button.btn:disabled{opacity:.45;cursor:not-allowed}
  .check{display:flex;align-items:center;gap:8px;font-size:13.5px;color:var(--text)}
  .check input{width:16px;height:16px;accent-color:#12805c}
  .hint{font-size:12.5px;color:var(--muted);margin:8px 0 0}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{padding:9px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
  th{font-size:12px;color:var(--muted);font-weight:600;white-space:nowrap}
  td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
  tbody tr:hover{background:rgba(127,127,127,.06)}
  .tbl-wrap{max-height:420px;overflow:auto;border:1px solid var(--line);border-radius:12px}
  .tbl-wrap.empty{display:none}
  /* 미리보기 썸네일 그리드 — PC 5열 / 좁은 화면 3열, 눌러서 체크 */
  .pv-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px;margin-top:10px;max-height:620px;overflow:auto;padding:2px}
  @media (max-width:900px){.pv-grid{grid-template-columns:repeat(3,minmax(0,1fr))}}
  .pv-card{position:relative;border:1px solid var(--line);border-radius:12px;background:var(--card);padding:0;text-align:left;font:inherit;color:var(--text);cursor:pointer;overflow:hidden;transition:.12s}
  .pv-thumb{display:block;position:relative;padding-top:100%;background:var(--bg)}
  .pv-thumb img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:block}
  .pv-ph{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:11.5px;color:var(--muted);text-align:center;padding:6px}
  .pv-title{font-size:12.5px;line-height:1.35;padding:7px 8px 9px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:2.7em;word-break:break-all}
  .pv-mark{position:absolute;top:6px;right:6px;width:22px;height:22px;border-radius:999px;background:rgba(16,24,40,.5);color:#fff;font-size:12px;display:flex;align-items:center;justify-content:center;font-weight:700}
  .pv-card.on{border-color:#e5484d;box-shadow:inset 0 0 0 2px #e5484d}
  .pv-card.on .pv-thumb img,.pv-card.on .pv-thumb .pv-ph{opacity:.35}
  .pv-card.on .pv-title{opacity:.45}
  .pv-card.on .pv-mark{background:#e5484d}
  .muted{color:var(--muted)}
  .summary{font-size:13.5px;background:var(--bg);border:1px solid var(--line);border-radius:12px;padding:11px 13px;margin:10px 0 0}
  .summary b{font-weight:700}
  pre#log{margin:10px 0 0;background:var(--log-bg);color:var(--log-text);border-radius:12px;padding:14px;
        height:320px;overflow:auto;font:12px/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
        white-space:pre-wrap;word-break:break-all}
  pre#log:empty::before{content:"아직 로그가 없습니다. [자동 신청 시작]을 누르면 여기에 진행 상황이 흐릅니다.";color:#7c8794}
  .stat{display:grid;grid-template-columns:repeat(auto-fit,minmax(112px,1fr));gap:10px;margin-top:10px}
  .stat div{background:var(--bg);border:1px solid var(--line);border-radius:12px;padding:10px 12px}
  .stat span{display:block;font-size:11.5px;color:var(--muted)}
  .stat b{font-size:19px;font-variant-numeric:tabular-nums}
  .banner{display:none;border-radius:12px;padding:11px 13px;font-size:13px;margin-top:10px}
  .banner.show{display:block}
  .banner.err{background:var(--bad-bg);color:var(--bad)}
  .banner.info{background:var(--ok-bg);color:var(--ok)}
  /* 로그인 아이디 선택 팝업 */
  .modal-back{position:fixed;inset:0;background:rgba(16,24,40,.45);display:none;z-index:50;padding:18px;
        align-items:center;justify-content:center}
  .modal{background:var(--card);border:1px solid var(--line);border-radius:16px;box-shadow:var(--shadow);
        width:100%;max-width:520px;max-height:86vh;padding:18px;display:flex;flex-direction:column;overflow:auto}
  .modal h3{margin:0;font-size:16px;letter-spacing:-.1px}
  .modal h3:focus{outline:none}
  .modal .hint{margin:7px 0 0}
  .modal-list{display:flex;flex-direction:column;gap:8px;margin:14px 0;overflow:auto;flex:1 1 auto}
  .modal-list.acct-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;align-content:start}
  @media (max-width:520px){.modal-list.acct-grid{grid-template-columns:1fr}}
  .modal-list:empty::before{content:"저장된 아이디가 없습니다.";color:var(--muted);font-size:13px}
  button.acct{display:flex;align-items:center;gap:10px;width:100%;text-align:left;font:inherit;font-size:14px;
        color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:12px;
        padding:11px 12px;cursor:pointer;transition:.12s}
  button.acct:hover{border-color:var(--muted)}
  button.acct.on{border-color:var(--accent);outline:2px solid var(--accent);outline-offset:-1px;font-weight:600}
  button.acct .k{flex:0 0 auto;min-width:19px;height:19px;border-radius:6px;background:var(--line);color:var(--muted);
        font-size:11.5px;line-height:19px;text-align:center;font-variant-numeric:tabular-nums}
  button.acct.on .k{background:var(--accent);color:var(--accent-ink);font-weight:700}
  button.acct .who{flex:1 1 auto;word-break:break-all}
  .acct-grid button.acct .who{flex:1 1 auto;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;word-break:normal}
  .modal-foot{display:flex;flex-wrap:wrap;gap:8px;justify-content:space-between;
        border-top:1px solid var(--line);padding-top:12px}
  .acct-row{display:flex;align-items:center;gap:8px;justify-content:space-between;
        padding:8px 10px;border:1px solid var(--line);border-radius:10px;margin-bottom:6px}
  .acct-row .who{word-break:break-all;font-size:14px}
  .acct-row .acct-actions{display:flex;gap:6px;flex:0 0 auto}
  .acct-row .btn{padding:6px 10px;font-size:13px}
  .acct-row .ord{flex:0 0 auto;min-width:20px;height:20px;border-radius:999px;background:var(--accent);color:var(--accent-ink);font-size:11.5px;font-weight:700;line-height:20px;text-align:center;font-variant-numeric:tabular-nums}
  /* 계정별 참여율 — 퍼센트만 한눈에 보는 작은 칩 그리드 */
  .rate-chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
  .rate-chip{display:inline-flex;align-items:center;gap:4px;padding:4px 10px;border-radius:999px;
        font-size:12.5px;font-weight:600;border:1px solid var(--line);background:#f6f7f9;color:#3b4252}
  .rate-chip.ok{background:#e8f6ee;border-color:#b9e3c9;color:#1b7a43}
  .rate-chip.mid{background:#fff6e3;border-color:#f0d9a4;color:#8a6400}
  .rate-chip.low{background:#fdeaea;border-color:#f2c2c2;color:#a52525}
  .rate-chip.none{background:#f1f2f4;border-color:#e1e3e8;color:#6b7280}
  .modal.wide{max-width:980px}
  .acct-row{flex-wrap:wrap;justify-content:flex-start}
  .acct-row .who{flex:1 1 130px}
  .acct-row input[data-pw]{flex:1 1 120px;width:120px;min-width:0}
  .acct-row select{max-width:150px}
  .acct-row .check,.acct-row .rate-chip{white-space:nowrap}
  .acct-map{display:flex;align-items:center;gap:6px;flex-wrap:wrap;overflow-wrap:anywhere}
  @media(max-width:540px){.acct-row .who{flex-basis:100%}}
  /* v3.5 — 계정 선택 모달(이번 실행에 참여할 아이디 체크 · 참여율 · 계정 간 대기) · 아이디 관리에서 참여 열 제거 */
  /* v3.3 — 접힌 당첨 기록 · 탭 · 저장된 암호 목록 */
  button.win-head{display:flex;align-items:center;justify-content:space-between;gap:10px;width:100%;
        font:inherit;font-size:14px;font-weight:700;color:var(--text);background:transparent;border:0;
        padding:0;cursor:pointer;text-align:left}
  button.win-head .win-caret{color:var(--muted);font-size:12px;display:inline-block;transition:.15s}
  button.win-head[aria-expanded="true"] .win-caret{transform:rotate(90deg)}
  .win-body{margin-top:14px}
  .tabs{display:flex;gap:6px;margin:12px 0 10px}
  .tabs button{font:inherit;font-size:13px;font-weight:600;padding:8px 13px;border-radius:9px;cursor:pointer;
        border:1px solid var(--line);background:var(--bg);color:var(--muted)}
  .tabs button.on{background:var(--accent);color:var(--accent-ink);border-color:transparent}
  .cred-row{display:flex;align-items:center;gap:8px;justify-content:space-between;padding:8px 10px;
        border:1px solid var(--line);border-radius:10px;margin-bottom:6px}
  .cred-row .who{word-break:break-all;font-size:14px}
  .cred-row .btn{padding:6px 10px;font-size:13px}
  .cred-list:empty::before{content:"이 PC에 저장된 암호가 없습니다.";color:var(--muted);font-size:13px}
  footer{color:var(--muted);font-size:12px;text-align:center;margin-top:22px}
  @media (max-width:640px){.wrap{padding:16px 12px 48px}h1{font-size:18px}.card{padding:14px}
    .pills .btn{padding:9px 12px;font-size:13px} .modal{padding:14px} .modal.wide{max-width:100%}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>카카오 체험단 자동 신청<small>내 PC용 조종판 · 127.0.0.1 전용 · v<span id="ver">-</span></small></h1>
    <div class="pills">
      <span id="loginPill" class="pill"><i class="dot"></i>로그인 확인 중…</span>
      <button class="btn primary" id="btnLogin">🔑 로그인</button>
      <button class="btn" id="btnLogout">🚪 로그아웃</button>
      <button class="btn" id="btnBatch" title="이 PC에 암호가 저장된 계정을 차례로 로그인 → 참여 → 로그아웃">▶ 자동로그인 모두 참여</button>
    </div>
  </header>
  <p class="hint" style="margin:-8px 0 16px">한 화면에서 끝납니다 — ① [🔑 로그인]을 누르면 <b>저장된 암호가 있는 계정은 바로 로그인</b>되고, 없는 계정은 <b>비밀번호 입력창</b>이 뜹니다 → ② 기록할 담당자 열(닉네임과 비슷한 열은 자동 선택) → ③ [후보 목록 불러오기] → ④ [자동 신청 시작]. 여러 계정을 손대지 않고 한 번에 돌리려면 <b>[▶ 자동로그인 모두 참여]</b>.</p>

  <section class="card">
    <h2>카카오 로그인 아이디 <span class="muted" id="accountsNote" style="font-weight:400;text-transform:none;letter-spacing:0"></span></h2>
    <div class="row">
      <label class="field">저장된 아이디 (accounts.txt)
        <select id="loginId"><option value="">(확인 중…)</option></select>
      </label>
      <button class="btn" id="btnManageAccounts" type="button">🗂 아이디 · 비밀번호 관리</button>
    </div>
    <p class="hint" id="accountsHint">메모장(<code>accounts.txt</code>)에 <b>한 줄에 하나씩</b> 카카오 로그인 아이디를 적어 두면 여기서 골라 쓸 수 있습니다. <b>[🗂 아이디 · 비밀번호 관리]</b> 하나에 목록 추가·수정·삭제와 <b>메모장 편집</b>이 모두 들어 있습니다. <b>[🔑 로그인]</b>은 고른 아이디로 로그인하고, 저장된 암호가 없을 때만 비밀번호를 묻습니다.</p>
    <p class="hint" id="credHint" style="margin-top:-4px"></p>
    <div class="banner" id="accountsBanner"></div>
    <details class="admin" id="acctAdvanced">
      <summary>⚙ 고급 — 로그인 확인 · 직접 로그인 창</summary>
      <div class="row">
        <button class="btn" id="btnCheckLogin" type="button">로그인 확인</button>
        <button class="btn" id="btnLoginWindow" type="button">카카오 로그인 창 열기(직접 입력)</button>
        <span class="muted">5초마다 자동 확인합니다. 캡차·2단계 인증이 뜰 때만 직접 로그인 창을 쓰면 됩니다.</span>
      </div>
    </details>
  </section>

  <section class="card">
    <h2>노션 연동 <span class="muted" id="notionSavedNote" style="font-weight:400;text-transform:none;letter-spacing:0"></span></h2>
    <div class="row">
      <span id="notionPill" class="pill"><i class="dot"></i>확인 중…</span>
      <label class="field">이번에 기록할 담당자 열
        <span style="display:flex;gap:6px;align-items:center">
          <select id="column"><option value="">(불러오는 중)</option></select>
          <button class="btn" id="btnReloadCols" type="button" title="노션에서 열 목록을 다시 읽어 옵니다">↻ 새로고침</button>
        </span>
      </label>
    </div>
    <p class="hint" id="columnHint">노션 토큰·DB ID 는 <b>한 번 저장하면 다시 묻지 않습니다.</b> 이번 실행에서 <b>어느 담당자 열에 기록할지</b>만 고르면 됩니다. 고른 열은 다음 실행의 기본값으로 기억됩니다. <b>카카오 로그인 계정 이름(닉네임)과 비슷한 담당자 열은 자동으로 골라집니다.</b></p>
    <div class="row">
      <button class="btn" id="btnNotionStats" type="button">📊 계정별 참여율</button>
      <span class="muted" id="statsNote">진행 중 행 기준 · 누르면 낮은 순서로 팝업</span>
    </div>
    <div class="banner" id="columnBanner"></div>
    <details class="admin" id="notionAdmin">
      <summary>⚙ 설정 변경 (토큰·DB ID — 처음 한 번만 / 거의 쓸 일 없음)</summary>
      <div class="row">
        <label class="field">노션 API 토큰 <span class="muted">(바꿀 때만)</span>
          <input type="password" id="tokenNew" autocomplete="off" spellcheck="false" placeholder="ntn_…">
        </label>
        <label class="field">DB ID <span class="muted">(안 넣어도 됨 · 토큰으로 자동 찾기)</span>
          <input type="text" id="dbNew" autocomplete="off" spellcheck="false" placeholder="비워 두면 자동 · 노션 주소도 됨">
        </label>
        <button class="btn" id="btnSaveNotion">저장</button>
        <button class="btn danger" id="btnNotionOff">노션 기록 끄기</button>
      </div>
      <div class="row">
        <label class="field">연결된 DB <span class="muted">(여러 개면 여기서 바꿈)</span>
          <select id="dbSelect"><option value="">(아직 없음)</option></select>
        </label>
        <button class="btn" id="btnReloadDbs" type="button">↻ DB 목록</button>
      </div>
      <p class="hint">토큰만 넣고 저장해도 됩니다 — DB ID 칸을 비우면 이 토큰(API 연결)에 연결된 노션 DB 를 찾아 담당자 열이 있는 DB 를 자동으로 고릅니다. 여러 개면 [연결된 DB]에서 바꿀 수 있습니다. 주소를 붙여넣어도 ID 만 자동 추출합니다. 토큰은 이 PC 의 <code>notion_secret.json</code> 에만 저장되고 화면·로그로는 나오지 않습니다.</p>
      <div class="banner" id="adminBanner"></div>
    </details>
    <p class="hint" id="columnModeHint">1번 모드는 이 열이 비어 있는 노션 행만 신청합니다(노션에 없는 신규 상품은 제외).</p>
  </section>

  <section class="card">
    <h2>실행 설정</h2>
    <div class="row">
      <label class="check"><input type="checkbox" id="stepApply" checked>① 체험단 응모</label>
      <label class="check"><input type="checkbox" id="stepWish" checked>② 위시리스트 해제</label>
      <label class="check"><input type="checkbox" id="stepWin" checked>③ 당첨 확인</label>
    </div>
    <p class="hint">체크한 단계만 위 순서대로 한 번에 실행합니다. 응모는 후보 목록을 불러온 뒤 실행하세요.</p>
    <div class="row" id="applySettings">
      <div class="seg" id="modeSeg">
        <button data-mode="notion" class="on">노션 미체크 목록 (신청 안 한 것만)</button>
        <button data-mode="list">카카오 전체 중 신청 안 한 것 (인기순 등)</button>
      </div>
      <label class="field">신청 개수 <span class="muted">(0 = 있는 것 전부)</span>
        <input type="number" id="limit" value="100" min="0" max="9999">
      </label>
      <div class="seg chips" id="limitChips">
        <button data-limit="50">50개</button>
        <button data-limit="100" class="on">100개</button>
        <button data-limit="200">200개</button>
        <button data-limit="0">전체</button>
      </div>
      <label class="field">정렬
        <select id="sort">
          <option value="popular">인기순</option>
          <option value="deadline">마감임박순</option>
        </select>
      </label>
    </div>
    <div class="row">
      <label class="field">[신청 완료하기] 직전 대기(초)
        <input type="number" id="delayMin" value="5" min="0" max="60" step="0.5">
      </label>
      <label class="field">~ 최대
        <input type="number" id="delayMax" value="7" min="0" max="60" step="0.5">
      </label>
      <label class="check"><input type="checkbox" id="wish" checked>친구공개 위시 담기</label>
      <label class="check"><input type="checkbox" id="unknown">카테고리 미확인도 포함</label>
      <label class="check" id="notionAllWrap"><input type="checkbox" id="notionAll">제외 카테고리까지 포함</label>
    </div>
    <p class="hint">개수는 그때그때 바꾸면 됩니다(0 또는 [전체] = 지금 대상 전부). 실제 신청은 [자동 신청 시작]을 눌러야 시작됩니다.</p>
  </section>

  <section class="card">
    <h2>실행</h2>
    <p class="hint" id="batchGapMoved">계정 간 대기(쉬는 시간)는 <b>[▶ 자동로그인 모두 참여]</b>를 누르면 나오는 <b>아이디 선택 창</b>에서 아이디와 함께 정합니다.</p>
    <div class="row">
      <button class="btn primary" id="btnStart">자동 신청 시작</button>
      <button class="btn danger" id="btnStop" disabled>중단</button>
      <span id="runPill" class="pill"><i class="dot"></i>대기 중</span>
    </div>
    <div class="row">
      <label class="check"><input type="checkbox" id="alarmOn" checked>🔔 완료 알람</label>
      <label class="check"><input type="checkbox" id="alarmSound" checked>🔊 알림음</label>
      <span id="alarmPill" class="pill"><i class="dot"></i>알람 권한 확인 중…</span>
      <button class="btn" id="btnAlarmPerm" type="button">🔔 알람 권한 허용</button>
    </div>
    <p class="hint">작업이 끝나면 <b>크롬 알림</b>(제목: 카카오 체험단 신청 완료 / 작업 종료 · 성공·스킵·실패 건수)으로 알려 드립니다. 알림을 처음 쓰려면 <b>[알람 권한 허용]</b>을 한 번 누르세요. 알림이 막혀 있으면 짧은 알림음과 탭 제목 점멸로도 알려 줍니다.</p>
    <div class="banner" id="runBanner"></div>
    <pre id="log"></pre>
    <div class="stat" id="runStat" style="display:none">
      <div><span>성공</span><b id="sOk">0</b></div>
      <div><span>스킵</span><b id="sSkip">0</b></div>
      <div><span>실패</span><b id="sFail">0</b></div>
      <div><span>노션 기록</span><b id="sNotion">0</b></div>
      <div><span>위시 삭제</span><b id="sWish">–</b></div>
      <div><span>당첨</span><b id="sWin">–</b></div>
    </div>
  </section>

  <section class="card" id="batchCard" style="display:none">
    <h2>▶ 계정별 일괄 참여 결과 <span class="muted" id="batchNote" style="font-weight:400;text-transform:none;letter-spacing:0"></span></h2>
    <div class="summary" id="batchSummary"></div>
    <div class="tbl-wrap" id="batchTblWrap" style="margin-top:10px">
      <table>
        <thead><tr><th>계정</th><th>로그인</th><th class="num">성공</th><th class="num">스킵</th><th class="num">실패</th><th class="num">위시</th><th class="num">당첨</th><th>비고</th></tr></thead>
        <tbody id="batchTblBody"></tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <h2>위시 정리 <span class="muted" style="font-weight:400;text-transform:none;letter-spacing:0">· 발표 끝난 체험단 위시 정리</span></h2>
    <div class="row">
      <button class="btn primary" id="btnWishPreview">🧹 발표 완료 위시 정리</button>
      <button class="btn danger" id="btnWishConfirm" disabled>선택 항목 위시에서 삭제</button>
      <span id="wishPill" class="pill"><i class="dot"></i>대기 중</span>
    </div>
    <p class="hint">노션 현황표에 <b>없는</b> 위시 = 이미 마감·발표가 끝나 노션에서 지워진 품목입니다. 먼저 <b>[🧹 발표 완료 위시 정리]</b>로 <b>조회만</b> 하고 목록을 확인한 뒤 [선택 항목 위시에서 삭제]를 눌러야 실제로 지웁니다. 노션 조회가 실패하거나 행이 너무 적으면 안전을 위해 멈춥니다. 지금 모집 중인 체험단(노션에 아직 안 적힌 신규 상품)은 지우지 않고 보존합니다.</p>
    <div class="banner" id="wishBanner"></div>
    <p class="hint">실행 설정에서 위시리스트 해제를 체크하면 확인 없이 자동 삭제합니다. [🧹 발표 완료 위시 정리] 버튼으로는 미리보기 후 삭제할 수 있습니다.</p>
    <div class="summary" id="wishSummary" style="display:none"></div>
    <div class="tbl-wrap empty" id="wishTblWrap">
      <table>
        <thead><tr><th class="num">#</th><th>상품명</th><th class="num">상품 ID</th><th>판단</th></tr></thead>
        <tbody id="wishTblBody"></tbody>
      </table>
    </div>
    <pre id="wishLog" style="display:none"></pre>
  </section>

  <section class="card">
    <button type="button" class="win-head" id="winToggle" aria-expanded="false" aria-controls="winBody">
      <span>🏆 당첨 기록 <span class="muted" id="winCount" style="font-weight:400">(–)</span></span>
      <span class="win-caret" aria-hidden="true">▸</span>
    </button>
    <div class="win-body" id="winBody" hidden>
      <div class="row">
        <label class="field">계정
          <select id="winAccount"><option value="">전체 계정</option></select>
        </label>
        <label class="check"><input type="checkbox" id="winReviewOnly"> 후기 미작성만</label>
        <button class="btn" id="btnReloadWinners" type="button">↻ 당첨 기록 새로고침</button>
        <span class="muted" id="winUpdated"></span>
      </div>
      <div class="summary" id="winSummary" style="display:none"></div>
      <div class="tbl-wrap empty" id="winTblWrap">
        <table>
          <thead><tr><th>계정</th><th>상품명</th><th>브랜드</th><th class="num">배송예정</th><th class="num">후기마감</th><th>확인시각</th><th>후기 작성</th></tr></thead>
          <tbody id="winTblBody"></tbody>
        </table>
      </div>
      <p class="hint" id="winNote">③ 당첨 확인을 실행하면 <b>계정별로</b> 여기에 쌓입니다(<code>kakao_winners.json</code>). 상품명을 누르면 신청 상세가 열립니다. 배송예정·후기마감은 <b>한국 시간</b> 기준 날짜로 보여 줍니다.</p>
    </div>
  </section>

  <section class="card">
    <h2>미리보기 <span class="muted" style="font-weight:400;text-transform:none;letter-spacing:0">· 맨 마지막 단계</span></h2>
    <div class="row">
      <button class="btn primary" id="btnPreview">후보 목록 불러오기</button>
      <span class="muted" id="previewState">아직 불러오지 않았습니다.</span>
    </div>
    <p class="hint" id="pvRestoreNote" aria-live="polite" hidden></p>
    <div class="summary" id="previewSummary" style="display:none"></div>
    <div class="row" id="pvBar" style="margin-top:10px">
      <button class="btn" id="btnPvDelete" disabled>🗑️ 선택한 0건 삭제</button>
      <button class="btn" id="btnPvClear" disabled>선택 해제</button>
      <button class="btn" id="btnPvExcluded" type="button">↩ 제외 목록 (0)</button>
      <span class="muted" id="pvNote" aria-live="polite"></span>
    </div>
    <div class="pv-grid" id="pvGrid"></div>
    <p class="hint" id="pvEmpty" style="display:none">표시할 후보가 없습니다.</p>
  </section>

  <footer>이 화면은 이 PC 안에서만 열립니다 · 외부 전송 없음 · <span id="foot">표준 라이브러리만 사용</span></footer>
</div>

<div class="modal-back" id="excludedModal" role="dialog" aria-modal="true" aria-labelledby="excludedModalTitle">
  <div class="modal">
    <h3 id="excludedModalTitle">↩ 미리보기에서 뺀 상품 되돌리기</h3>
    <p class="hint" style="margin-top:0">[🗑️ 선택한 N건 삭제]로 뺀 상품입니다. [복원]을 누르면 제외 목록에서 빠지고, 다음 [후보 목록 불러오기]부터 다시 나옵니다. 노션에서 archived 처리된 행은 자동으로 되살리지 않습니다(다시 신청하면 새 행이 만들어집니다).</p>
    <p class="hint" id="excludedNote" aria-live="polite"></p>
    <div class="modal-list" id="excludedList"></div>
    <div class="banner" id="excludedBanner" aria-live="polite"></div>
    <div class="modal-foot">
      <button class="btn" id="btnExcludedRestoreAll" type="button" disabled>전체 복원</button>
      <button class="btn danger" id="btnExcludedClear" type="button" disabled>목록 비우기(초기화)</button>
      <button class="btn" id="btnExcludedClose" type="button">닫기</button>
    </div>
  </div>
</div>

<!-- 로그인 아이디 선택 팝업: 고급의 [카카오 로그인 창 열기]를 누르면 저장된 아이디를 여기서 고른다 -->
<div class="modal-back" id="loginModal" role="dialog" aria-modal="true" aria-labelledby="loginModalTitle">
  <div class="modal">
    <h3 id="loginModalTitle" tabindex="-1">카카오 로그인 창 — 아이디 선택
      <span class="muted" id="loginModalCount" style="font-weight:400;font-size:13px"></span></h3>
    <p class="hint">클릭하거나 <b>↑</b>/<b>↓</b> 이동 · <b>1~9</b> 바로 선택 · <b>Enter</b> 열기 · <b>Esc</b> 닫기. 고른 아이디는 로그인 창 아이디 칸에 미리 채워지고 커서는 비밀번호 칸으로 갑니다.</p>
    <div class="modal-list acct-grid" id="loginModalList"></div>
    <div class="modal-foot">
      <button class="btn" id="btnLoginManage" type="button">🗂 아이디 · 비밀번호 관리</button>
      <button class="btn" id="btnLoginNoId" type="button">(아이디 입력 없이 그냥 열기)</button>
      <button class="btn" id="btnLoginModalClose" type="button">닫기</button>
    </div>
  </div>
</div>

<!-- 로그인 팝업: 저장된 암호가 없는 계정만 여기서 비밀번호를 받는다 -->
<div class="modal-back" id="autoModal" role="dialog" aria-modal="true" aria-labelledby="autoModalTitle">
  <div class="modal">
    <h3 id="autoModalTitle" tabindex="-1">🔑 로그인 — 비밀번호 입력</h3>
    <p class="hint">아이디·비밀번호를 채우고 로그인 버튼까지 누릅니다. 캡차·2단계 인증·다른 기기 확인이 뜨면 <b>자동으로 넘기지 않고</b> 열린 창을 앞에 보여 주며 멈춥니다.</p>
    <p class="hint" id="loginBranch" style="margin-top:-2px"></p>
    <div class="row">
      <label class="field">카카오 아이디
        <select id="autoLoginId"><option value="">(아이디 없음)</option></select>
      </label>
      <label class="field">비밀번호 <span class="muted" id="autoPwNote"></span>
        <input type="password" id="autoPassword" autocomplete="current-password" spellcheck="false" placeholder="비밀번호">
      </label>
    </div>
    <label class="check" style="margin-top:6px">
      <input type="checkbox" id="autoSave"> 이 PC에만 암호화 저장 (Windows DPAPI · 기본: 저장 안 함)
    </label>
    <p class="hint">저장하면 프로그램 폴더의 <code>credentials.dat</code> 하나에 <b>계정별로</b> DPAPI(이 PC·이 윈도우 계정 전용) 암호문으로만 남습니다. 저장한 계정은 다음부터 [🔑 로그인] 한 번으로 끝나고, [▶ 자동로그인 모두 참여]가 이 계정들을 차례로 돌립니다. 평문·클라우드·깃허브로는 가지 않으며 화면·로그에도 비밀번호를 남기지 않습니다(●●●●).</p>
    <div class="banner" id="autoBanner"></div>
    <div class="modal-foot">
      <span class="muted" id="autoFootNote"></span>
      <span style="display:flex;gap:8px">
        <button class="btn primary" id="btnAutoRun" type="button">로그인</button>
        <button class="btn" id="btnAutoClose" type="button">닫기</button>
      </span>
    </div>
  </div>
</div>

<!-- 아이디 관리 팝업: 목록 추가·수정·삭제 + 메모장 편집 + 저장된 암호 삭제 -->
<div class="modal-back" id="acctModal" role="dialog" aria-modal="true" aria-labelledby="acctModalTitle">
  <div class="modal wide">
    <h3 id="acctModalTitle" tabindex="-1">🗂 아이디 · 비밀번호 관리</h3>
    <p class="hint">여기서 고친 내용은 <code>accounts.txt</code> 에 바로 저장됩니다(이 PC에만 · 깃허브에 올라가지 않음).</p>
    <div class="tabs" role="tablist">
      <button type="button" id="tabAcctList" class="on" role="tab">목록</button>
      <button type="button" id="tabAcctNote" role="tab">메모장 편집</button>
    </div>
    <div id="paneAcctList">
      <div class="row">
        <span id="participateCount" class="muted"></span>
        <button class="btn" id="btnAcctStats" type="button">🔄 참여율 새로고침</button>
        <span id="acctStatsNote" class="muted" aria-live="polite"></span>
      </div>
      <div class="modal-list" id="acctModalList"></div>
      <div class="row" style="margin-top:10px">
        <label class="field">표시명·메모 <span class="muted">(선택)</span>
          <input type="text" id="acctLabel" maxlength="40" placeholder="예) 엄마" autocomplete="off" spellcheck="false">
        </label>
        <label class="field">카카오 아이디
          <input type="text" id="acctValue" maxlength="120" placeholder="예) mom@kakao.com" autocomplete="off" spellcheck="false">
        </label>
        <button class="btn primary" id="btnAcctSave" type="button">추가</button>
        <button class="btn" id="btnAcctCancelEdit" type="button" style="display:none">수정 취소</button>
      </div>
      <div class="row" style="margin-top:8px">
        <button class="btn" id="btnReloadAccounts" type="button">↻ 메모장 불러오기</button>
        <span class="muted">윈도우 메모장에서 직접 고쳤을 때 누르세요.</span>
      </div>
    </div>
    <div id="paneAcctNote" style="display:none">
      <p class="hint" style="margin-top:0">한 줄에 하나씩: <code>아이디</code> 또는 <code>별명 | 아이디</code> · <code>#</code> 뒤는 주석으로 무시합니다.</p>
      <textarea id="accountsText" spellcheck="false" rows="10" placeholder="예)&#10;myid@kakao.com&#10;엄마 | mom@kakao.com&#10;나 | 010-1234-5678"></textarea>
      <div class="row" style="margin-top:10px">
        <button class="btn primary" id="btnSaveAccounts" type="button">메모장에 저장</button>
        <span class="muted" id="accountsEditState"></span>
      </div>
      <p class="hint">저장할 때 이전 내용은 <code>accounts.txt.bak</code> 로 1부 백업됩니다.</p>
    </div>
    <p class="hint" id="credListHeading" hidden style="margin:14px 0 6px"><b>아이디 목록 밖에 저장된 암호</b> <span class="muted" id="credListNote"></span></p>
    <div class="cred-list" id="credList"></div>
    <div class="banner" id="acctBanner"></div>
    <div class="modal-foot">
      <span class="muted" id="acctModalNote"></span>
      <button class="btn" id="btnAcctClose" type="button">닫기</button>
    </div>
  </div>
</div>

<div class="modal-back" id="batchModal" role="dialog" aria-modal="true" aria-labelledby="batchModalTitle">
  <div class="modal wide">
    <h3 id="batchModalTitle">▶ 자동로그인 모두 참여 — 이번에 참여할 아이디</h3>
    <p class="hint" style="margin-top:0">이 PC에 비밀번호가 저장된 아이디만 고를 수 있습니다. <b>체크한 아이디만</b> 이번 실행에 참여합니다.</p>
    <p class="hint">체크한 순서대로 번호(1, 2, 3…)가 붙고, 그 순서대로 실행합니다. 순서를 바꾸려면 체크를 풀었다가 다시 체크하세요.</p>
    <div class="row">
      <button class="btn" id="batchPickAll" type="button">전체 선택</button>
      <button class="btn" id="batchPickNone" type="button">전체 해제</button>
      <span id="batchPickCount" class="muted"></span>
    </div>
    <div class="modal-list" id="batchAcctList"></div>
    <p class="hint" id="batchOrderNote"></p>
    <p class="hint" id="batchStepsNote"></p>
    <div class="row">
      <label class="field">계정 간 대기
        <input id="modalGap" type="number" min="0" max="60" value="6" step="0.5">
      </label>
      <label class="field">단위
        <select id="modalGapUnit"><option value="min">분</option><option value="sec">초</option></select>
      </label>
    </div>
    <p class="hint" id="batchGapHint">= 360초 · 아이디 하나가 끝나고(로그아웃) 다음 아이디로 로그인하기 전에 쉽니다.</p>
    <p class="hint" id="batchEstimate"></p>
    <div class="banner" id="batchStartBanner"></div>
    <div class="modal-foot">
      <button class="btn" id="btnBatchCancel" type="button">취소</button>
      <button class="btn primary" id="btnBatchStart" type="button">선택한 계정으로 참여 시작</button>
    </div>
  </div>
</div>

<!-- 계정별 참여율 팝업: 퍼센트 낮은 계정부터 -->
<div class="modal-back" id="statsModal" role="dialog" aria-modal="true" aria-labelledby="statsModalTitle">
  <div class="modal">
    <h3 id="statsModalTitle" tabindex="-1">📊 계정별 참여율 <span class="muted" id="statsModalNote" style="font-weight:400;font-size:13px"></span></h3>
    <p class="hint">진행 중 행 기준 · <b>퍼센트가 낮은 계정부터</b> 보여 줍니다. 열 때마다 노션에서 새로 읽습니다.</p>
    <div class="modal-list" id="statsList" style="flex:none"></div>
    <div class="banner" id="statsBanner"></div>
    <div class="modal-foot">
      <span class="muted" id="statsFoot"></span>
      <span style="display:flex;gap:8px">
        <button class="btn" id="btnStatsRefresh" type="button">↻ 새로고침</button>
        <button class="btn" id="btnStatsClose" type="button">닫기</button>
      </span>
    </div>
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);
const COLUMN_HINT_DEFAULT = "노션 토큰·DB ID 는 <b>한 번 저장하면 다시 묻지 않습니다.</b> 이번 실행에서 <b>어느 담당자 열에 기록할지</b>만 고르면 됩니다. 고른 열은 다음 실행의 기본값으로 기억됩니다.";
let mode = "notion";
let logSince = 0, logBusy = false;   /* logBusy: 1.2초 폴링과 즉시 호출이 겹쳐 같은 줄을 두 번 붙이지 않게 */
let busy = false;
const LOGIN_ID_KEY = "kt_login_id";      /* 마지막으로 고른 로그인 아이디 */
const ALARM_KEY = "kt_alarm_on";         /* 완료 알람 켜짐(기본 켜짐) */
const SOUND_KEY = "kt_alarm_sound";      /* 알림음 켜짐 */
const WIN_OPEN_KEY = "kt_winners_open";  /* 당첨 기록 펼침(기본: 접힘) */

function esc(s){ return String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }

/* 개수 입력값: 빈칸 = 기본 100, 0 이하 = 전체(0) */
function limitVal(){
  const raw = String($("limit").value ?? "").trim();
  if(raw === "") return 100;
  const n = Number(raw);
  if(!Number.isFinite(n)) return 100;
  return n > 0 ? Math.floor(n) : 0;
}

function syncLimitChips(){
  const v = limitVal();
  [...$("limitChips").children].forEach(b => b.classList.toggle("on", Number(b.dataset.limit) === v));
}

async function api(path, body){
  const opt = body === undefined ? {} : {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)};
  const res = await fetch(path, opt);
  return await res.json();
}

function setPill(el, cls, text){
  el.className = "pill " + (cls || "");
  el.innerHTML = '<i class="dot"></i>' + esc(text);
}

function banner(el, text, kind){
  if(!text){ el.className = "banner"; el.textContent = ""; el.dataset.kind = ""; return; }
  el.className = "banner show " + (kind || "info");
  el.textContent = text;
  el.dataset.kind = kind || "info";
}

function lsGet(key, def){
  try{ const v = localStorage.getItem(key); return v === null ? def : v; }catch(e){ return def; }
}
function lsSet(key, val){
  try{ localStorage.setItem(key, val); }catch(e){ /* 저장이 막혀도 화면은 그대로 쓴다 */ }
}

/* ── 계정 메모장(accounts.txt) ──────────────────────── */
let accounts = [];

function renderAccounts(r){
  const previous = new Map(accounts.map(a => [a.account, a]));
  accounts = ((r && r.accounts) || []).map(a => ({...previous.get(a.account), ...a}));
  const sel = $("loginId");
  const saved = lsGet(LOGIN_ID_KEY, null);
  const known = accounts.some(a => a.account === (saved || ""));
  const opts = [];
  if(saved !== null && saved !== "" && !known)
    opts.push(`<option value="${esc(saved)}">${esc(saved)} (메모장에 없음)</option>`);
  accounts.forEach(a => opts.push(`<option value="${esc(a.account)}">${esc((a.label ? a.label + " · " : "") + a.account)}</option>`));
  opts.push(`<option value="">(아이디를 미리 채우지 않음)</option>`);
  sel.innerHTML = opts.join("");
  /* 마지막으로 고른 아이디 → 없으면 첫 번째 → 없으면 미리 채우지 않음 */
  let pick = saved === null || saved === "" ? (accounts.length ? accounts[0].account : "") : saved;
  sel.value = pick;
  if(sel.value !== pick) sel.value = "";
  const name = (r && r.name) || "accounts.txt";
  $("accountsNote").textContent = (r && r.exists) ? `· ${accounts.length}개 · ${name}` : `· ${name} 없음`;
  sel.title = (r && r.exists)
    ? `${name} 에서 읽은 아이디 ${accounts.length}개`
    : `${name} 이 아직 없습니다 — [📝 메모장 편집]으로 만들어 저장하세요`;
}

async function loadAccounts(quiet){
  let r;
  try{ r = await api("/api/accounts"); }catch(e){
    if(!quiet) banner($("accountsBanner"), "메모장을 불러오지 못했습니다(조종판과의 연결 확인).", "err");
    return;
  }
  if(!r.ok){ banner($("accountsBanner"), r.error || "메모장을 읽지 못했습니다.", "err"); return; }
  renderAccounts(r);
  $("accountsText").value = r.text || "";
  if(!quiet){
    banner($("accountsBanner"), r.exists
      ? `메모장에서 아이디 ${r.count}개를 불러왔습니다. (${r.name || "accounts.txt"})`
      : "accounts.txt 가 아직 없습니다. [📝 메모장 편집]으로 아이디를 적고 저장하면 다음부터 골라 쓸 수 있습니다.", "info");
  }
}

/* ── 아이디 관리 팝업(추가·수정·삭제) ─────────────── */
let acctOriginal = "";

function resetAcctForm(){
  acctOriginal = "";
  $("acctLabel").value = "";
  $("acctValue").value = "";
  $("btnAcctSave").textContent = "추가";
  $("btnAcctCancelEdit").style.display = "none";
}

let acctColumns = [], acctStats = new Map(), acctWrite = false, acctRevision = 0;

function acctMapping(a){
  const id = esc(a.account);
  const counts = acctStats.get(a.column);
  const rate = a.column && counts?.pct != null
    ? `${Number(counts.pct)}% (${Number(counts.checked)}/${Number(counts.total)})` : "–";
  const title = counts ? `체크 ${Number(counts.checked)} / 대상 ${Number(counts.total)}행` : "참여율 미집계";
  const choices = acctColumns.map(column => `<option value="${esc(column)}">${esc(column)}</option>`).join("");
  return `<span class="acct-map">
    ${a.column ? `<span>${esc(a.column)}</span><button class="btn" type="button" data-unmap="${id}">연결 해제</button>`
      : `<select data-map="${id}" aria-label="노션 열 선택"><option value="">(노션 열 선택)</option>${choices}</select>`}
    <span class="rate-chip ${rateClass(counts?.pct)}" title="${title}">${rate}</span>
  </span>`;
}

function renderAcctModal(){
  const list = $("acctModalList");
  const rowValues = new Map(Array.from(list.querySelectorAll("[data-pw]"), input => [input.dataset.pw, input.value]));
  const active = document.activeElement;
  const focused = active?.dataset.pw;
  renderCredList();
  $("acctModalNote").textContent = accounts.length ? `저장된 아이디 ${accounts.length}개` : "저장된 아이디가 없습니다";
  $("participateCount").textContent = `암호 저장됨 ${accounts.filter(a => a.saved).length}개`;
  list.innerHTML = accounts.map(a => {
    const id = esc(a.account);
    return `<div class="acct-row">
      <span class="who">${a.label ? `<b>${esc(a.label)}</b> · ` : ""}${id}</span>
      <input type="password" data-pw="${id}" autocomplete="new-password" aria-label="${id} 비밀번호"
             placeholder="${a.saved ? "•••••• 저장됨" : "비밀번호"}">
      <label class="check"><input type="checkbox" data-save="${id}" ${a.saved ? "checked" : ""}>저장</label>
      ${acctMapping(a)}
      <span class="acct-actions">
        <button type="button" class="btn" data-edit="${id}">수정</button>
        <button type="button" class="btn danger" data-del="${id}">삭제</button>
      </span>
    </div>`;
  }).join("");
  list.querySelectorAll("[data-pw]").forEach(input => {
    input.value = rowValues.get(input.dataset.pw) || "";
    if(input.dataset.pw === focused) input.focus();
  });
}

function selectedAccounts(){
  return accounts.filter(a => a.saved && a.selected);
}

async function loadAcctStats(refresh){
  const revision = acctRevision;
  $("btnAcctStats").disabled = true;
  $("acctStatsNote").textContent = "참여율 조회 중…";
  try{
    const r = await api("/api/notion-stats", {refresh});
    const stats = r.stats || r;
    acctColumns = r.account_columns || [];
    acctStats = new Map((stats.columns || []).map(column => [column.name, column]));
    if(revision === acctRevision){
      const rows = new Map((r.accounts || []).map(row => [row.account, row]));
      accounts.forEach(a => {
        const row = rows.get(a.account);
        if(row) Object.assign(a, {column: row.column, column_source: row.column_source});
      });
    }
    const time = (stats.as_of || "").slice(11, 16);
    $("acctStatsNote").textContent = stats.ok
      ? `대상 ${stats.target}행${time ? " · " + time + " 기준" : ""}`
      : stats.error || "참여율을 조회하지 못했습니다.";
    renderAcctModal();
    if($("batchModal").style.display === "flex") renderBatchPick();
  }catch(e){
    $("acctStatsNote").textContent = "참여율을 조회하지 못했습니다.";
  }finally{
    $("btnAcctStats").disabled = false;
  }
}

async function openAcctModal(){
  if(modalOpen) closeLoginModal();
  $("acctModal").style.display = "flex";
  resetAcctForm();
  setAcctTab("list");
  banner($("acctBanner"), "", "");
  await loadAccounts(true);
  renderAcctModal();
  refreshStatus().then(renderCredList);
  loadAcctStats(false);
  $("acctValue").focus();
}

function closeAcctModal(){
  $("acctModalList").querySelectorAll("[data-pw]").forEach(input => { input.value = ""; });
  $("acctModal").style.display = "none";
}

async function changeAcctOption(path, payload, apply){
  if(acctWrite){ renderAcctModal(); return; }
  acctWrite = true;
  try{
    const r = await api(path, payload);
    if(!r.ok) throw new Error(r.error || "변경 내용을 저장하지 못했습니다.");
    acctRevision++;
    await apply(r);
  }catch(e){
    banner($("acctBanner"), e.message || "조종판과의 연결을 확인해 주세요.", "err");
    renderAcctModal();
  }finally{
    acctWrite = false;
  }
}

function setAcctPassword(id, input, checked){
  const account = accounts.find(a => a.account === id);
  if(!account) return;
  if(checked && !input.value){
    banner($("acctBanner"), "저장할 비밀번호를 입력해 주세요.", "err");
    renderAcctModal();
    return;
  }
  if(!checked && !confirm(`'${id}'의 저장된 비밀번호를 삭제할까요?`)){
    renderAcctModal();
    return;
  }
  const payload = checked ? {login_id: id, password: input.value} : {login_id: id};
  changeAcctOption(checked ? "/api/credentials-save" : "/api/credentials-delete", payload, async () => {
    $("acctModalList").querySelectorAll("[data-pw]").forEach(current => {
      if(current.dataset.pw === id && (!checked || current.value === payload.password)) current.value = "";
    });
    await loadAccounts(true);
    renderAcctModal();
    banner($("acctBanner"), checked ? "이 PC에 비밀번호를 암호화해 저장했습니다." : "저장된 비밀번호를 삭제했습니다.", "info");
    refreshStatus().then(renderCredList);
  });
}

function setAcctMapping(id, column, element){
  changeAcctOption("/api/account-column", {account: id, column}, r => {
    const a = accounts.find(row => row.account === id);
    if(!a) return;
    a.column = r.column || null;
    a.column_source = r.column ? "manual" : null;
    const mapping = element.closest(".acct-map");
    if(mapping?.isConnected) mapping.outerHTML = acctMapping(a);
    else renderAcctModal();
    banner($("acctBanner"), r.warning || (r.column ? "노션 열을 연결했습니다." : "노션 열 연결을 해제했습니다."), "info");
  });
}

/* 목록 / 메모장 편집 탭 */
function setAcctTab(which){
  const list = which !== "note";
  $("paneAcctList").style.display = list ? "block" : "none";
  $("paneAcctNote").style.display = list ? "none" : "block";
  $("tabAcctList").classList.toggle("on", list);
  $("tabAcctNote").classList.toggle("on", !list);
  if(!list){ try{ $("accountsText").focus(); }catch(e){} }
}

/* 이 PC에 저장된 암호(아이디별) — credentials.dat 는 아이디만 보여 준다 */
function credIds(){
  return ((credState && credState.ids) || []).map(x => String(x));
}

function renderCredList(){
  const listed = new Set(accounts.map(a => a.account.toLowerCase()));
  const ids = credIds().filter(id => !listed.has(id.toLowerCase()));
  $("credListHeading").hidden = !ids.length;
  $("credListNote").textContent = ids.length ? `· ${ids.length}개` : "";
  $("credList").innerHTML = ids.map(id =>
    '<div class="cred-row"><span class="who">' + esc(id) + '</span>'
    + '<button type="button" class="btn danger" data-cred="' + esc(id) + '">암호 삭제</button></div>').join("");
}

async function deleteCred(id){
  if(!confirm(`'${id}' 의 저장된 암호를 지울까요?\n(카카오 로그인 세션은 그대로 — 다음 [🔑 로그인] 때 비밀번호를 다시 묻습니다)`)) return;
  const r = await api("/api/credentials-delete", { login_id: id });
  banner($("acctBanner"), r.ok ? (r.detail || "저장된 암호를 지웠습니다.") : (r.error || "지우지 못했습니다."),
    r.ok ? "info" : "err");
  await refreshStatus();
  renderCredList();
}

function editAcct(account){
  const row = accounts.find(a => a.account === account);
  if(!row) return;
  acctOriginal = row.account;
  $("acctLabel").value = row.label || "";
  $("acctValue").value = row.account;
  $("btnAcctSave").textContent = "수정 저장";
  $("btnAcctCancelEdit").style.display = "inline-flex";
  try{ $("acctValue").focus(); }catch(e){}
}

async function saveAcct(){
  const label = $("acctLabel").value.trim();
  const account = $("acctValue").value.trim();
  if(!account){ banner($("acctBanner"), "카카오 아이디를 입력해 주세요.", "err"); return; }
  const btn = $("btnAcctSave");
  btn.disabled = true;
  try{
    const r = acctOriginal
      ? await api("/api/accounts-update", { original: acctOriginal, label, account })
      : await api("/api/accounts-add", { label, account });
    if(!r.ok){ banner($("acctBanner"), r.error || "저장하지 못했습니다.", "err"); return; }
    renderAccounts(r);
    $("accountsText").value = r.text || "";
    resetAcctForm();
    renderAcctModal();
    banner($("acctBanner"), (r.action === "update" ? "수정했습니다." : "추가했습니다.")
      + ` (아이디 ${r.count}개 · accounts.txt 에 저장)`, "info");
  } finally {
    btn.disabled = false;
  }
}

async function deleteAcct(account){
  if(!confirm(`'${account}' 를 목록에서 지울까요?\n(카카오 계정 자체는 지워지지 않고, accounts.txt 에서만 뺍니다)`)) return;
  const r = await api("/api/accounts-delete", { account });
  if(!r.ok){ banner($("acctBanner"), r.error || "지우지 못했습니다.", "err"); return; }
  renderAccounts(r);
  $("accountsText").value = r.text || "";
  if(acctOriginal && acctOriginal.toLowerCase() === account.toLowerCase()) resetAcctForm();
  renderAcctModal();
  banner($("acctBanner"), `지웠습니다. (아이디 ${r.count}개 · accounts.txt 에 저장)`, "info");
}

/* ── 로그인 아이디 선택 팝업(모달) ─────────────────── */
let modalItems = [];        /* 지금 팝업에 뜬 아이디 [{id, label}] */
let modalSel = 0;           /* 키보드로 고른 자리 */
let modalOpen = false;

function accountPickerItems(){
  /* 상단 <select> 와 같은 순서·같은 목록을 만든다 */
  const saved = lsGet(LOGIN_ID_KEY, null);
  const known = accounts.some(a => a.account === (saved || ""));
  const list = [];
  if(saved && !known) list.push({id: saved, label: saved});
  accounts.forEach(a => list.push({id: a.account, label: a.label || a.account}));
  return list;
}

function renderLoginModal(){
  $("loginModalCount").textContent = modalItems.length ? "· " + modalItems.length + "개" : "";
  $("loginModalList").innerHTML = modalItems.map((it, i) =>
    '<button type="button" class="acct' + (i === modalSel ? " on" : "") + '" data-idx="' + i + '" title="' + esc(it.id) + '">'
    + '<span class="k">' + (i + 1) + '</span><span class="who">' + esc(it.label) + '</span></button>').join("");
}

function openLoginModal(){
  const items = accountPickerItems();
  if(!items.length) return false;          /* 저장된 아이디가 없으면 팝업 없이 그냥 연다 */
  modalItems = items;
  const at = items.findIndex(it => it.id === ($("loginId").value || ""));
  modalSel = at >= 0 ? at : 0;
  renderLoginModal();
  $("loginModal").style.display = "flex";
  modalOpen = true;
  try{ $("loginModalTitle").focus(); }catch(e){}
  return true;
}

function closeLoginModal(){
  modalOpen = false;
  $("loginModal").style.display = "none";
  try{ $("btnLogin").focus(); }catch(e){}
}

/* ── 자동 로그인 팝업 ──────────────────────────────── */
let autoModalOpen = false;
let credState = {};        /* 마지막 /api/status 의 저장된 암호 상태(비밀번호 없음) */

function autoLoginRows(){
  const saved = lsGet(LOGIN_ID_KEY, null);
  const rows = accounts.map(a => ({ id: a.account, label: (a.label ? a.label + " · " : "") + a.account }));
  const cur = $("loginId").value || saved || (rows[0] ? rows[0].id : "");
  return { rows, cur };
}

function credMatches(id){
  const key = String(id || "").toLowerCase();
  return !!key && credIds().some(x => x.toLowerCase() === key);
}

function updateAutoNote(){
  const id = $("autoLoginId").value;
  const saved = credMatches(id);
  $("autoPwNote").textContent = saved ? "· 저장된 암호 있음(비워 두세요)" : "· 저장된 암호 없음";
  $("autoFootNote").textContent = saved ? "저장된 암호로 진행합니다" : "";
  $("loginBranch").textContent = "";
}

async function openAutoModal(preferredId){
  if(!accounts.length){ try{ await loadAccounts(true); }catch(e){} }
  const { rows, cur } = autoLoginRows();
  const want = preferredId || $("loginId").value || cur;
  $("autoLoginId").innerHTML = rows.length
    ? rows.map(r => `<option value="${esc(r.id)}">${esc(r.label)}</option>`).join("")
    : `<option value="">(accounts.txt 에 아이디 없음 — [🗂 아이디 · 비밀번호 관리])</option>`;
  $("autoLoginId").value = rows.some(r => r.id === want) ? want : (rows[0] ? rows[0].id : "");
  $("autoPassword").value = "";
  $("autoSave").checked = false;      /* 기본: 저장 안 함(사용자가 고를 때만) */
  banner($("autoBanner"), "");
  updateAutoNote();
  if(!rows.length) banner($("autoBanner"), "accounts.txt 에 아이디가 없습니다 — [🗂 아이디 · 비밀번호 관리]에서 먼저 추가해 주세요.", "err");
  $("autoModal").style.display = "flex";
  autoModalOpen = true;
  try{ (credMatches($("autoLoginId").value) ? $("btnAutoRun") : $("autoPassword")).focus(); }catch(e){}
}

function closeAutoModal(){
  autoModalOpen = false;
  $("autoModal").style.display = "none";
  $("autoPassword").value = "";       /* 화면에 남기지 않는다 */
  try{ $("btnLogin").focus(); }catch(e){}
}

/* 한 번의 로그인 요청 — 비밀번호는 이 함수 밖으로 나가지 않는다 */
async function doAutoLogin(id, pw, save){
  if(!id) return { ok: false, error: "아이디를 골라 주세요." };
  if(!pw && !credMatches(id)) return { ok: false, error: "비밀번호를 입력해 주세요." };
  if(save && !confirm("이 PC에만 암호를 암호화 저장할까요?\n(Windows DPAPI · credentials.dat · 깃허브·클라우드로 가지 않음)"))
    return { ok: false, error: "저장을 취소했습니다." };
  return await api("/api/auto-login", { login_id: id, password: pw, save: !!save });
}

async function runAutoLogin(){          /* 비밀번호 팝업의 [로그인] */
  const id = $("autoLoginId").value;
  const pw = $("autoPassword").value;
  const save = $("autoSave").checked;
  if(!id){ banner($("autoBanner"), "아이디를 골라 주세요.", "err"); return; }
  if(!pw && !credMatches(id)){ banner($("autoBanner"), "비밀번호를 입력해 주세요.", "err"); return; }
  const btn = $("btnAutoRun");
  btn.disabled = true;
  banner($("autoBanner"), "로그인 중… 열린 크롬 창을 확인해 주세요.", "info");
  try{
    const r = await doAutoLogin(id, pw, save);
    $("autoPassword").value = "";
    if(!r.ok){ banner($("autoBanner"), r.error || "로그인을 시작하지 못했습니다.", "err"); return; }
    banner($("autoBanner"), "로그인을 시작했습니다 — 진행 상황은 아래 실행 로그에 나옵니다.", "info");
    closeAutoModal();
    await refreshStatus();
  } finally {
    btn.disabled = false;
  }
}

/* [🔑 로그인] — 저장된 암호가 있으면 바로, 없으면 비밀번호만 받는다 */
async function openLoginFlow(){
  const btn = $("btnLogin");
  const id = $("loginId").value || "";
  btn.disabled = true;
  let branch = null;
  try{ branch = await api("/api/login-branch?id=" + encodeURIComponent(id)); }
  catch(e){ branch = null; }
  finally { btn.disabled = false; }
  if(!branch || branch.ok === false){
    banner($("runBanner"), "로그인 상태를 확인하지 못했습니다 — 조종판과의 연결을 확인해 주세요.", "err");
    return;
  }
  if(branch.mode === "auto"){
    banner($("runBanner"), "저장된 암호로 로그인 중… 열린 크롬 창을 확인해 주세요.", "info");
    const r = await doAutoLogin(branch.login_id, "", false);
    if(!r.ok) banner($("runBanner"), r.error || "로그인을 시작하지 못했습니다.", "err");
    await refreshStatus();
    return;
  }
  openAutoModal(branch.login_id || id);
  if(branch.mode === "pick") banner($("autoBanner"), "아이디를 고르고 비밀번호를 입력해 주세요.", "info");
  $("loginBranch").textContent = branch.detail || "";
}

async function pickLoginItem(i){
  if(i < 0 || i >= modalItems.length) return;
  const id = modalItems[i].id;
  modalSel = i;
  $("loginId").value = id;        /* 상단 목록도 같은 아이디로 맞춘다 */
  lsSet(LOGIN_ID_KEY, id);
  closeLoginModal();
  await doLogin(id);
}

/* 팝업이 열려 있을 때만 개입하는 키보드 도우미 */
function loginModalKey(ev){
  if(!modalOpen) return false;
  const k = (ev && ev.key) || "";
  const stop = () => { try{ ev.preventDefault(); }catch(e){} };
  if(k === "Escape"){ stop(); closeLoginModal(); return true; }
  if(!modalItems.length) return false;
  if(k === "ArrowDown" || k === "ArrowUp"){
    stop();
    modalSel = (modalSel + (k === "ArrowDown" ? 1 : -1) + modalItems.length) % modalItems.length;
    renderLoginModal();
    return true;
  }
  if(k === "Enter"){ stop(); pickLoginItem(modalSel); return true; }
  if(/^[1-9]$/.test(k)){
    const n = Number(k) - 1;
    if(n < modalItems.length){ stop(); modalSel = n; renderLoginModal(); return true; }
  }
  return false;
}
document.addEventListener("keydown", loginModalKey);

async function doLogin(loginId){
  const btn = $("btnLogin");
  btn.disabled = true;
  try{
    const r = await api("/api/login", { login_id: loginId });
    const msg = r.ok
      ? "로그인 창을 열었습니다. PC 화면의 크롬 창에서 로그인을 끝까지 마쳐 주세요."
        + (r.login_id ? ` 아이디 '${r.login_id}' 는 미리 채워 두고 커서를 비밀번호 칸으로 옮깁니다 — 비밀번호만 치고 Enter.` : "")
      : r.error;
    banner($("runBanner"), msg, r.ok ? "info" : "err");
    return r;
  } finally {
    btn.disabled = false;
  }
}

async function openLoginWindow(){     /* 고급 — 직접 로그인 창(캡차·2단계 인증용) */
  if(openLoginModal()) return;      /* 저장된 아이디가 있으면 팝업에서 고른다 */
  await doLogin($("loginId").value || "");
}

/* ── 완료 알람 (크롬 알림 · 알림음 · 제목 점멸) ─────── */
let alarmOn = lsGet(ALARM_KEY, "1") !== "0";
let soundOn = lsGet(SOUND_KEY, "1") !== "0";
let prevRunning = null;       /* 실행 상태 전이(running → 종료)를 한 번만 알리기 위한 기억 */
let lastNotifiedFinish = null;
let titleTimer = null;
let audioCtx = null;
const BASE_TITLE = document.title;

function notifSupported(){ return "Notification" in window; }

function renderAlarm(){
  $("alarmOn").checked = alarmOn;
  $("alarmSound").checked = soundOn;
  const btn = $("btnAlarmPerm");
  if(!notifSupported()){
    setPill($("alarmPill"), "warn", "이 브라우저는 크롬 알림 미지원 · 알림음·제목 표시만");
    btn.disabled = true;
    btn.textContent = "🔔 알림 미지원";
    return;
  }
  const p = Notification.permission;
  if(p === "granted"){
    setPill($("alarmPill"), alarmOn ? "ok" : "", alarmOn ? "완료 알람 켜짐 · 크롬 알림 허용됨" : "완료 알람 꺼짐");
    btn.disabled = true;
    btn.textContent = "🔔 알림 허용됨";
  } else if(p === "denied"){
    setPill($("alarmPill"), "bad", "알림 차단됨 — 주소창 자물쇠 → 알림 → 허용");
    btn.disabled = false;
    btn.textContent = "🔔 알람 권한 허용";
  } else {
    setPill($("alarmPill"), "warn", "알림 권한 필요 — [알람 권한 허용]을 눌러 주세요");
    btn.disabled = false;
    btn.textContent = "🔔 알람 권한 허용";
  }
}

async function askAlarmPermission(){
  if(!notifSupported()){
    banner($("runBanner"), "이 브라우저는 크롬 알림을 지원하지 않습니다(알림음·제목 점멸만 동작).", "err");
    return false;
  }
  try{
    const res = await Notification.requestPermission();
    renderAlarm();
    if(res === "granted"){
      banner($("runBanner"), "크롬 알림을 허용했습니다. 작업이 끝나면 화면 알림으로 알려 드립니다.", "info");
      return true;
    }
    banner($("runBanner"), "알림이 허용되지 않았습니다. 주소창 왼쪽 자물쇠 → 알림 → 허용으로 바꿀 수 있습니다.", "err");
  }catch(e){
    banner($("runBanner"), "알림 권한을 요청하지 못했습니다: " + e, "err");
  }
  return false;
}

function chime(){
  /* 파일 없이 브라우저 안에서 두 음짜리 차임을 만든다 */
  try{
    const AC = window.AudioContext || window.webkitAudioContext;
    if(!AC) return;
    if(!audioCtx) audioCtx = new AC();
    if(audioCtx.state === "suspended") audioCtx.resume().catch(() => {});
    const t0 = audioCtx.currentTime + 0.02;
    [[880, 0], [1174.66, 0.17]].forEach(([freq, dt]) => {
      const osc = audioCtx.createOscillator(), gain = audioCtx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, t0 + dt);
      gain.gain.setValueAtTime(0.0001, t0 + dt);
      gain.gain.exponentialRampToValueAtTime(0.16, t0 + dt + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, t0 + dt + 0.45);
      osc.connect(gain).connect(audioCtx.destination);
      osc.start(t0 + dt); osc.stop(t0 + dt + 0.5);
    });
  }catch(e){ /* 소리는 부가 기능 — 실패해도 알림은 그대로 */ }
}

function flashTitle(){
  if(!document.hidden || titleTimer) return;
  let on = false;
  titleTimer = setInterval(() => {
    on = !on;
    document.title = on ? "✅ 체험단 완료 — " + BASE_TITLE : BASE_TITLE;
  }, 900);
}
function stopFlashTitle(){
  if(titleTimer){ clearInterval(titleTimer); titleTimer = null; }
  document.title = BASE_TITLE;
}

function notifyDone(summary, stopped){
  const s = summary || {};
  const ok = Number(s.ok || 0), skip = Number(s.skip || 0), fail = Number(s.fail || 0);
  const parts = [`성공 ${ok}건`, `스킵(이미 신청 등) ${skip}건`, `실패·불확실 ${fail}건`];
  if(Array.isArray(s.notion)) parts.push(`노션 기록 ${s.notion[0]}건`);
  if(Array.isArray(s.wish)) parts.push(`위시 삭제 ${s.wish[0]}건`);
  if(Array.isArray(s.win)) parts.push(`당첨 ${s.win[0]}건(새 당첨 ${s.win[1]}건)`);
  if(stopped) parts.push("사용자가 중단");
  if(s.rc !== undefined && s.rc !== null && s.rc !== 0 && !stopped) parts.push(`종료 코드 ${s.rc}`);
  const title = (s.rc === 0 && !stopped) ? "카카오 체험단 신청 완료" : "카카오 체험단 작업 종료";
  const body = parts.join(" · ");
  if(alarmOn && notifSupported() && Notification.permission === "granted"){
    try{
      const n = new Notification(title, { body, tag: "kakao-trial-done" });
      n.onclick = () => { try{ window.focus(); }catch(e){} try{ n.close(); }catch(e){} };
    }catch(e){ /* 알림 실패해도 알림음·제목 표시로 알린다 */ }
  }
  if(alarmOn && soundOn) chime();
  if(alarmOn && document.hidden) flashTitle();
}

document.addEventListener("visibilitychange", () => { if(!document.hidden) stopFlashTitle(); });
window.addEventListener("focus", stopFlashTitle);

/* ── 상태 ───────────────────────────────────────────── */
async function refreshStatus(){
  let st;
  try { st = await api("/api/status"); } catch(e) { return; }
  $("ver").textContent = st.version || "-";
  const login = st.login || {};
  /* 지금 로그인된 카카오 계정 — 서브.연 / 서브.오 를 바꿨는지 배지에서 바로 본다 */
  const nick = login.nickname || "";
  const mask = (login.account && login.account.masked_key) || "";
  const acct = nick || mask;
  const acctText = acct ? (nick && mask ? acct + " (" + mask + ")" : acct) : "";
  if(login.state === "ok") setPill($("loginPill"), "ok", acctText ? "로그인됨 · " + acctText : "로그인됨 · 계정 이름 확인 불가");
  else if(login.state === "none") setPill($("loginPill"), "warn", login.detail || "로그인 필요");
  else setPill($("loginPill"), "", login.detail || "로그인 확인 필요");
  $("loginPill").title = (login.detail || "") + (acctText ? " · 계정: " + acctText : "")
    + (login.checked_at ? " · 확인 " + login.checked_at : "");

  /* 저장된 자동 로그인 암호 상태 — 아이디(가림)만 보여 주고 비밀번호는 받지 않는다 */
  credState = st.credential || {};
  const autoJob = st.auto_login || {};
  const creds = credIds();
  $("credHint").innerHTML = creds.length
    ? `이 PC에 저장된 암호: <b>${creds.length}개</b> (${esc(creds.join(", "))} · DPAPI) — [🔑 로그인]이 비밀번호 없이 진행하고, [▶ 자동로그인 모두 참여]가 이 계정들을 차례로 돌립니다.`
    : "이 PC에 저장된 암호: <b>없음</b> — [🔑 로그인]에서 비밀번호를 한 번 입력하고 '이 PC에만 암호화 저장'을 체크하면 다음부터 한 번에 로그인합니다.";
  if(autoJob.running) setPill($("loginPill"), "warn", "로그인 중… " + (autoJob.login_id || ""));

  const n = st.notion || {};
  if(n.state === "saved") setPill($("notionPill"), "ok", "노션 설정 저장됨 · " + (n.column || "열 없음"));
  else if(n.state === "disabled") setPill($("notionPill"), "warn", "노션 기록 꺼짐 · ⚙ 설정 변경에서 켜기");
  else if(n.state === "incomplete") setPill($("notionPill"), "warn", "노션 설정이 비어 있음 · ⚙ 설정 변경");
  else setPill($("notionPill"), "bad", "노션 설정 없음 · ⚙ 설정 변경에서 한 번만");
  $("notionSavedNote").textContent = n.state === "saved" ? "· 저장됨 · 토큰·DB ID 다시 묻지 않음" : "";

  const sel = $("column");
  const cols = n.columns || [];
  const want = n.column || "";
  const auto = n.auto || {};
  const autoCol = auto.active ? (auto.column || "") : "";
  if(cols.length){
    const names = cols.slice();
    if(want && !names.includes(want)) names.unshift(want);
    const sig = names.join("|") + "#" + autoCol;
    if(sel.dataset.sig !== sig){
      sel.dataset.sig = sig;
      sel.innerHTML = names.map(x => `<option value="${esc(x)}">${esc(x)}${x === autoCol ? " (자동 선택됨)" : ""}</option>`).join("");
    }
    if(want) sel.value = want;
    sel.title = `담당자 열 ${cols.length}개` + (autoCol
      ? ` · 카카오 계정 '${auto.nickname || ""}' 닉네임으로 자동 선택`
      : "");
  } else if(want && sel.dataset.sig !== want){
    sel.dataset.sig = want;
    sel.innerHTML = `<option value="${esc(want)}">${esc(want)}</option>`;
    sel.value = want;
    sel.title = "노션에서 열 목록을 읽지 못해 저장된 열 1개만 표시 중";
  }
  /* 닉네임으로 담당자 열을 자동으로 골랐으면 열 이름 옆·아래에 짧게 알린다 */
  const hint = $("columnHint");
  if(autoCol){
    hint.innerHTML = `카카오 계정 <b>'${esc(auto.nickname || "")}'</b> 닉네임과 비슷해 <b>'${esc(autoCol)}'</b> 열을 자동으로 골랐습니다. 다른 열을 직접 고르면 그 열을 기억하고, 같은 계정을 쓰는 동안에는 자동 선택이 덮어쓰지 않습니다.`;
    hint.dataset.auto = "1";
  } else if(auto.note){
    hint.innerHTML = `${esc(auto.note)} — 저장된 열 <b>'${esc(want)}'</b>을(를) 그대로 씁니다.`;
    hint.dataset.auto = "1";
  } else if(hint.dataset.auto === "1"){
    hint.innerHTML = COLUMN_HINT_DEFAULT;
    hint.dataset.auto = "";
  }
  /* 열 목록을 못 읽었으면 이유를 숨기지 않고 그대로 보여 준다(1개만 뜨는 원인) */
  const colErr = n.columns_error || "";
  if(colErr) banner($("columnBanner"), colErr + " — [↻ 새로고침]으로 다시 읽어 보세요.", "err");
  else if($("columnBanner").dataset.kind === "err") banner($("columnBanner"), "");

  /* 연결된 DB 목록(여러 개면 여기서 바꿈) */
  const dbs = n.databases || [];
  const dsel = $("dbSelect");
  const dsig = dbs.map(d => `${d.id}:${d.title}:${d.columns}:${d.current ? 1 : 0}`).join("|");
  if(dsel.dataset.sig !== dsig){
    dsel.dataset.sig = dsig;
    dsel.innerHTML = dbs.length
      ? dbs.map(d => `<option value="${esc(d.id)}"${d.current ? " selected" : ""}>${esc(d.title)} · 담당자 열 ${d.columns}개</option>`).join("")
      : `<option value="">(아직 없음 — [↻ DB 목록])</option>`;
  }
  if(dbs.length){ const cur = dbs.find(d => d.current); if(cur) dsel.value = cur.id; }
  /* 일괄 참여 결과 카드 + 실행 중에는 로그인·일괄 시작 버튼을 잠근다(중복 클릭 방지) */
  const batch = st.batch || {};
  if(!gapLoaded && st.settings) setGapFields(st.settings);
  renderBatch(batch);
  const busyNow = !!(st.job && st.job.running) || !!batch.running || !!autoJob.running;
  $("btnLogin").disabled = busyNow;
  $("btnBatch").disabled = busyNow;
  renderAlarm();     /* 크롬 알림 허용 상태는 브라우저 설정에서 바뀔 수 있어 주기적으로 다시 그린다 */
}

/* ── 계정별 참여율 — 팝업에서 낮은 계정부터 ──────────── */
function rateClass(p){
  return (p === null || p === undefined) ? "none" : (p >= 90 ? "ok" : (p >= 70 ? "mid" : "low"));
}

function renderStats(r){
  const cols = (r && r.columns) || [];
  $("statsModalNote").textContent = cols.length ? "· " + cols.length + "개 · 낮은 순" : "";
  const rows = cols.map(c =>
    '<div class="cred-row"><span class="who">' + esc(c.name) + '</span>'
    + '<span class="rate-chip ' + rateClass(c.pct) + '" title="체크 ' + (c.checked ?? 0) + ' / 대상 ' + (c.total ?? 0) + '행">'
    + (c.pct === null || c.pct === undefined ? "–" : c.pct + "%") + '</span></div>');
  $("statsList").innerHTML = rows.join("") || '<span class="muted">계정 열이 없습니다</span>';
  $("statsFoot").textContent = "대상 " + r.target + "행"
    + (r.excluded_deadline ? " · 마감 지난 " + r.excluded_deadline + "행 제외" : "")
    + (r.deadline ? "" : " · 마감일 열 없음");
}

async function loadStats(){
  $("statsList").innerHTML = '<span class="rate-chip none">조회 중…</span>';
  $("statsModalNote").textContent = "";
  $("statsFoot").textContent = "노션에서 읽는 중…";
  banner($("statsBanner"), "", "");
  let r;
  try{ r = await api("/api/notion-stats", { refresh: true }); }
  catch(e){ r = { ok: false, error: "노션 조회 실패: 조종판과의 연결을 확인해 주세요." }; }
  if(!r || !r.ok){
    $("statsList").innerHTML = "";
    banner($("statsBanner"), (r && r.error) || "노션 조회 실패", "err");
    $("statsNote").textContent = "조회 실패";
    $("statsFoot").textContent = "";
    return;
  }
  renderStats(r);
  const lowest = (r.columns || [])[0];
  $("statsNote").textContent = "대상 " + r.target + "행"
    + (lowest ? " · 최저 " + lowest.name + " " + (lowest.pct === null || lowest.pct === undefined ? "–" : lowest.pct + "%") : "");
}

function openStats(){
  $("statsModal").style.display = "flex";
  loadStats();
}

/* ── 미리보기 ────────────────────────────────────────── */
async function loadPreview(){
  if(busy) return;
  busy = true;
  $("btnPreview").disabled = true;
  $("previewState").textContent = "불러오는 중…";
  try{
    const r = await api("/api/preview", {
      mode, limit: limitVal(), column: $("column").value || null,
      sort: $("sort").value, include_unknown: $("unknown").checked, notion_all: $("notionAll").checked
    });
    if(!r.ok){ $("previewState").textContent = "불러오지 못했습니다."; banner($("runBanner"), r.error, "err"); return; }
    banner($("runBanner"), "");
    previewItems = r.items || [];
    previewTotal = r.total || 0;
    previewSummaryText = r.summary || "";
    $("pvRestoreNote").hidden = true;
    pvPicked.clear();
    pvShowHeader();
    pvRender();
  } finally {
    busy = false;
    $("btnPreview").disabled = false;
  }
}

/* ── 미리보기 썸네일 그리드 · 선택 삭제 ───────────────── */
let previewItems = [];
let previewTotal = 0;
let previewSummaryText = "";
const pvPicked = new Set();

function pvShowHeader(){
  $("previewState").textContent = limitVal() === 0
    ? `대상 ${previewTotal}건 전체 표시`
    : `대상 ${previewTotal}건 중 ${previewItems.length}건 표시`;
  const sum = $("previewSummary");
  sum.style.display = "block";
  sum.innerHTML = esc(previewSummaryText);
}
function pvRender(){
  const grid = $("pvGrid");
  grid.innerHTML = previewItems.map(it => {
    const on = pvPicked.has(it.campaignId);
    const src = String(it.imageUrl || "").trim();
    const img = src ? `<img src="${esc(src)}" alt="" loading="lazy">` : "";
    return `<button type="button" class="pv-card${on ? " on" : ""}" data-cid="${esc(it.campaignId)}" title="${esc(it.title)}">`
      + `<span class="pv-thumb"><span class="pv-ph">이미지 없음</span>${img}</span>`
      + `<span class="pv-title">${esc(it.title)}</span>`
      + `<span class="pv-mark">✓</span></button>`;
  }).join("");
  grid.querySelectorAll("img").forEach(im => {
    const drop = () => im.remove();
    im.addEventListener("error", drop);
    if(im.complete && im.naturalWidth === 0) drop();
  });
  const empty = $("pvEmpty");
  empty.style.display = (!previewItems.length && previewSummaryText) ? "block" : "none";
  pvUpdateBar();
}
function pvUpdateBar(){
  const n = pvPicked.size;
  $("btnPvDelete").textContent = `🗑️ 선택한 ${n}건 삭제`;
  $("btnPvDelete").disabled = n === 0;
  $("btnPvClear").disabled = n === 0;
  $("pvNote").textContent = n ? `${n}건 선택됨` : (previewItems.length ? "카드를 눌러 빼고 싶은 상품만 체크하세요." : "");
}
async function pvDelete(){
  const n = pvPicked.size;
  if(busy || n === 0) return;
  if(!confirm(`선택한 ${n}건을 목록과 노션에서 삭제할까요?`)) return;
  busy = true;
  $("btnPvDelete").disabled = true;
  try{
    const r = await api("/api/preview-delete", {
      campaign_ids: Array.from(pvPicked),
      items: Array.from(pvPicked).map(cid => ({campaignId: cid, title: (previewItems.find(it => it.campaignId === cid) || {}).title || ""}))
    });
    if(!r.ok){ banner($("runBanner"), r.message || r.error || "삭제 실패", "err"); return; }
    banner($("runBanner"), "");
    const victim = new Set(r.campaign_ids || Array.from(pvPicked));
    const before = previewItems.length;
    previewItems = previewItems.filter(it => !victim.has(it.campaignId));
    const removed = before - previewItems.length;
    previewTotal = Math.max(0, previewTotal - removed);
    previewSummaryText = previewSummaryText.replace(/→\s*신청 대상\s*\d+건\s*$/, `→ 신청 대상 ${previewTotal}건`);
    pvPicked.clear();
    pvShowHeader();
    pvRender();
    $("pvNote").textContent = r.message || "";
    refreshExcludedCount();
  } catch(e){
    banner($("runBanner"), "삭제 중 오류가 났습니다.", "err");
  } finally {
    busy = false;
    $("btnPvDelete").disabled = pvPicked.size === 0;
  }
}
$("pvGrid").addEventListener("click", (e) => {
  const card = e.target.closest(".pv-card");
  if(!card) return;
  const cid = card.dataset.cid;
  if(pvPicked.has(cid)) pvPicked.delete(cid); else pvPicked.add(cid);
  card.classList.toggle("on", pvPicked.has(cid));
  pvUpdateBar();
});
$("btnPvDelete").onclick = pvDelete;
$("btnPvClear").onclick = () => { pvPicked.clear(); pvRender(); };

/* ── 미리보기 제외 목록 ──────────────────────────────── */
let excludedData = null;
let excludedBusy = false;

async function refreshExcludedCount(){
  try{
    const r = await api("/api/excluded");
    if(r.ok) $("btnPvExcluded").textContent = `↩ 제외 목록 (${r.count})`;
  }catch(e){ /* 다음 조회에서 다시 갱신한다. */ }
}

function openExcluded(){
  $("excludedModal").style.display = "flex";
  if(excludedBusy) return;
  banner($("excludedBanner"), "");
  loadExcluded();
}

async function loadExcluded(){
  const list = $("excludedList");
  excludedData = null;
  $("btnExcludedRestoreAll").disabled = true;
  $("btnExcludedClear").disabled = true;
  $("excludedNote").textContent = "";
  list.innerHTML = '<p class="hint">불러오는 중…</p>';
  try{
    const r = await api("/api/excluded");
    if(!r.ok) throw new Error(r.error || "제외 목록을 불러오지 못했습니다.");
    excludedData = r;
    $("excludedNote").textContent = `제외 목록 ${r.count}건`;
    list.innerHTML = r.count ? r.items.map(item => `<div class="acct-row">
      <div class="who"><b>${esc(item.title || "(상품명 없음)")}</b>
        <br><small class="muted">${esc(item.campaignId)} · ${esc(item.excluded_at || "제외 시각 없음")}</small></div>
      <button class="btn" type="button" data-restore="${esc(item.campaignId)}">복원</button>
    </div>`).join("") : `<p class="hint">${esc(r.note || "제외 목록이 이미 비어 있습니다.")}</p>`;
    $("btnExcludedRestoreAll").disabled = r.count === 0;
    $("btnExcludedClear").disabled = r.count === 0;
  }catch(e){
    list.innerHTML = '<p class="hint">제외 목록을 불러오지 못했습니다.</p>';
  }
}

async function updateExcluded(path, payload){
  if(excludedBusy) return;
  excludedBusy = true;
  try{
    const r = await api(path, payload);
    if(!r.ok){
      banner($("excludedBanner"), r.message || r.error, "err");
      return;
    }
    await loadExcluded();
    refreshExcludedCount();
    banner($("excludedBanner"), r.message, "info");
    if(previewSummaryText && (r.restored || r.cleared)){
      $("pvRestoreNote").textContent = "[후보 목록 불러오기]를 다시 누르면 목록에 나옵니다.";
      $("pvRestoreNote").hidden = false;
    }
  }catch(e){
    banner($("excludedBanner"), "제외 목록을 변경하지 못했습니다.", "err");
  }finally{
    excludedBusy = false;
  }
}

function restoreExcluded(ids){
  return updateExcluded("/api/excluded-restore", {campaign_ids: ids});
}

function clearExcluded(){
  if(excludedBusy || !confirm("제외 목록을 모두 비울까요? 비우기 전 목록은 백업됩니다.")) return;
  return updateExcluded("/api/excluded-clear", {});
}

$("btnPvExcluded").onclick = openExcluded;
$("btnExcludedRestoreAll").onclick = () => {
  if(excludedData) restoreExcluded(excludedData.items.map(item => item.campaignId));
};
$("btnExcludedClear").onclick = clearExcluded;
$("btnExcludedClose").onclick = () => { $("excludedModal").style.display = "none"; };
$("excludedList").addEventListener("click", e => {
  const button = e.target.closest("[data-restore]");
  if(button) restoreExcluded([button.dataset.restore]);
});

/* ── 실행 ───────────────────────────────────────────── */
async function startRun(){
  const steps = {
    apply: $("stepApply").checked,
    wish: $("stepWish").checked,
    win: $("stepWin").checked
  };
  if(!Object.values(steps).some(Boolean)){
    banner($("runBanner"), "실행할 단계를 하나 이상 체크해 주세요.", "err");
    return;
  }
  const r = await api("/api/start", {
    steps, mode, limit: limitVal(), column: $("column").value || null,
    sort: $("sort").value, include_unknown: $("unknown").checked, notion_all: $("notionAll").checked,
    skip_wishlist: !$("wish").checked,
    delay_min: Number($("delayMin").value || 5), delay_max: Number($("delayMax").value || 7)
  });
  if(!r.ok){ banner($("runBanner"), r.error, "err"); return; }
  banner($("runBanner"), "");
  logSince = 0; $("log").textContent = "";
  $("runStat").style.display = "none";
  refreshLog();
}

async function stopRun(){
  const r = await api("/api/stop", {});
  banner($("runBanner"), r.ok ? "중단 요청을 보냈습니다. 지금 신청 중인 상품까지만 마칩니다." : (r.error||"중단 실패"), "info");
}

function showSummary(s){
  if(!s) return;
  $("runStat").style.display = "grid";
  $("sOk").textContent = s.ok ?? 0;
  $("sSkip").textContent = s.skip ?? 0;
  $("sFail").textContent = s.fail ?? 0;
  $("sNotion").textContent = Array.isArray(s.notion) ? s.notion[0] : 0;
  $("sWish").textContent = s.wish?.[0] ?? "–";
  $("sWin").textContent = s.win?.[0] ?? "–";
}

async function refreshLog(){
  if(logBusy) return;
  logBusy = true;
  let r;
  try { r = await api("/api/log?since=" + logSince); }
  catch(e) { logBusy = false; return; }
  logBusy = false;
  if(r.lines && r.lines.length){
    const box = $("log");
    const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
    box.textContent += (box.textContent ? "\n" : "") + r.lines.join("\n");
    logSince = r.total;
    if(atBottom) box.scrollTop = box.scrollHeight;
  }
  const running = !!r.running;
  /* 완료 알람: 실행 중 → 끝남으로 바뀐 그 순간에만 한 번(새로고침·재확인으로 중복 발송 없음) */
  if(prevRunning === true && !running){
    refreshWinners();
    const fin = String(r.finished_at || "") + "|" + String(r.started_at || "");
    if(r.summary && fin !== lastNotifiedFinish){
      lastNotifiedFinish = fin;
      notifyDone(r.summary, !!r.summary.stopped);
    }
  }
  prevRunning = running;
  $("btnStart").disabled = running;
  $("btnStop").disabled = !running;
  $("btnPreview").disabled = running;
  setPill($("runPill"), running ? "warn" : "ok", running ? "실행 중" : "대기 중");
  if(!running && r.summary) showSummary(r.summary);
}

/* ── 당첨 기록 ───────────────────────────────────── */
let winData = null;
let winReviewSaving = false;
const winDateFormat = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23"
});

function winDate(value, withTime = false){
  if(!/^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$/.test(value))
    return value;
  let iso = value.replace(" ", "T");
  if(iso.length === 10) iso += "T00:00";
  if(!/(Z|[+-]\d{2}:?\d{2})$/.test(iso)) iso += "+09:00";
  const date = new Date(iso);
  if(Number.isNaN(date.getTime())) return value;
  const formatted = winDateFormat.format(date);
  return withTime ? formatted : formatted.slice(0, 10);
}

async function refreshWinners(){
  if(winReviewSaving) return;
  const previous = winData;
  try {
    const data = await api("/api/winners");
    if(data.ok && !winReviewSaving && winData === previous){
      winData = data;
      renderWinners();
    }
  } catch(e) { /* 다른 조종판 기능은 계속 동작한다. */ }
}

function renderWinners(){
  if(!winData) return;
  const {accounts, items, count, note, mtime, review_done_count} = winData;
  const select = $("winAccount");
  const previous = select.selectedIndex > 0 ? select.value : null;
  const unknown = "(계정 미확인)";
  select.replaceChildren(new Option("전체 계정", ""), ...accounts.map(({name, count}) =>
    new Option((name || unknown) + " (" + count + ")", name)));
  select.selectedIndex = accounts.findIndex(({name}) => name === previous) + 1;
  const filtered = select.selectedIndex > 0;
  const reviewOnly = $("winReviewOnly").checked;
  const rows = items.filter(item => (!filtered || item.account === select.value) && (!reviewOnly || !item.review_done));

  $("winNote").textContent = note || "";
  $("winCount").textContent = "(" + (count || 0) + "건)";
  $("winUpdated").textContent = mtime ? "파일 수정 " + winDate(mtime, true) : "";
  const summary = $("winSummary");
  summary.style.display = "block";
  summary.textContent = count
    ? "당첨 기록 " + count + "건 · 계정 " + accounts.length + "개"
      + (filtered ? " · '" + (select.value || unknown) + "' " + rows.length + "건" : "")
      + " · 후기 작성 " + review_done_count + "/" + count + "건"
    : "아직 당첨 기록이 없습니다 — ③ 당첨 확인을 실행해 보세요.";
  $("winTblWrap").classList.toggle("empty", rows.length === 0);
  $("winTblBody").innerHTML = rows.map(item => {
    const link = /^https?:\/\//i.test(item.link)
      ? '<a href="' + esc(item.link) + '" target="_blank" rel="noreferrer"' : "";
    const title = esc(item.title);
    return '<tr><td>' + (item.account ? esc(item.account) : '<span class="muted">' + unknown + '</span>')
      + '</td><td>' + (link ? link + '>' + title + '</a>' : title)
      + '</td><td>' + esc(item.brand)
      + '</td><td class="num">' + esc(winDate(item.ship))
      + '</td><td class="num">' + esc(winDate(item.due))
      + '</td><td>' + esc(winDate(item.checked_at, true))
      + (link ? ' <small>' + link + ' title="신청 상세 열기">↗</a></small>' : "")
      + `</td><td><label class="check"><input type="checkbox" data-review="${esc(item.history_id)}" ${item.review_done ? "checked" : ""} ${winReviewSaving ? "disabled" : ""} title="후기를 작성했으면 체크"></label></td></tr>`;
  }).join("");
}

$("winTblBody").addEventListener("change", async e => {
  const history_id = e.target.dataset.review;
  if(history_id == null || winReviewSaving) return;
  const done = e.target.checked;
  winReviewSaving = true;
  $("winTblBody").querySelectorAll("[data-review]").forEach(input => { input.disabled = true; });
  let error = "";
  try{
    const r = await api("/api/winner-review", {history_id, done});
    if(r.ok) winData = r;
    else error = r.error || "당첨 기록을 저장하지 못했습니다.";
  }catch(e){
    error = "당첨 기록을 저장하지 못했습니다.";
  }finally{
    winReviewSaving = false;
    renderWinners();
    if(error) $("winNote").textContent = error;
  }
});

/* 당첨 기록 — 기본은 접힘, 누르면 펼침(새로고침해도 기억) */
function setWinOpen(open){
  $("winBody").hidden = !open;
  $("winToggle").setAttribute("aria-expanded", open ? "true" : "false");
  const caret = $("winToggle").querySelector(".win-caret");
  if(caret) caret.textContent = open ? "▾" : "▸";
  lsSet(WIN_OPEN_KEY, open ? "1" : "0");
}

/* 계정별 일괄 참여 결과 */
function pairText(value){
  return Array.isArray(value) ? (value[0] ?? "–") : "–";
}

let batchView = null;

function updateBatchCountdown(){
  if(!batchView) return;
  const b = batchView;
  const remaining = Math.max(0, Math.ceil((b.wait?.until || 0) - Date.now() / 1000));
  $("batchNote").textContent = b.running && remaining
    ? `· 다음 계정까지 약 ${gapLabel(remaining)} 대기 중…`
    : b.running ? "· 실행 중…" : (b.stopped ? "· 사용자 중단" : "· 끝남");
}

function renderBatch(b){
  batchView = b;
  const card = $("batchCard");
  const running = !!(b && b.running);
  const results = (b && b.results) || [];
  if(!b || (!running && !results.length && !b.started_at)){ card.style.display = "none"; return; }
  card.style.display = "block";
  const accounts = b.accounts || [];
  const loggedIn = results.filter(r => r.login).length;
  const totals = results.reduce((acc, r) => {
    acc.ok += Number(r.ok || 0); acc.skip += Number(r.skip || 0); acc.fail += Number(r.fail || 0);
    return acc;
  }, { ok: 0, skip: 0, fail: 0 });
  updateBatchCountdown();
  $("batchSummary").textContent = (running
      ? `대상 ${accounts.length}개(체크한 계정만) · ${results.length}개 처리됨 · `
      : `대상 ${accounts.length}개(체크한 계정만) · 로그인 성공 ${loggedIn}개 · `)
    + `응모 성공 ${totals.ok} / 스킵 ${totals.skip} / 실패 ${totals.fail}`
    + (b.error ? ` · ${b.error}` : "")
    + (b.started_at ? ` · ${b.started_at}${b.finished_at ? "~" + b.finished_at : ""}` : "");
  $("batchTblBody").innerHTML = results.map(r =>
    '<tr><td>' + esc(r.account) + '</td>'
    + '<td>' + (r.login ? '✅' : '❌') + '</td>'
    + '<td class="num">' + Number(r.ok || 0) + '</td>'
    + '<td class="num">' + Number(r.skip || 0) + '</td>'
    + '<td class="num">' + Number(r.fail || 0) + '</td>'
    + '<td class="num">' + pairText(r.wish) + '</td>'
    + '<td class="num">' + pairText(r.win) + '</td>'
    + '<td class="muted">' + esc(r.error || (r.stopped ? "중단됨" : "")) + '</td></tr>').join("");
}

let gapLoaded = false, gapWrites = Promise.resolve(), batchPlan = null;
/* Set의 삽입 순서가 클릭 순서다. 체크를 풀고 다시 체크하면 맨 뒤에 들어간다. */
let batchPicked = new Set();

function gapInput(){
  const value = $("modalGap");
  const unit = $("modalGapUnit").value;
  value.max = unit === "min" ? "60" : "3600";
  value.step = unit === "min" ? "0.5" : "0.1";
  const factor = unit === "min" ? 60 : 1;
  const seconds = value.value === "" || !Number.isFinite(value.valueAsNumber)
    ? 60 : Math.round(Math.min(3600, Math.max(0, value.valueAsNumber * factor)) * 10) / 10;
  return {batch_gap_value: seconds / factor, batch_gap_unit: unit, batch_gap_sec: seconds};
}

function gapLabel(seconds){
  const min = Math.floor(seconds / 60), sec = Number((seconds % 60).toFixed(1));
  return [min ? `${min}분` : "", sec || !min ? `${sec}초` : ""].filter(Boolean).join(" ");
}

/* 이번 실행에 참여할 아이디 — 비밀번호가 저장된 계정만 */
function batchPickable(){
  return accounts.filter(a => a.saved);
}

function renderBatchPick(){
  const list = $("batchAcctList");
  const pool = batchPickable();
  const known = new Map(pool.map(a => [a.account, a]));
  const ordered = Array.from(batchPicked).filter(account => known.has(account));
  batchPicked = new Set(ordered);
  const positions = new Map(ordered.map((account, index) => [account, index + 1]));
  list.innerHTML = pool.length ? pool.map(a => {
    const id = esc(a.account);
    const counts = acctStats.get(a.column);
    const rate = a.column && counts?.pct != null ? `${Number(counts.pct)}%` : "–";
    const title = counts ? `체크 ${Number(counts.checked)} / 대상 ${Number(counts.total)}행` : "참여율 미집계";
    const order = positions.get(a.account);
    return `<div class="acct-row">
      <label class="check"><input type="checkbox" data-pick="${id}" ${batchPicked.has(a.account) ? "checked" : ""}>참여</label>
      ${order ? `<span class="ord">${order}</span>` : ""}
      <span class="who">${a.label ? `<b>${esc(a.label)}</b> · ` : ""}${id}</span>
      <span class="rate-chip ${rateClass(counts?.pct)}" title="${title}">${rate}</span>
    </div>`;
  }).join("") : `<p class="hint">이 PC에 비밀번호가 저장된 아이디가 없습니다. [🗂 아이디 · 비밀번호 관리]에서 비밀번호를 저장해 주세요.</p>`;
  $("batchPickCount").textContent = `선택 ${batchPicked.size}개 / ${pool.length}개`;
  $("batchOrderNote").textContent = ordered.length
    ? "실행 순서: " + ordered.map((account, index) => `${index + 1}\u0029 ${known.get(account).label || account}`).join(" · ")
    : "아직 고른 계정이 없습니다.";
  updateBatchEstimate();
}

function updateBatchEstimate(){
  if(!batchPlan) return;
  const count = batchPicked.size;
  $("batchEstimate").textContent = count > 1
    ? `대상 ${count}개 · 예상 총 대기 시간 ${gapLabel(gapInput().batch_gap_sec * (count - 1))}`
    : `대상 ${count}개 · 계정 사이 대기 없음`;
}

function refreshGapHint(){
  $("batchGapHint").textContent = `= ${gapInput().batch_gap_sec}초 · 아이디 하나가 끝나고(로그아웃) 다음 아이디로 로그인하기 전에 쉽니다.`;
  updateBatchEstimate();
}

function setGapFields(settings){
  $("modalGap").value = settings.batch_gap_value;
  $("modalGapUnit").value = settings.batch_gap_unit;
  gapLoaded = true;
  refreshGapHint();
}

function persistGap(gap){
  gapLoaded = true;
  const request = gapWrites.then(async () => {
    const result = await api("/api/settings-save", gap);
    if(result.ok === false) throw new Error(result.error);
    return result;
  });
  gapWrites = request.catch(() => {});
  return request;
}

async function openBatch(){
  await loadAccounts(true);
  await gapWrites;
  if(!gapLoaded){
    try{
      const settings = await api("/api/settings");
      if(!gapLoaded) setGapFields(settings);
    }catch(e){
      banner($("runBanner"), "대기 설정을 불러오지 못했습니다.", "err");
      return;
    }
  }
  /* 기본값은 '지난번에 고른 아이디'(저장된 참여 설정) — 이번 실행에서 다시 체크해도 된다. */
  batchPicked = new Set(selectedAccounts().map(a => a.account));
  batchPlan = {steps: null};
  renderBatchPick();
  const steps = {apply: $("stepApply").checked, wish: $("stepWish").checked, win: $("stepWin").checked};
  const labels = [["apply", "응모"], ["wish", "위시 정리"], ["win", "당첨 확인"]].filter(([step]) => steps[step]);
  if(!labels.length){ banner($("runBanner"), "실행할 단계를 하나 이상 선택해 주세요.", "err"); batchPlan = null; return; }
  batchPlan = {steps};
  $("batchStepsNote").textContent = ["로그인", ...labels.map(([, label]) => label), "로그아웃", "다음 계정까지 대기"].join(" → ");
  updateBatchEstimate();
  banner($("batchStartBanner"), "", "");
  $("batchModal").style.display = "flex";
  refreshGapHint();
  loadAcctStats(false);
}

function closeBatch(){
  $("batchModal").style.display = "none";
  batchPlan = null;
}

async function startBatch(){
  if(!batchPlan) return;
  const btn = $("btnBatchStart");
  const steps = batchPlan.steps;
  const picked = Array.from(batchPicked);
  if(!picked.length){
    banner($("batchStartBanner"), "참여할 아이디를 하나 이상 체크해 주세요.", "err");
    return;
  }
  btn.disabled = true;
  $("btnBatchCancel").disabled = true;
  try{
    setGapFields(await persistGap(gapInput()));
    const r = await api("/api/batch-start", {
      steps, accounts: picked,
      mode, limit: limitVal(), sort: $("sort").value,
      include_unknown: $("unknown").checked, notion_all: $("notionAll").checked,
      skip_wishlist: !$("wish").checked,
      delay_min: $("delayMin").value === "" ? 5 : Number($("delayMin").value),
      delay_max: $("delayMax").value === "" ? 7 : Number($("delayMax").value),
      gap_sec: gapInput().batch_gap_sec
    });
    if(!r.ok) throw new Error(r.error || "일괄 참여를 시작하지 못했습니다.");
    closeBatch();
    $("btnBatch").disabled = true;
    $("btnStop").disabled = false;
    banner($("runBanner"), `대상 ${r.count}개(체크한 계정만)로 일괄 참여를 시작했습니다.`, "info");
    logSince = 0; $("log").textContent = "";
    refreshLog();
    await refreshStatus();
  }catch(e){
    banner($("batchStartBanner"), e.message || "일괄 참여를 시작하지 못했습니다.", "err");
  }finally{
    btn.disabled = false;
    $("btnBatchCancel").disabled = false;
  }
}

/* ── 위시 정리(발표 완료) ───────────────────────── */
let wishSince = 0, wishPlan = null, wishToken = "", wishBusy = false;

function renderWishPlan(plan){
  wishPlan = plan || null;
  wishToken = (plan && plan.token) || "";
  const sum = $("wishSummary");
  if(!plan){
    sum.style.display = "none";
    $("wishTblWrap").className = "tbl-wrap empty";
    $("wishTblBody").innerHTML = "";
    return;
  }
  sum.style.display = "block";
  sum.textContent = plan.summary || "";
  const cands = plan.candidates || [];
  const rows = cands.map((c, i) => `<tr>
    <td class="num">${i + 1}</td>
    <td><a href="${esc(c.url)}" target="_blank" rel="noreferrer">${esc(c.title || "(상품명 없음)")}</a></td>
    <td class="num">${esc(c.productId)}</td>
    <td class="muted">${esc(c.reason || "")}</td></tr>`);
  if(!rows.length) rows.push('<tr><td colspan="4" class="muted">지울 후보가 없습니다 — 위시와 노션이 이미 맞습니다.</td></tr>');
  $("wishTblBody").innerHTML = rows.join("");
  $("wishTblWrap").className = "tbl-wrap";
  $("btnWishConfirm").disabled = wishBusy || !cands.length;
}

async function refreshWish(){
  let r;
  try { r = await api("/api/wish-status?since=" + wishSince); } catch(e) { return; }
  if(r.lines && r.lines.length){
    const box = $("wishLog");
    box.style.display = "block";
    const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
    box.textContent += (box.textContent ? "\n" : "") + r.lines.join("\n");
    wishSince = r.total;
    if(atBottom) box.scrollTop = box.scrollHeight;
  }
  const running = !!r.running;
  wishBusy = running;
  $("btnWishPreview").disabled = running;
  setPill($("wishPill"), running ? "warn" : ((r.result && r.result.error) ? "bad" : "ok"), running ? "정리 중" : "대기 중");
  if(r.plan) renderWishPlan(r.plan);
  if(running) return;
  const res = r.result || null;
  if(res && res.error){
    banner($("wishBanner"), res.error, "err");
    $("btnWishConfirm").disabled = true;
  } else if(res && res.kind === "preview"){
    banner($("wishBanner"), res.candidates
      ? `미리보기 완료 — 지울 후보 ${res.candidates}개. 목록을 확인한 뒤 [선택 항목 위시에서 삭제]를 눌러 주세요.`
      : "미리보기 완료 — 지울 후보가 없습니다(위시와 노션이 이미 맞습니다).", "info");
  } else if(res && res.kind === "cleanup"){
    banner($("wishBanner"), `위시 정리 끝 — 삭제 ${res.deleted || 0}건 / 실패 ${res.failed || 0}건`
      + (res.skipped ? ` / 건너뜀 ${res.skipped}건` : ""), (res.failed ? "err" : "info"));
    $("btnWishConfirm").disabled = true;
  }
}

async function startWishPreview(){
  wishSince = 0; wishToken = ""; wishPlan = null;
  $("wishLog").textContent = ""; $("wishLog").style.display = "none";
  $("wishSummary").style.display = "none";
  $("wishTblBody").innerHTML = ""; $("wishTblWrap").className = "tbl-wrap empty";
  $("btnWishConfirm").disabled = true;
  banner($("wishBanner"), "위시와 노션을 대조하는 중…", "info");
  const r = await api("/api/wish-preview", {});
  if(!r.ok){ banner($("wishBanner"), r.error || "위시 정리를 시작하지 못했습니다.", "err"); return; }
  refreshWish();
}

async function startWishCleanup(){
  if(!wishToken || !wishPlan){ banner($("wishBanner"), "먼저 [🧹 발표 완료 위시 정리]를 눌러 목록을 확인해 주세요.", "err"); return; }
  let confirmText = "";
  if(wishPlan.risk){
    const answer = prompt("삭제 후보가 전체 위시의 대부분입니다.\n계속하려면 '삭제'라고 입력하세요.");
    if(answer === null) return;
    confirmText = answer.trim();
  }
  const n = wishPlan.candidate_count ?? (wishPlan.candidates || []).length;
  if(!confirm(`위시에서 ${n}개를 지울까요?\n이 작업은 되돌릴 수 없습니다(다시 위시에 담아야 합니다).`)) return;
  $("btnWishConfirm").disabled = true;
  wishSince = 0; $("wishLog").textContent = "";
  const r = await api("/api/wish-cleanup", { token: wishToken, confirm_text: confirmText });
  if(!r.ok){ banner($("wishBanner"), r.error || "삭제를 시작하지 못했습니다.", "err"); $("btnWishConfirm").disabled = false; return; }
  refreshWish();
}

/* ── 이벤트 ─────────────────────────────────────────── */
$("modeSeg").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-mode]");
  if(!b) return;
  mode = b.dataset.mode;
  [...$("modeSeg").children].forEach(x => x.classList.toggle("on", x === b));
  $("notionAllWrap").style.display = mode === "notion" ? "flex" : "none";
});
$("limitChips").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-limit]");
  if(!b) return;
  $("limit").value = b.dataset.limit;
  syncLimitChips();
  $("previewSummary").style.display = "none";
});
$("limit").addEventListener("input", syncLimitChips);
$("btnPreview").onclick = loadPreview;
function syncApplySettings(){
  $("applySettings").style.opacity = $("stepApply").checked ? "" : "0.5";
}
for(const id of ["stepApply", "stepWish", "stepWin"]){
  const checkbox = $(id);
  const key = "kt" + id[0].toUpperCase() + id.slice(1);
  checkbox.checked = lsGet(key, "1") === "1";
  checkbox.onchange = () => {
    lsSet(key, checkbox.checked ? "1" : "0");
    syncApplySettings();
  };
}
syncApplySettings();
$("btnStart").onclick = startRun;
$("btnStop").onclick = stopRun;
$("btnLogin").onclick = openLoginFlow;
$("btnLoginModalClose").onclick = () => closeLoginModal();
$("btnLoginNoId").onclick = () => { closeLoginModal(); doLogin(""); };
$("loginModalList").addEventListener("click", (e) => {
  const b = (e.target && e.target.closest) ? e.target.closest("button[data-idx]") : null;
  if(!b) return;
  pickLoginItem(Number(b.dataset.idx));
});
$("loginModal").addEventListener("click", (e) => {
  if(e.target === $("loginModal")) closeLoginModal();   /* 어두운 바깥을 누르면 닫기 */
});
$("btnLogout").onclick = async () => {
  if(!confirm("카카오 로그아웃할까요?\n저장된 로그인 세션을 지웁니다(다른 계정으로 다시 로그인할 수 있습니다).")) return;
  $("btnLogout").disabled = true;
  try{
    const r = await api("/api/logout", {});
    banner($("runBanner"), r.ok ? "로그아웃했습니다. [🔑 로그인]으로 다시 로그인할 수 있습니다." : (r.error || "로그아웃하지 못했습니다."), r.ok ? "info" : "err");
    await refreshStatus();
  } finally {
    $("btnLogout").disabled = false;
  }
};
$("btnCheckLogin").onclick = async () => {
  const r = await api("/api/check-login", {});
  banner($("runBanner"), "로그인 상태: " + (r.detail || r.state), r.state === "ok" ? "info" : "err");
  refreshStatus();
};
$("btnNotionStats").onclick = openStats;
$("btnStatsRefresh").onclick = loadStats;
$("btnStatsClose").onclick = () => { $("statsModal").style.display = "none"; };
$("statsModal").addEventListener("click", (e) => {
  if(e.target === $("statsModal")) $("statsModal").style.display = "none";   /* 어두운 바깥을 누르면 닫기 */
});
$("btnBatch").onclick = openBatch;
$("btnBatchStart").onclick = startBatch;
$("btnBatchCancel").onclick = closeBatch;
["modalGap", "modalGapUnit"].forEach(id => {
  $(id).addEventListener("input", refreshGapHint);
  $(id).addEventListener("change", async () => {
    const gap = gapInput();
    setGapFields(gap);
    try{ await persistGap(gap); }
    catch(e){ banner($("batchStartBanner"), e.message || "대기 설정을 저장하지 못했습니다.", "err"); }
  });
});
$("batchPickAll").onclick = () => {
  batchPickable().forEach(a => batchPicked.add(a.account));
  renderBatchPick();
};
$("batchPickNone").onclick = () => {
  batchPicked = new Set();
  renderBatchPick();
};
$("batchAcctList").addEventListener("change", e => {
  const id = e.target?.dataset?.pick;
  if(id == null) return;
  if(e.target.checked) batchPicked.add(id); else batchPicked.delete(id);
  renderBatchPick();
  Array.from($("batchAcctList").querySelectorAll("[data-pick]")).find(input => input.dataset.pick === id)?.focus();
});
$("btnLoginWindow").onclick = openLoginWindow;
$("btnAutoClose").onclick = closeAutoModal;
$("btnAutoRun").onclick = runAutoLogin;
$("autoLoginId").addEventListener("change", updateAutoNote);
$("autoPassword").addEventListener("keydown", (e) => {
  if(e.key === "Enter"){ try{ e.preventDefault(); }catch(err){} runAutoLogin(); }
});
$("autoModal").addEventListener("click", (e) => {
  if(e.target === $("autoModal")) closeAutoModal();   /* 어두운 바깥을 누르면 닫기 */
});
document.addEventListener("keydown", (ev) => {
  if(ev.key !== "Escape") return;
  if(autoModalOpen){ try{ ev.preventDefault(); }catch(e){} closeAutoModal(); }
  else if($("statsModal").style.display === "flex"){ try{ ev.preventDefault(); }catch(e){} $("statsModal").style.display = "none"; }
});
$("credList").addEventListener("click", (e) => {
  const b = (e.target && e.target.closest) ? e.target.closest("button[data-cred]") : null;
  if(b) deleteCred(b.dataset.cred);
});
$("btnSaveNotion").onclick = async () => {
  const token = $("tokenNew").value.trim();
  const db = $("dbNew").value.trim();
  if(!token){ banner($("adminBanner"), "노션 API 토큰을 넣어 주세요. (DB ID 는 비워 두면 자동으로 찾습니다)", "err"); return; }
  $("btnSaveNotion").disabled = true;
  try{
    const r = await api("/api/notion-setup", {token, db_id: db, column: $("column").value || ""});
    const extra = r.normalized_db ? ` 주소에서 DB ID 만 추출했습니다(${r.normalized_db}).` : "";
    if(!r.ok){ banner($("adminBanner"), (r.error || "저장하지 못했습니다.") + extra, "err"); await refreshStatus(); return; }
    $("tokenNew").value = "";
    $("dbNew").value = "";
    if(r.columns_error) banner($("adminBanner"), r.columns_error + extra, "err");
    else banner($("adminBanner"), (r.note || `저장했습니다. 담당자 열 '${r.column}' · 이제 토큰·DB ID 는 다시 묻지 않습니다.`) + extra, "info");
    await refreshStatus();
  } finally {
    $("btnSaveNotion").disabled = false;
  }
};
$("dbSelect").addEventListener("change", async () => {
  const v = $("dbSelect").value;
  if(!v) return;
  const r = await api("/api/notion-db", {db_id: v});
  if(r.ok && !r.columns_error)
    banner($("adminBanner"), `DB 를 바꿨습니다 · 담당자 열 ${(r.columns || []).length}개`, "info");
  else banner($("adminBanner"), r.error || r.columns_error || "DB 를 바꾸지 못했습니다.", "err");
  await refreshStatus();
});
$("btnReloadDbs").onclick = async () => {
  const btn = $("btnReloadDbs");
  btn.disabled = true;
  btn.textContent = "찾는 중…";
  try{
    const r = await api("/api/notion-dbs", {});
    if(r.ok) banner($("adminBanner"), `${r.count}개 DB 를 찾았습니다.` + (r.note ? ` ${r.note}` : ""), "info");
    else banner($("adminBanner"), r.error || "DB 를 찾지 못했습니다.", "err");
    await refreshStatus();
  } finally {
    btn.disabled = false;
    btn.textContent = "↻ DB 목록";
  }
};
$("btnNotionOff").onclick = async () => {
  if(!confirm("노션 기록을 끌까요? (저장된 토큰은 지우지 않고 끄기만 합니다)")) return;
  const r = await api("/api/notion-disable", {});
  banner($("adminBanner"), r.ok ? "노션 기록을 껐습니다. 다시 켜려면 위에서 토큰·DB ID 를 저장하세요." : r.error, r.ok ? "info" : "err");
  refreshStatus();
};
$("column").addEventListener("change", async () => {
  const v = $("column").value;
  if(!v) return;
  const r = await api("/api/column", {column: v});
  if(r.ok && $("columnBanner").dataset.kind !== "err")
    banner($("columnBanner"), `'${r.column}' 열로 기억했습니다. 다음 실행에도 이 열이 기본입니다.`, "info");
});
$("btnReloadCols").onclick = async () => {
  const btn = $("btnReloadCols");
  btn.disabled = true;
  btn.textContent = "불러오는 중…";
  try{
    const r = await api("/api/notion-columns", {});
    if(r.ok) banner($("columnBanner"), `담당자 열 ${(r.columns || []).length}개를 노션에서 다시 읽었습니다.`, "info");
    else banner($("columnBanner"), (r.error || "열 목록을 읽지 못했습니다.") + " — 토큰·DB ID·DB 연결(⋯ → 연결)을 확인해 주세요.", "err");
    await refreshStatus();
  } finally {
    btn.disabled = false;
    btn.textContent = "↻ 새로고침";
  }
};
$("column").addEventListener("change", () => { $("previewSummary").style.display = "none"; });

/* ── 계정 메모장 · 완료 알람 이벤트 ─────────────── */
$("loginId").addEventListener("change", () => lsSet(LOGIN_ID_KEY, $("loginId").value));
$("btnReloadAccounts").onclick = async () => {
  await loadAccounts(false);
  renderAcctModal();
  renderCredList();
};
$("tabAcctList").onclick = () => setAcctTab("list");
$("tabAcctNote").onclick = () => setAcctTab("note");
$("btnSaveAccounts").onclick = async () => {
  const btn = $("btnSaveAccounts");
  btn.disabled = true;
  $("accountsEditState").textContent = "저장 중…";
  try{
    const r = await api("/api/accounts", {text: $("accountsText").value});
    if(!r.ok){
      banner($("acctBanner"), r.error || "저장하지 못했습니다.", "err");
      $("accountsEditState").textContent = "저장 실패";
      return;
    }
    renderAccounts(r);
    $("accountsText").value = r.text || "";
    renderAcctModal();
    banner($("acctBanner"), `메모장에 저장했습니다 · 아이디 ${r.count}개 (${r.name || "accounts.txt"})`
      + (r.backup ? ` · 이전 내용은 ${r.backup} 로 백업` : ""), "info");
    $("accountsEditState").textContent = "저장됨 " + (r.saved_at || "");
  } finally {
    btn.disabled = false;
  }
};
$("btnManageAccounts").onclick = openAcctModal;
$("btnLoginManage").onclick = openAcctModal;
$("btnAcctClose").onclick = closeAcctModal;
$("btnAcctCancelEdit").onclick = () => { resetAcctForm(); banner($("acctBanner"), "", ""); };
$("btnAcctSave").onclick = saveAcct;
$("acctValue").addEventListener("keydown", (e) => { if(e.key === "Enter"){ e.preventDefault(); saveAcct(); } });
$("acctLabel").addEventListener("keydown", (e) => { if(e.key === "Enter"){ e.preventDefault(); saveAcct(); } });
$("btnAcctStats").onclick = () => loadAcctStats(true);
$("acctModalList").addEventListener("change", e => {
  const input = e.target;
  if(input.dataset.save) setAcctPassword(input.dataset.save, input.closest(".acct-row").querySelector("[data-pw]"), input.checked);
  if(input.dataset.map && input.value) setAcctMapping(input.dataset.map, input.value, input);
});
$("acctModalList").addEventListener("keydown", e => {
  if(e.key !== "Enter" || !e.target.dataset.pw) return;
  e.preventDefault();
  if(e.target.closest(".acct-row").querySelector("[data-save]").checked)
    setAcctPassword(e.target.dataset.pw, e.target, true);
});
$("acctModalList").addEventListener("click", e => {
  if(e.target.dataset.unmap) setAcctMapping(e.target.dataset.unmap, "", e.target);
});
$("acctModalList").addEventListener("click", (e) => {
  const b = (e.target && e.target.closest) ? e.target.closest("button") : null;
  if(!b) return;
  if(b.dataset.edit) editAcct(b.dataset.edit);
  else if(b.dataset.del) deleteAcct(b.dataset.del);
});
$("acctModal").addEventListener("click", (e) => {
  if(e.target === $("acctModal")) closeAcctModal();   /* 어두운 바깥을 누르면 닫기 */
});
document.addEventListener("keydown", (ev) => {
  if(ev.key === "Escape" && $("acctModal").style.display === "flex"){ try{ ev.preventDefault(); }catch(e){} closeAcctModal(); }
  else if(ev.key === "Escape" && $("batchModal").style.display === "flex"){ try{ ev.preventDefault(); }catch(e){} closeBatch(); }
});
$("btnWishPreview").onclick = startWishPreview;
$("btnWishConfirm").onclick = startWishCleanup;
$("alarmOn").addEventListener("change", async () => {
  alarmOn = $("alarmOn").checked;
  lsSet(ALARM_KEY, alarmOn ? "1" : "0");
  renderAlarm();
  if(alarmOn && notifSupported() && Notification.permission === "default") await askAlarmPermission();
});
$("alarmSound").addEventListener("change", () => {
  soundOn = $("alarmSound").checked;
  lsSet(SOUND_KEY, soundOn ? "1" : "0");
  if(soundOn) chime();      /* 켤 때 한 번 들려 주어 소리를 확인할 수 있게 */
});
$("btnAlarmPerm").onclick = askAlarmPermission;
$("notionAllWrap").style.display = "flex";
syncLimitChips();
renderAlarm();
setWinOpen(lsGet(WIN_OPEN_KEY, "0") === "1");     /* 지난번 상태 기억(기본: 접힘) */
$("winToggle").onclick = () => setWinOpen($("winBody").hidden);
loadAccounts(true);

refreshStatus();
refreshLog();
refreshWish();
$("btnReloadWinners").onclick = refreshWinners;
$("winAccount").onchange = renderWinners;
$("winReviewOnly").onchange = renderWinners;
refreshWinners();
refreshExcludedCount();
setInterval(refreshStatus, 5000);
setInterval(updateBatchCountdown, 1000);
setInterval(refreshLog, 1200);
setInterval(refreshWish, 1200);
setInterval(refreshWinners, 30000);
</script>
</body>
</html>
"""


def main_cli(argv=None) -> int:
    ap = argparse.ArgumentParser(description="카카오 체험단 자동 신청 — 내 PC용 웹 조종판")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"포트 (기본 {DEFAULT_PORT})")
    ap.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않음")
    args = ap.parse_args(argv)
    serve(port=args.port, open_browser=not args.no_browser)
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())

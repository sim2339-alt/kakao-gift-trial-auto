# -*- coding: utf-8 -*-
"""
카카오톡 선물하기 '선물 체험단' 자동 신청 도우미 (모바일 에뮬레이션)

사용법
  python main.py --login            최초 1회: 브라우저에서 카카오 로그인 후 세션 저장
  python main.py --login --login-id mom@kakao.com   로그인 아이디만 미리 채운 채 로그인 창 열기
  python main.py --dry-run          실제 신청 없이 오늘 후보 목록만 확인
  python main.py --limit 100        후보 상위 100개 실제 신청 (기본값 100)
  python main.py --limit 0          지금 신청 가능한 후보 전체 신청 (0 = 제한 없음)

주의
  - 본인 계정으로만 사용하세요. 계정 공유·대량 자동화는 이용약관 위반이 될 수 있습니다.
  - 로그인 정보(비밀번호)는 이 스크립트 어디에도 저장되지 않습니다.
    로그인 세션은 ./kakao_profile 폴더(브라우저 프로필)와 kakao_state.json(세션 백업)에만 남습니다.
  - 로그인은 반드시 '데스크톱 웹 로그인' 경로로 합니다(아래 _login_url 설명 참고).
    모바일 화면에서 로그인 버튼을 누르면 카카오톡 앱 안내로 빠져 PC에서는 로그인이 완결되지 않습니다.

신청 순서(2026-11-20 실측, gift 번들 chunk-TXTX3FXH / chunk-2BRB6BUS 기준)
  1) 상세 페이지: 상품을 위시(선물함)에 담기  ← 이 단계를 건너뛰면 상세 페이지가 신청을 막습니다.
  2) 상세 페이지: [선물 체험단 신청하기] → 옵션이 있는 캠페인은 옵션 선택 레이어에서 하나 고름
  3) 신청 페이지(/apply?optionId=…): 신청 완료하기 → POST /a/partner-trial/api/v1/trial-campaigns/apply
  · 신청 페이지는 옵션을 화면에서 고르지 않고 URL query 의 optionId 만 읽습니다.
    optionId 없이 들어가면 옵션 칸이 빈 채로 신청되어 서버가 거부하고
    '체험단에 응모하지 못했어요 / 고객센터로 문의해 주세요' 팝업이 뜨게 됩니다.
"""

from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import http.cookiejar
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# 0. 상수 (2026-11-20 실측 기준)
# ---------------------------------------------------------------------------
APP_VERSION = "3.6.2"
# 실행 로그 맨 위에 찍는 판(버전·커밋) — 사용자가 구버전으로 실행 중인지 바로 알 수 있게 한다.
# ZIP 배포본에는 .git 이 없으므로 그때는 '커밋 확인 불가 · ZIP 배포본' 으로 표시한다.
BUILD_COMMIT_ENV = "KGT_COMMIT"
# ZIP 배포본에는 .git 이 없어 커밋을 알 수 없다 — 배포할 때 이 파일에 커밋 해시를 적어 넣는다.
BUILD_COMMIT_FILE = "build_commit.txt"
BASE = "https://gift.kakao.com"
LIST_API = BASE + "/a/partner-trial/api/v1/trial-campaigns"
HISTORY_API = BASE + "/a/partner-trial/api/v1/trial-campaigns/apply"
APPLY_HISTORY_REFERER = BASE + "/giftbox/trial-campaign?tab=applied"
STEPS = ("apply", "wish", "win")
STEP_LABELS = {"apply": "체험단 응모", "wish": "위시리스트 해제", "win": "당첨 확인"}
WINNER_STATE_FILE = "kakao_winners.json"
APPLY_API_PATH = "/a/partner-trial/api/v1/trial-campaigns/apply"
DETAIL_PAGE = BASE + "/giftbox/trial-campaign/{cid}"
APPLY_PAGE = BASE + "/giftbox/trial-campaign/{cid}/apply"
# 신청 페이지가 실제로 쓰는 캠페인 상세(옵션 목록·위시 필요 여부·신청 여부).
DETAIL_API = BASE + "/a/partner-trial/api/v1/trial-campaigns/{cid}"
# 상품 위시(선물함) 담김 여부. 응답: {"wished": bool, "visibleTo": "others"|"me"|null}
WISH_STATE_API = BASE + "/a/product-detail/v1/items/{pid}/wishes/wish"
# 위시(선물함) 전체 목록 — 2026-12-02 gift 번들 chunk-CD2TIRVS 실측
#   응답: {"wishList": {"contents": [{product: {...}, alternativeProducts: [...]}], "last": bool}, "nextKey": "..."}
WISH_LIST_API = BASE + "/a/v1/wish/wishes/all"
WISH_LIST_REFERER = BASE + "/giftbox/wish"
WISH_LIST_PAGE_SIZE = 50
# 실측(2026-12-08): 위시가 1,000개를 넘는 계정에서 nextKey 요청에 size 를 빼면 한 페이지가 10개만 와
# 100페이지 상한(1,000개)을 넘겨 목록 조회가 통째로 실패했다. nextKey 요청에도 size=50 을 붙이고
# 상한은 넉넉히(1,000페이지 = 5만 개) 두되, seen 커서로 무한루프만 막는다.
WISH_LIST_MAX_PAGES = 1000
# 위시 해제 — 2026-12-02 실측으로 살아 있는 주소는 첫 번째(DELETE, 미로그인 시 401).
# 나머지는 화면·API 개편에 대비한 후보(지금은 404).
WISH_DELETE_APIS = (
    BASE + "/a/v1/items/{pid}/wishes/wish",
    BASE + "/a/product-detail/v1/items/{pid}/wishes/wish",
    BASE + "/a/v2/items/{pid}/wishes/wish",
)
# 위시 정리 안전장치 — 노션 조회가 0건·소수건일 때 전량 삭제되는 사고를 막는다.
WISH_MIN_NOTION_ROWS = 10
# 삭제 후보가 위시의 이 비율을 넘으면 '위험'으로 보고 한 번 더 확인을 받는다.
WISH_RISK_SHARE = 0.8
WISH_RISK_MIN_COUNT = 5
# 신청이 거부될 때 화면에 뜨는 catch-all 팝업 문구(번들 chunk-2BRB6BUS 실측)
APPLY_DENIED_TEXT = "체험단에 응모하지 못했어요"

# 모바일 UA 필수: 데스크톱 UA로 접근하면 PC 제한(/pc-restricted) 화면으로 막힐 수 있음
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
DEVICE_CANDIDATES = ["iPhone 14", "iPhone 13", "iPhone 12"]
PROFILE_DIR = "kakao_profile"
LOG_DIR = Path("logs")

# 로그인 전용(데스크톱) 설정 — 자세한 이유는 _login_url() 주석 참고
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DESKTOP_VIEWPORT = {"width": 1280, "height": 900}
# 카카오 '웹 로그인(OAuth 코드)' 입구 — gift 세션 쿠키를 실제로 발급하는 유일한 경로
AUTH_WEB = "https://shopping-userauth-web.kakao.com"
GIFT_WEB_LOGIN = BASE + "/a/v1/web/login"
LOGIN_TARGET = BASE + "/giftbox/trial-campaign"
# 로그인한 계정 정보(닉네임)를 돌려주는 gift 화면 "헤더" API.
#   gift.kakao.com 화면이 상단 헤더(닉네임·장바구니 수)를 그릴 때 withCredentials(세션 쿠키)로 부르는 주소 그대로다.
#   로그인 전에는 서버가 {} 를, 로그인 세션이 있으면 {"user": {"nickname": "…"}, …} 를 돌려준다.
#   (번들 chunk-L6SSRCUH.js 실측: nickname$ = header 응답의 user?.nickname)
USER_INFO_API = BASE + "/a/v1/header"
# 같은 세션이면 이 시간 동안은 헤더 API 를 다시 부르지 않는다(화면이 5초마다 상태를 새로 그리므로).
USER_INFO_CACHE_SECONDS = 60
# 로그인 세션 백업(storage_state) — .gitignore 에 등록되어 있음
STATE_FILE = "kakao_state.json"
LOGIN_WAIT_SECONDS = 180
LOGIN_POLL_SECONDS = 2
# 로그인 아이디(계정 메모장에서 고른 값) 미리 채우기 — 아이디만 채우고 비밀번호는 채우지 않는다.
LOGIN_ID_FILL_WAIT_SECONDS = 8.0
LOGIN_ID_SELECTORS = (
    'input[name="loginId"]',
    'input#loginId--1',
    'input#loginId',
    'input[autocomplete="username"]',
    'input[placeholder*="카카오메일"]',
    'input[placeholder*="이메일"]',
    'input[placeholder*="전화번호"]',
    'input[type="email"]',
    'input[type="text"]',
)
# 아이디를 채운 직후 커서(포커스)를 옮길 비밀번호 칸 — 마우스 없이 바로 키보드로 입력하기
LOGIN_PASSWORD_SELECTORS = (
    'input[name="password"]',
    'input#password--2',
    'input#password',
    'input[type="password"]',
    'input[autocomplete="current-password"]',
)
# 비밀번호 칸 커서 — 화면이 늦게 그려지거나 창이 앞으로 안 나올 수 있어 잠깐 반복해 본다.
LOGIN_FOCUS_WAIT_SECONDS = 3.0
LOGIN_FOCUS_RETRY_MS = 250
# 비밀번호 칸이 그려지기를 기다릴 때 쓰는 묶음 셀렉터(한 번만 기다린다).
LOGIN_PASSWORD_WAIT_SELECTOR = ('input[type="password"], input[name="password"], '
                                'input[autocomplete="current-password"]')

# 목록 API 정렬은 CREATED_AT만 허용된다.
# sortProperty=APPLY_COUNT 는 서버가 HTTP 400 을 돌려주므로, 인기순은 받아온 뒤 로컬에서 정렬한다.
LIST_SORT_PROPERTY = "CREATED_AT"
PAGE_SIZE = 50

# ---------------------------------------------------------------------------
# 0-B. 노션 기록 상수 (선택 사항 — notion_secret.json 이 있을 때만 동작)
#   ⚠️ notion_secret.json 에는 API 토큰이 들어 있으므로 절대 커밋하지 않는다(.gitignore 등록).
# ---------------------------------------------------------------------------
NOTION_SECRET_FILE = "notion_secret.json"
NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
NOTION_DEFAULT_COLUMN = "메인.엽"   # 참가자 열 기본값
NOTION_DEFAULT_DB_ID = "41a27dbe-a669-8193-9138-de51fa8dfb1c"   # 신엽 님 현황표(입력 시 기본값)
NOTION_TIMEOUT = 15
NOTION_TEXT_MAX = 2000
# 참가자 열이 아닌 rich_text 메타 열(설정 시 열 목록에서 잴 제외)
NOTION_META_COLUMNS = ("단계", "옵션", "메커니즘", "마감일·모집현황")
# 노션 ID 형태: 하이픈 없는 32자 hex 또는 8-4-4-4-12 UUID.
# 웹 UI·설정에 페이지/DB 전체 URL 을 붙여넣어도 여기서 ID 만 뽑아 쓴다.
NOTION_ID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{32})")
# 마지막으로 실패한 노션 스키마 조회 사유(웹 화면의 '열 목록을 못 읽음' 안내에 쓴다)
NOTION_LAST_ERROR: dict = {"db_id": None, "message": None}
# DB 목록 검색(POST /v1/search) 실패 사유 — 스키마 조회 실패(NOTION_LAST_ERROR)와 섞이지 않게 따로 둔다
NOTION_LAST_SEARCH_ERROR: dict = {"message": None}
# DB ID 를 모를 때: 토큰으로 연결된 DB 를 찾는다(POST /v1/search)
NOTION_SEARCH_PAGE_SIZE = 20
NOTION_SEARCH_PAGES_MAX = 3

# 신청 개수 기본값 (대화형 실행에서 Enter 만 눌렀을 때)
LIMIT_DEFAULT = 100
LIMIT_DEFAULT_UNCHECKED = 100   # 노션 미체크 모드(1번) 기본값
# 개수 0(또는 'all'/'전체')은 '제한 없음 = 후보 전부'를 뜻한다.
# 신청 1건을 마친 뒤 다음 상품으로 넘어가기 전 대기(짧게). 긴 대기는 [신청 완료하기] 직전에 한다.
GAP_MIN, GAP_MAX = 0.5, 1.0

# ---------------------------------------------------------------------------
# 1. 사용자 맞춤 필터 기본값 (config.json 이 있으면 그 값으로 덮어쓴다)
#    카테고리 ID와 이름은 gift.kakao.com 실제 응답에서 확인한 값.
# ---------------------------------------------------------------------------
DEFAULT_FILTER = {
    # 허용 대분류: 식품(93, 250) / 리빙(94) / 패션(96) / 디지털·가전(97)
    "allow_l1_ids": [93, 94, 96, 97, 250],
    # 제외 대분류: 뷰티(95, 243) / 향수·바디(244) / 레저·스포츠·골프(99)
    "deny_l1_ids": [95, 243, 244, 99],
    # 유아동·반려(98)는 아래 하위 카테고리만 허용 (키즈·아동용품)
    "allow_l2_ids_under_98": [138, 139, 141],
    # 제외 하위 카테고리: 신생아선물세트(136), 임신·출산·육아(144), 반려동물(314), 뷰티가전(161)
    "deny_l2_ids": [136, 144, 314, 161],
    # 상품명에 아래 단어가 있으면 제외
    "deny_keywords": [
        "신생아", "배냇저고리", "딸랑이", "치발기", "젖병", "분유", "아기띠",
        "임산부", "산모", "수유", "유축", "이유식", "기저귀",
        "반려동물", "반려", "강아지", "고양이", "사료", "캣타워", "펫",
        "탈모", "염색", "립스틱", "틴트", "파운데이션", "아이섀도",
        "선크림", "세럼", "앰플", "마스크팩", "아이라이너", "쿠션팩트",
        "골프", "스포츠", "등산", "헬스",
    ],
}


def git_commit_hash(base_dir: Path | None = None) -> str:
    """프로그램 폴더의 .git 에서 지금 체크아웃된 커밋의 짧은 해시를 읽는다(없으면 빈 문자열)."""
    base = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parent
    git_dir = base / ".git"
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        head = ""
    value = ""
    if head.startswith("ref:"):
        ref = head.split(":", 1)[1].strip()
        try:
            value = (git_dir / ref).read_text(encoding="utf-8").strip()
        except OSError:
            try:                      # refs 가 packed-refs 에만 있는 경우
                for line in (git_dir / "packed-refs").read_text(encoding="utf-8").splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[1] == ref:
                        value = parts[0]
                        break
            except OSError:
                pass
    elif head:
        value = head              # detached HEAD — 커밋 해시가 그대로 들어 있다
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", value or ""):
        return value[:7]
    # ZIP 배포본(.git 없음) — 배포할 때 넣어 둔 build_commit.txt 로 판을 확인한다.
    try:
        stamped = (base / BUILD_COMMIT_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return stamped[:7] if re.fullmatch(r"[0-9a-fA-F]{7,40}", stamped or "") else ""


def version_text() -> str:
    """로그 맨 위에 찍는 한 줄 — 예: '[버전] v3.2 (4c9a184)'"""
    commit = (os.environ.get(BUILD_COMMIT_ENV) or "").strip() or git_commit_hash()
    return f"[버전] v{APP_VERSION} ({commit or '커밋 확인 불가 · ZIP 배포본'})"


def load_filter() -> dict:
    """config.json 이 있으면 기본값 위에 덮어쓴다(비개발자가 기준을 바꿀 때 사용)."""
    cfg = json.loads(json.dumps(DEFAULT_FILTER, ensure_ascii=False))
    path = Path("config.json")
    if path.exists():
        try:
            user_cfg = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
                print(f"[설정] config.json 적용: {path.resolve()}")
        except Exception as exc:  # 설정 파일이 깨져도 기본값으로 계속 진행
            print(f"[경고] config.json 을 읽지 못했습니다({exc}). 기본 기준으로 진행합니다.")
    return cfg


# ---------------------------------------------------------------------------
# 2. HTTP (표준 라이브러리만 사용 → 설치 실패 요인 최소화)
# ---------------------------------------------------------------------------
_SESSION_OPENER = None  # 저장된 세션 쿠키를 붙인 요청기(세션 파일이 바뀌면 다시 생성)
_SESSION_OPENER_SIG = None   # 위 요청기를 만들 때의 세션 파일 지문((exists, mtime_ns, size))
# 마지막으로 읽은 계정 정보(닉네임) — {"sig": 세션 파일 지문, "at": 읽은 시각, "value": dict|None}
_USER_CACHE: dict = {"sig": None, "at": 0.0, "value": None}


def _load_state_cookies(path: str | None = None) -> list:
    """kakao_state.json(storage_state)에서 쿠키 목록만 꺼낸다. 값은 절대 출력하지 않는다.

    path 를 주지 않으면 지금 시점의 STATE_FILE 을 읽는다(기본 인자에 경로를 묶어 두면
    STATE_FILE 을 바꿔도 옛 경로를 계속 보게 되므로 함수 안에서 해석한다).
    """
    p = Path(path or STATE_FILE)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    cookies = data.get("cookies") or []
    return [c for c in cookies if c.get("name") and c.get("domain")]


def _cookie_jar(cookies: list | None = None) -> http.cookiejar.CookieJar:
    """storage_state 쿠키 → urllib 용 CookieJar (--dry-run 신청이력 조회에 사용)."""
    jar = http.cookiejar.CookieJar()
    for c in (_load_state_cookies() if cookies is None else cookies):
        try:
            expires = c.get("expires")
            expires = int(expires) if expires and float(expires) > 0 else None
            jar.set_cookie(http.cookiejar.Cookie(
                version=0, name=c["name"], value=c.get("value", ""),
                port=None, port_specified=False,
                domain=c["domain"], domain_specified=True,
                domain_initial_dot=str(c["domain"]).startswith("."),
                path=c.get("path") or "/", path_specified=True,
                secure=bool(c.get("secure")), expires=expires, discard=False,
                comment=None, comment_url=None, rfc2109=False,
                rest={"HttpOnly": None} if c.get("httpOnly") else {},
            ))
        except Exception:
            continue
    return jar


def _state_file_signature(path: str | None = None) -> tuple:
    """세션 파일의 지문 (존재, mtime_ns, 크기).

    웹 조종판(web_ui.py)은 오래 살아 있는 프로세스라, 로그아웃/다른 계정 로그인으로
    kakao_state.json 이 지워지거나 다시 만들어져도 예전 쿠키를 계속 쓰면 안 된다.
    이 지문이 달라지면 _session_opener() 가 새 CookieJar 를 만든다.
    """
    try:
        st = Path(path or STATE_FILE).stat()
        return (True, st.st_mtime_ns, st.st_size)
    except OSError:
        return (False, 0, 0)


def reset_session_cache():
    """세션 쿠키 요청기·계정 정보 캐시를 버린다(로그아웃/계정 전환 직후)."""
    global _SESSION_OPENER, _SESSION_OPENER_SIG
    _SESSION_OPENER = None
    _SESSION_OPENER_SIG = None
    _USER_CACHE.update({"sig": None, "at": 0.0, "value": None})


def _session_opener():
    """저장된 세션 쿠키를 붙인 요청기. 세션 파일(존재·mtime·크기)이 바뀌면 새로 만든다."""
    global _SESSION_OPENER, _SESSION_OPENER_SIG
    sig = _state_file_signature()
    if _SESSION_OPENER is None or sig != _SESSION_OPENER_SIG:
        jar = _cookie_jar()
        _SESSION_OPENER = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar)) if len(jar) else False
        _SESSION_OPENER_SIG = sig
    return _SESSION_OPENER or None


def fetch_json(url: str, timeout: int = 20, use_session: bool = False):
    """(status, data, error) 반환. 로그인 관련 401 은 예외 대신 상태코드로 돌려준다."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": MOBILE_UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": BASE + "/giftbox/trial-campaign",
        },
    )
    opener = _session_opener() if use_session else None
    try:
        if opener is not None:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(raw), None
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw), None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except Exception:
            data = None
        return exc.code, data, raw[:300]
    except Exception as exc:
        return None, None, str(exc)


def collect_campaigns(max_pages: int) -> list:
    """진행 중(IN_PROGRESS) 체험단 전체를 페이지 순회로 수집."""
    items, page, total = [], 0, None
    while page < max_pages:
        url = (
            f"{LIST_API}?status=IN_PROGRESS&page={page}&size={PAGE_SIZE}"
            f"&sortProperty={LIST_SORT_PROPERTY}&sortDir=DESC"
        )
        status, data, err = fetch_json(url)
        if status != 200 or not isinstance(data, dict):
            print(f"[오류] 목록 API 실패 (page={page}, status={status}, {err})")
            break
        total = data.get("totalCount", total)
        batch = data.get("contents") or []
        items.extend(batch)
        if data.get("isLast") or not batch:
            break
        page += 1
        time.sleep(random.uniform(0.4, 0.9))
    if total is not None:
        print(f"[수집] 진행 중 체험단 {len(items)}개 (서버 totalCount={total})")
    return items


def collect_applied_ids() -> set | None:
    """이미 신청한 캠페인 ID 집합. 로그인 세션이 없으면 401 → None."""
    applied, page = set(), 0
    while page < 30:
        status, data, err = fetch_json(f"{HISTORY_API}?page={page}&size=50", use_session=True)
        if status == 401:
            print("[안내] 신청 이력 조회는 로그인이 필요합니다(저장된 세션 없음/만료).")
            print("       웹 조종판의 [🔑 로그인](또는 scripts\run_login.bat)으로 한 번 로그인하면 다음부터 신청 이력까지 자동으로 걸러집니다.")
            return None
        if status != 200 or not isinstance(data, dict):
            print(f"[경고] 신청 이력 조회 실패 (status={status}, {err})")
            return None
        batch = data.get("contents") or []
        for row in batch:
            cid = row.get("campaignId")
            if cid:
                applied.add(cid)
        if data.get("isLast") or not batch:
            break
        page += 1
    print(f"[수집] 이미 신청한 체험단 {len(applied)}개")
    return applied


# ---------------------------------------------------------------------------
# 3-B. 실행 중지 · 로그인 상태 (터미널·웹 조종판 공용)
# ---------------------------------------------------------------------------
_STOP = {"flag": False}


def request_stop():
    """진행 중인 신청 루프에 중단을 요청한다(다음 상품으로 넘어가기 전에 멈춘다)."""
    _STOP["flag"] = True


def reset_stop():
    """중단 요청을 지운다(새 실행을 시작할 때)."""
    _STOP["flag"] = False


def stop_requested() -> bool:
    return bool(_STOP["flag"])


def _mask_user_key(key: str | None) -> str | None:
    """계정 식별자를 화면에 보여 줄 수 있게 가린다(끝 4자리만). 값 자체는 저장·출력하지 않는다."""
    if not key:
        return None
    tail = str(key)[-4:]
    return f"ID …{tail}" if len(str(key)) > 4 else "ID …"


def fetch_account(timeout: int = 15, max_age: float | None = None) -> dict | None:
    """지금 세션 쿠키로 gift 헤더 API(/a/v1/header)를 불러 로그인 계정(닉네임)을 읽는다.

    반환: None(세션 없음·읽기 실패) 또는
          {"nickname": str|None, "masked_key": str|None, "source": "/a/v1/header"}
    닉네임이 비어 있으면 masked_key 만으로도 계정이 바뀌었는지 알아볼 수 있다.
    """
    if max_age is None:
        max_age = USER_INFO_CACHE_SECONDS
    if not _load_state_cookies():
        return None
    sig = _state_file_signature()
    now = time.time()
    if _USER_CACHE.get("sig") == sig and (now - float(_USER_CACHE.get("at") or 0)) < max_age:
        value = _USER_CACHE.get("value")
        return dict(value) if value else None

    status, data, _err = fetch_json(USER_INFO_API, timeout=timeout, use_session=True)
    account = None
    if status == 200 and isinstance(data, dict):
        user = data.get("user") if isinstance(data.get("user"), dict) else None
        if user:
            nickname = str(user.get("nickname") or "").strip() or None
            key = None
            for name in ("id", "userId", "userNo", "userKey", "memberId",
                         "serviceUserId", "kakaoUserId", "uuid"):
                if user.get(name) not in (None, ""):
                    key = str(user.get(name))
                    break
            account = {"nickname": nickname, "masked_key": _mask_user_key(key),
                       "source": USER_INFO_API}
    _USER_CACHE.update({"sig": sig, "at": now, "value": account})
    return dict(account) if account else None


def login_state() -> dict:
    """저장된 세션으로 신청 이력 API 를 한 번 호출해 로그인 상태를 보고, 계정 닉네임도 함께 읽는다.

    반환: {"state": "ok"|"none"|"unknown", "detail": 사람이 읽을 안내,
           "nickname": str|None, "account": {"nickname", "masked_key"}|None}
    """
    if not _load_state_cookies():
        return {"state": "none", "nickname": None, "account": None,
                "detail": "저장된 세션이 없습니다. [로그인 창 열기]로 한 번 로그인해 주세요."}
    status, _data, err = fetch_json(f"{HISTORY_API}?page=0&size=1", use_session=True)
    if status == 200:
        account = fetch_account()
        nickname = (account or {}).get("nickname")
        masked = (account or {}).get("masked_key")
        detail = "신청 이력 API 200 — 로그인 유지 중"
        if nickname:
            detail += f" · 계정: {nickname}" + (f" ({masked})" if masked else "")
        elif masked:
            detail += f" · 계정: {masked}"
        elif account:
            detail += " · 계정 이름은 확인하지 못했습니다"
        return {"state": "ok", "detail": detail, "nickname": nickname, "account": account}
    if status == 401:
        return {"state": "none", "nickname": None, "account": None,
                "detail": "세션이 만료됐습니다(401). [로그인 창 열기]로 다시 로그인해 주세요."}
    return {"state": "unknown", "nickname": None, "account": None,
            "detail": f"확인 실패(HTTP {status} {str(err or '')[:60]})"}


def logout(profile_dir: str | None = None, state_file: str | None = None,
           quiet: bool = False) -> dict:
    """저장된 카카오 로그인 세션을 지운다(쿠키 백업 + 브라우저 프로필).

    지운 뒤에는 다음 로그인 때 다른 계정으로 로그인할 수 있다.
    반환: {"ok": bool, "removed": [...], "failed": [...], "cookies": N, "detail": "..."}
    프로필 폴더를 지우므로, 브라우저 창이 열려 있으면 일부 파일이 잠겨 실패할 수 있다.
    """
    def say(msg: str):
        if not quiet:
            print(msg)

    pf = Path(profile_dir or PROFILE_DIR)
    sf = Path(state_file or STATE_FILE)
    # 이 프로세스에 캐시된 세션 쿠키·계정 정보를 먼저 버린다(로그아웃 뒤 다른 계정으로 전환).
    reset_session_cache()
    removed, failed = [], []
    cookies = 0
    try:
        forget_session_account()
    except OSError:
        failed.append(Path(SESSION_ACCOUNT_FILE).name)
    try:
        cookies = len(_load_state_cookies(str(sf)))
    except Exception:
        cookies = 0

    if sf.exists():
        try:
            sf.unlink()
            removed.append(sf.name)
        except Exception as exc:
            failed.append(f"{sf.name}({type(exc).__name__})")

    if pf.exists():
        try:
            shutil.rmtree(pf)
            removed.append(pf.name + "/")
        except Exception as exc:
            failed.append(f"{pf.name}/({type(exc).__name__})")

    # 지운 뒤에도 한 번 더 비운다(지우기 직전에 잡혀 있던 쿠키로 다시 만들지 않도록).
    reset_session_cache()

    ok = not failed
    if ok:
        detail = "로그아웃했습니다. 다음 로그인은 다른 계정으로도 할 수 있습니다."
    else:
        detail = ("일부 세션 파일을 지우지 못했습니다(브라우저 창이 열려 있으면 닫고 다시 시도). "
                  f"남은 파일: {', '.join(failed)}")
    say("")
    if ok:
        say(f"[완료] 로그아웃했습니다. 지운 항목: {', '.join(removed) if removed else '없음(이미 로그아웃 상태)'}"
            f" / 저장돼 있던 쿠키 {cookies}개")
        say("       이제 웹 조종판의 [🔑 로그인]으로 다른 계정에 로그인할 수 있습니다.")
    else:
        say(f"[경고] {detail}")
    return {"ok": ok, "removed": removed, "failed": failed, "cookies": cookies, "detail": detail}


# ---------------------------------------------------------------------------
# 3. 필터링 / 정렬
# ---------------------------------------------------------------------------
def classify(item: dict, flt: dict):
    """(판정, 사유) 반환. 판정: allow(신청 대상) / hold(카테고리 미확인 → 보류) / deny(제외)."""
    views = item.get("displayCategoryViews") or []
    title = item.get("campaignTitle") or ""

    # 카테고리 정보가 없는 상품은 함부로 신청하지 않고 '보류'로 분리한다.
    if not views:
        if category_blank_keyword_ok(title, flt):
            return "hold", "카테고리 미확인(보류)"
        return "deny", "카테고리 미확인 + 제외 키워드"

    for v in views:
        lid = v.get("ldisplayCategoryId")
        mid = v.get("mdisplayCategoryId")
        lname = v.get("ldisplayCategoryName") or ""
        mname = v.get("mdisplayCategoryName") or ""
        if lid in flt["deny_l1_ids"]:
            return "deny", f"제외 카테고리({lname}>{mname})"
        if mid in flt["deny_l2_ids"]:
            return "deny", f"제외 하위카테고리({mname})"
        if "뷰티" in lname or "골프" in mname or "스포츠" in mname \
                or "반려" in mname or "동물" in mname:
            return "deny", f"제외 카테고리({lname}>{mname})"

    allowed = False
    for v in views:
        lid = v.get("ldisplayCategoryId")
        mid = v.get("mdisplayCategoryId")
        if lid in flt["allow_l1_ids"]:
            allowed = True
        elif lid == 98 and mid in flt["allow_l2_ids_under_98"]:
            allowed = True
    if not allowed:
        v = views[0]
        return "deny", f"허용 범위 밖({v.get('ldisplayCategoryName')}>{v.get('mdisplayCategoryName')})"

    for kw in flt["deny_keywords"]:
        if kw and kw in title:
            return "deny", f"제외 키워드({kw})"
    return "allow", "허용"


def category_blank_keyword_ok(title: str, flt: dict) -> bool:
    """카테고리가 비어 있는 상품을 키워드만으로 거를 때 쓰는 검사."""
    for kw in flt["deny_keywords"]:
        if kw and kw in title:
            return False
    return True


def category_label(item: dict) -> str:
    views = item.get("displayCategoryViews") or []
    if not views:
        return "-"
    v = views[0]
    lname = v.get("ldisplayCategoryName") or "?"
    mname = v.get("mdisplayCategoryName") or ""
    return f"{lname}>{mname}" if mname else lname


def candidate_row(item: dict) -> dict:
    """미리보기·CSV 용 한 줄 요약(터미널·웹 조종판 공용)."""
    cid = item.get("campaignId", "")
    return {
        "campaignId": cid,
        "title": (item.get("campaignTitle") or "").strip(),
        "brand": (item.get("brand") or {}).get("name", ""),
        "applicationCount": item.get("applicationCount") or 0,
        "recruitmentCount": item.get("recruitmentCount") or 0,
        "remainingDays": item.get("remainingDays"),
        "category": category_label(item),
        "url": DETAIL_PAGE.format(cid=cid),
        "imageUrl": (item.get("imageUrl") or "").strip(),
    }


def build_candidates(items: list, flt: dict, sort_mode: str, exclude_ids: set | None,
                     include_unknown: bool = False) -> tuple:
    """(신청 후보, 보류 후보, 제외 건수) 반환."""
    passed, held, denied = [], [], 0
    local_excluded = load_excluded_campaign_ids()
    for item in items:
        decision, reason = classify(item, flt)
        if decision == "deny":
            denied += 1
            continue
        if item.get("campaignId") in local_excluded:
            denied += 1
            continue
        if exclude_ids and item.get("campaignId") in exclude_ids:
            denied += 1
            continue
        if decision == "hold":
            if include_unknown:
                passed.append(item)
            else:
                held.append(item)
            continue
        passed.append(item)

    _sort_items(passed, sort_mode)
    _sort_items(held, sort_mode)

    print(f"[필터] 허용 {len(passed)}개 / 보류 {len(held)}개 / 제외 {denied}개")
    return passed, held, denied


# ---------------------------------------------------------------------------
# 4. 화면 출력 · CSV 저장
# ---------------------------------------------------------------------------
def print_table(items: list, limit: int, header: str | None = None):
    if not items:
        print("후보가 없습니다.")
        return
    rows = items[:limit] if limit and limit > 0 else items   # 0 = 제한 없음(전부)
    line = "-" * 96
    if header:
        print(header)
    print(line)
    print(f"{'#':>3}  {'신청자':>7}  {'모집':>4}  {'마감':>4}  {'카테고리':<18}  상품명")
    print(line)
    for idx, item in enumerate(rows, 1):
        title = (item.get("campaignTitle") or "").strip()
        if len(title) > 34:
            title = title[:33] + "…"
        brand = (item.get("brand") or {}).get("name", "")
        print(
            f"{idx:>3}  {(item.get('applicationCount') or 0):>7,}  "
            f"{(item.get('recruitmentCount') or 0):>4}  "
            f"{(str(item.get('remainingDays', '-')) + '일'):>4}  "
            f"{category_label(item):<18}  {title}  [{brand}]"
        )
    print(line)
    print(f"표시 {len(rows)}개 (후보 전체 {len(items)}개)")


def save_candidates_csv(items: list, limit: int, held: list | None = None) -> Path:
    LOG_DIR.mkdir(exist_ok=True)
    path = LOG_DIR / f"candidates_{datetime.now():%Y%m%d_%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as fp:
        wr = csv.writer(fp)
        wr.writerow(["순위", "상태", "campaignId", "상품명", "브랜드", "카테고리",
                     "신청자수", "모집인원", "남은일수", "상세URL"])
        rank = 0
        for item in (items[:limit] if limit and limit > 0 else items):
            rank += 1
            wr.writerow([
                rank,
                "신청대상",
                item.get("campaignId", ""),
                item.get("campaignTitle", ""),
                (item.get("brand") or {}).get("name", ""),
                category_label(item),
                item.get("applicationCount") or 0,
                item.get("recruitmentCount") or 0,
                item.get("remainingDays", ""),
                DETAIL_PAGE.format(cid=item.get("campaignId", "")),
            ])
        for item in (held or []):
            wr.writerow([
                "-",
                "보류(카테고리 미확인)",
                item.get("campaignId", ""),
                item.get("campaignTitle", ""),
                (item.get("brand") or {}).get("name", ""),
                category_label(item),
                item.get("applicationCount") or 0,
                item.get("recruitmentCount") or 0,
                item.get("remainingDays", ""),
                DETAIL_PAGE.format(cid=item.get("campaignId", "")),
            ])
    return path


def save_results_csv(results: list, path: Path | None = None) -> Path:
    LOG_DIR.mkdir(exist_ok=True)
    path = path or LOG_DIR / f"results_{datetime.now():%Y%m%d_%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as fp:
        wr = csv.writer(fp)
        wr.writerow(["시각", "campaignId", "상품명", "브랜드", "카테고리",
                     "신청자수", "모집인원", "결과", "사유"])
        for row in results:
            wr.writerow([
                row.get("time", ""), row.get("campaignId", ""), row.get("title", ""),
                row.get("brand", ""), row.get("category", ""),
                row.get("applicationCount", 0), row.get("recruitmentCount", 0),
                row.get("status", ""), row.get("reason", ""),
            ])
    return path


# ---------------------------------------------------------------------------
# 4-B. 노션 기록 (선택 사항)
#   신청 성공 건을 노션 DB 에 자동 기록한다. 같은 캠페인은 새 행을 만들지 않고
#   지정된 참가자 열(예: 메인.엽)만 갱신한다(중복 행 방지).
#   notion_secret.json 이 없거나 "enabled": false 면 조용히 건너뛰고 CSV 저장만 한다.
#   네트워크·노션 오류는 신청 루프를 죽이지 않는다(결과 요약에 성공/실패 건수만 남김).
# ---------------------------------------------------------------------------
def normalize_notion_db_id(value: str) -> str:
    """노션 DB ID 를 8-4-4-4-12 형태로 정리한다.

    사용자가 웹 UI·설정에 아래 어느 형태를 붙여넣어도 같은 DB 로 읽히게 한다.
      · https://www.notion.so/워크스페이스/41a27dbea66981939138de51fa8dfb1c?v=...
      · notion.so/...?pvs=4 (쿼리·앵커 포함)
      · 41a27dbea66981939138de51fa8dfb1c (하이픈 없는 32자)
      · 41a27dbe-a669-8193-9138-de51fa8dfb1c (이미 정리된 UUID)

    ID 를 못 찾으면(예: 'db-once', 빈 값) 입력값을 그대로 돌려준다 — 조회가 실패하면
    그 사유가 화면에 그대로 드러나게 하기 위해서다.
    """
    text = str(value or "").strip().strip('"\'').strip()
    if not text:
        return ""
    # URL 이면 쿼리(?v=...)·앵커(#...)를 떼고 경로에서 먼저 찾는다(뷰 ID 와 헷갈리지 않게).
    head = text.split("?", 1)[0].split("#", 1)[0]
    match = NOTION_ID_RE.search(head)
    if match is None:
        match = NOTION_ID_RE.search(text)
    if match is None:
        return text
    hex32 = match.group(1).replace("-", "").lower()
    return f"{hex32[0:8]}-{hex32[8:12]}-{hex32[12:16]}-{hex32[16:20]}-{hex32[20:32]}"


def notion_last_error() -> str | None:
    """마지막 노션 DB 스키마 조회 실패 사유(성공했으면 None)."""
    return NOTION_LAST_ERROR.get("message")


def notion_last_search_error() -> str | None:
    """마지막 노션 DB 목록 검색 실패 사유(성공했으면 None)."""
    return NOTION_LAST_SEARCH_ERROR.get("message")


def load_notion_config(path: str | None = None, column: str | None = None) -> dict | None:
    """notion_secret.json 을 읽는다. 파일이 없거나 enabled=false 면 None(기록 안 함).

    파일 형식(예시는 notion_secret.example.json):
        {"enabled": true, "token": "ntn_...", "db_id": "....", "column": "메인.엽"}
    """
    p = Path(path or os.environ.get("NOTION_SECRET_FILE") or NOTION_SECRET_FILE)
    if not p.is_file():
        return None
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[경고] {p.name} 을(를) 읽지 못했습니다({type(exc).__name__}). 노션 기록을 건너뜁니다.")
        return None
    if not isinstance(cfg, dict) or cfg.get("enabled", True) is False:
        return None
    token = str(cfg.get("token") or "").strip()
    # 파일에 URL 이나 하이픈 없는 32자로 들어 있어도 그대로 동작하게 정리해서 쓴다
    db_id = normalize_notion_db_id(cfg.get("db_id"))
    if not token or not db_id:
        print(f"[경고] {p.name} 에 token/db_id 가 비어 있습니다. 노션 기록을 건너뜁니다.")
        return None
    col = str(column or cfg.get("column") or NOTION_DEFAULT_COLUMN).strip() or NOTION_DEFAULT_COLUMN
    cached = [str(c).strip() for c in (cfg.get("_columns") or []) if str(c).strip()]
    databases = [d for d in (cfg.get("_databases") or []) if isinstance(d, dict) and d.get("id")]
    return {"token": token, "db_id": db_id, "column": col, "file": str(p),
            "columns": cached, "databases": databases}


def notion_secret_state(path: str | None = None) -> str:
    """notion_secret.json 의 상태 — 'ok'(저장됨) / 'missing'(없음) / 'disabled'(꺼짐) / 'incomplete'(값 비어 있음).

    'ok' 면 실행할 때 토큰·DB ID 를 다시 묻지 않는다.
    """
    p = Path(path or os.environ.get("NOTION_SECRET_FILE") or NOTION_SECRET_FILE)
    if not p.is_file():
        return "missing"
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return "incomplete"
    if not isinstance(cfg, dict):
        return "incomplete"
    if cfg.get("enabled", True) is False:
        return "disabled"
    if not str(cfg.get("token") or "").strip() or not str(cfg.get("db_id") or "").strip():
        return "incomplete"
    return "ok"


def save_notion_column(column: str, path: str | None = None) -> bool:
    """notion_secret.json 의 column 값만 바꿔 저장한다(토큰·DB ID·다른 값은 그대로 둔다).

    실행할 때 고른 담당자 열을 기억해 두는 데 쓴다. 저장했으면 True.
    """
    column = str(column or "").strip()
    if not column:
        return False
    p = Path(path or os.environ.get("NOTION_SECRET_FILE") or NOTION_SECRET_FILE)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if str(data.get("column") or "").strip() == column:
        return True
    data["column"] = column
    try:
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except Exception:
            pass
        return True
    except Exception:
        return False


def _notion_http(method: str, path: str, payload: dict | None, token: str,
                 timeout: int = NOTION_TIMEOUT):
    """노션 API 호출 → (status, data, error). 예외를 던지지 않는다."""
    url = NOTION_API + path
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {}), None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except Exception:
            data = None
        return exc.code, data, raw[:200]
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}"


def _notion_err(data, status, err) -> str:
    if isinstance(data, dict):
        msg = data.get("message") or data.get("code") or ""
        if msg:
            return f"HTTP {status} {msg}"[:120]
    return f"HTTP {status} {str(err or '')[:80]}"


def _rt(text: str) -> list:
    """문자열 → 노션 rich_text / title 배열(빈 문자열은 빈 배열)."""
    text = (text or "").strip()
    if not text:
        return []
    return [{"type": "text", "text": {"content": text[:NOTION_TEXT_MAX]}}]


def _plain(prop: dict | None) -> str:
    """노션 속성 하나의 표시 문자열."""
    prop = prop or {}
    kind = prop.get("type")
    if kind == "title":
        chunks = prop.get("title") or []
    elif kind == "rich_text":
        chunks = prop.get("rich_text") or []
    elif kind == "url":
        return prop.get("url") or ""
    else:
        chunks = []
    return "".join(c.get("plain_text") or "" for c in chunks)


def _cid_from_link(link: str) -> str:
    m = re.search(r"/trial-campaign/([0-9A-Za-z\-]+)", link or "")
    return m.group(1) if m else ""


def notion_mark(now: datetime | None = None) -> str:
    """참가자 열에 남기는 표시 — 날짜만, 예: '11/20'

    기존 현황표(519행)가 'M/D' 형식으로 적혀 있어 1군단 연동과 맞춘다.
    (체크 표시 'O' 나 영문 약어는 붙이지 않는다.)
    """
    now = now or datetime.now()
    return f"{now.month}/{now.day}"


def notion_row_title(item: dict) -> str:
    """상품명·브랜드(title) 값. 브랜드가 상품명에 없을 때만 [브랜드] 를 앞에 붙인다."""
    title = (item.get("title") or "").strip()
    brand = (item.get("brand") or "").strip()
    if brand and brand not in title:
        return f"[{brand}] {title}"
    return title


def notion_status_text(item: dict) -> str:
    """마감일·모집현황 — 예: 'D-3 · 120/10명'"""
    days = item.get("remainingDays")
    count = item.get("applicationCount") or 0
    recruit = item.get("recruitmentCount") or 0
    head = f"D-{days}" if days is not None else "마감일 미확인"
    return f"{head} · {count}/{recruit}명"


def notion_mechanism(item: dict) -> str:
    """메커니즘 — 예: '상세→위시→옵션→신청'"""
    steps = ["상세"]
    if not item.get("skip_wishlist"):
        steps.append("위시")
    if (item.get("option") or "").strip():
        steps.append("옵션")
    steps.append("신청")
    return "→".join(steps)


def notion_properties(item: dict, column: str, mark: str, with_details: bool = True) -> dict:
    """노션 속성 묶음. with_details=False 면 참가자 열만(기존 행 갱신용)."""
    props = {column: {"rich_text": _rt(mark)}}
    if not with_details:
        return props
    props["상품명·브랜드"] = {"title": _rt(notion_row_title(item))}
    props["링크"] = {"url": DETAIL_PAGE.format(cid=(item.get("campaignId") or ""))}
    props["옵션"] = {"rich_text": _rt(item.get("option") or "")}
    props["메커니즘"] = {"rich_text": _rt(notion_mechanism(item))}
    props["마감일·모집현황"] = {"rich_text": _rt(notion_status_text(item))}
    return props


def _notion_find_row(cfg: dict, item: dict, tr):
    """같은 캠페인의 기존 행 찾기 → ({"page_id", "mark"} | None, error|None).

    1차: 링크(url)에 campaignId 포함, 2차: 상품명·브랜드(title) 포함.
    2차로 찾은 행의 링크가 다른 캠페인이면 건너뛴다(이름만 같은 다른 상품 보호).
    """
    cid = (item.get("campaignId") or "").strip()
    title = (item.get("title") or "").strip()
    queries = []
    if cid:
        queries.append({"property": "링크", "url": {"contains": cid}})
    if title:
        queries.append({"property": "상품명·브랜드", "title": {"contains": title[:80]}})
    for flt in queries:
        status, data, err = tr("POST", f"/databases/{cfg['db_id']}/query",
                               {"filter": flt, "page_size": 5}, cfg["token"])
        if status != 200 or not isinstance(data, dict):
            return None, _notion_err(data, status, err)
        for row in data.get("results") or []:
            props = row.get("properties") or {}
            row_cid = _cid_from_link(_plain(props.get("링크")))
            if row_cid and cid and row_cid != cid:
                continue
            return {"page_id": row.get("id"), "mark": _plain(props.get(cfg["column"]))}, None
    return None, None


def notion_record(cfg: dict, item: dict, transport=None, now: datetime | None = None,
                  index: dict | None = None) -> dict:
    """신청 성공 1건을 노션 DB 에 기록한다(중복 행 방지).

    index: 이번 배치에서 읽어 둔 {campaignId: {"page_id", "mark"}} 색인.
           노션 검색(쿼리)은 새로 만든 행이 몇 초 뒤에야 잡히기 때문에, 같은 실행 안에서
           같은 상품이 두 번 기록되지 않도록 색인도 함께 본다. 없으면 쿼리만 쓴다.

    반환: {"status": created|updated|unchanged|failed, "detail": str}
      created   새 행 생성
      updated   기존 행의 참가자 열 갱신
      unchanged 이미 오늘 날짜로 기록돼 있음(그대로 둠)
      failed    노션/네트워크 오류(신청 자체는 이미 성공)
    """
    tr = transport or _notion_http
    column = cfg["column"]
    mark = notion_mark(now)
    cid = (item.get("campaignId") or "").strip()
    try:
        found, err = _notion_find_row(cfg, item, tr)
        if err:
            return {"status": "failed", "detail": err}
        if found is None and index is not None and cid in index:
            found = {"page_id": index[cid].get("page_id"), "mark": index[cid].get("mark") or ""}
        if found:
            page_id = found["page_id"]
            cur = (found.get("mark") or "").strip()
            lines = [ln.strip() for ln in cur.splitlines() if ln.strip()]
            if not cur:
                new = mark
            elif mark in lines:               # 오늘 날짜가 이미 적혀 있으면 손대지 않는다
                return {"status": "unchanged", "detail": "이미 기록됨"}
            else:
                new = f"{cur}\n{mark}"        # 기존 내용은 지우지 않고 줄을 바꿔 덧붙인다
            status, data, err2 = tr(
                "PATCH", f"/pages/{page_id}",
                {"properties": notion_properties(item, column, new, with_details=False)},
                cfg["token"],
            )
            if status not in (200,):
                return {"status": "failed", "detail": _notion_err(data, status, err2)}
            if index is not None and cid:
                index[cid] = {"page_id": page_id, "mark": new}
            return {"status": "updated", "detail": "기존 행 갱신"}

        status, data, err3 = tr("POST", "/pages", {
            "parent": {"database_id": cfg["db_id"]},
            "properties": notion_properties(item, column, mark),
        }, cfg["token"])
        if status not in (200, 201):
            return {"status": "failed", "detail": _notion_err(data, status, err3)}
        if index is not None and cid:
            index[cid] = {"page_id": (data or {}).get("id"), "mark": mark}
        return {"status": "created", "detail": "새 행 생성"}
    except Exception as exc:          # 어떤 경우에도 신청 루프는 계속된다
        return {"status": "failed", "detail": f"{type(exc).__name__}: {str(exc)[:80]}"}


def _read_excluded_state(path: Path) -> tuple[set, dict]:
    """이전 리스트 형식과 상품 정보가 포함된 형식을 함께 읽는다."""
    data = json.loads(path.read_text(encoding="utf-8"))
    ids = data.get("campaign_ids") if isinstance(data, dict) else data
    if not isinstance(ids, list):
        raise ValueError("제외 목록 형식이 올바르지 않습니다.")
    details = data.get("details") if isinstance(data, dict) else None
    return ({str(x).strip() for x in ids if isinstance(x, (str, int)) and str(x).strip()},
            details if isinstance(details, dict) else {})


def load_excluded_campaign_ids(path: str | None = None) -> set:
    """미리보기에서 사용자가 뺀 campaignId 집합. 파일 없음·깨짐이면 빈 set."""
    try:
        return _read_excluded_state(Path(path or EXCLUDED_FILE))[0]
    except (OSError, ValueError):
        return set()


def load_excluded_details(path: str | None = None) -> dict:
    """제외한 상품의 이름과 제외 시각을 읽는다. 파일 없음·깨짐이면 빈 dict."""
    try:
        return _read_excluded_state(Path(path or EXCLUDED_FILE))[1]
    except (OSError, ValueError):
        return {}


def _save_excluded_state(path: Path, ids: set, details: dict) -> None:
    _write_local_state(path, {"campaign_ids": sorted(ids),
                              "details": {cid: row for cid, row in details.items()
                                          if cid in ids and isinstance(row, dict)}})


def add_excluded_campaign_ids(ids, path: str | None = None, details=None) -> int:
    """제외 목록에 합집합으로 추가하고 새로 늘어난 개수를 돌려준다(실패 시 0)."""
    new = {str(x).strip() for x in (ids or []) if x is not None and str(x).strip()}
    if not new:
        return 0
    if isinstance(details, list):
        details = {str(row.get("campaignId")).strip(): row.get("title")
                   for row in details if isinstance(row, dict) and row.get("campaignId") is not None}
    titles = {str(cid).strip(): str(title or "") for cid, title in details.items()} if isinstance(details, dict) else {}
    target = Path(path or EXCLUDED_FILE)
    try:
        with _LOCAL_STATE_LOCK:
            try:
                current, saved = _read_excluded_state(target)
            except (FileNotFoundError, ValueError):
                current, saved = set(), {}
            excluded_at = datetime.now(timezone(timedelta(hours=9))).isoformat(timespec="seconds")
            for cid in sorted(new):
                old = saved.get(cid)
                old = old if cid in current and isinstance(old, dict) else {}
                saved[cid] = {"title": old.get("title") or titles.get(cid, ""),
                              "excluded_at": old.get("excluded_at") or excluded_at}
            _save_excluded_state(target, current | new, saved)
            return len(new - current)
    except (OSError, ValueError) as exc:
        print(f"[경고] 제외 목록 저장 실패({type(exc).__name__}: {str(exc)[:80]})")
        return 0


def remove_excluded_campaign_ids(ids, path: str | None = None) -> int:
    """주어진 상품을 제외 목록에서 빼고 실제로 빠진 개수를 돌려준다."""
    wanted = {str(x).strip() for x in (ids or []) if x is not None and str(x).strip()}
    target = Path(path or EXCLUDED_FILE)
    with _LOCAL_STATE_LOCK:
        try:
            current, details = _read_excluded_state(target)
            _save_excluded_state(target, current - wanted, details)
        except (OSError, ValueError):
            return 0
        return len(current & wanted)


def clear_excluded_campaign_ids(path: str | None = None) -> int:
    """제외 목록을 백업한 뒤 비우고 이전 개수를 돌려준다."""
    target = Path(path or EXCLUDED_FILE)
    with _LOCAL_STATE_LOCK:
        try:
            count = len(load_excluded_campaign_ids(str(target)))
            shutil.copyfile(target, target.with_name(target.name + ".bak"))
            _save_excluded_state(target, set(), {})
        except (OSError, ValueError):
            return 0
        return count


def archive_notion_rows_by_campaign_ids(cfg: dict, campaign_ids, transport=None) -> dict:
    """노션 DB 에서 campaignId 가 일치하는 행을 archived=True 로 보낸다(휴지통 이동).

    반환: {"ok": bool, "archived": N, "not_found": M, "failed": K, "error": ""}
      · not_found = 요청한 campaignId 중 노션 DB 에 행이 없던 개수
      · ok = 조회 성공 + 실패 0건
    """
    tr = transport or _notion_http
    wanted = {str(x).strip() for x in (campaign_ids or []) if x is not None and str(x).strip()}
    if not wanted:
        return {"ok": True, "archived": 0, "not_found": 0, "failed": 0, "error": ""}
    rows = notion_rows(cfg, tr)
    if rows is None:
        return {"ok": False, "archived": 0, "not_found": len(wanted), "failed": 0,
                "error": "노션 DB 조회 실패"}
    archived = failed = 0
    matched = set()
    for row in rows:
        cid = (row.get("campaignId") or "").strip()
        if cid not in wanted:
            continue
        matched.add(cid)
        page_id = row.get("page_id")
        if not page_id:
            failed += 1
            continue
        status, data, err = tr("PATCH", f"/pages/{page_id}", {"archived": True}, cfg["token"])
        if status == 200:
            archived += 1
        else:
            failed += 1
            print(f"[경고] 노션 행 삭제 실패({_notion_err(data, status, err)})")
    return {"ok": failed == 0, "archived": archived, "not_found": len(wanted - matched),
            "failed": failed, "error": ""}


def notion_rows(cfg: dict, transport=None) -> list | None:
    """노션 DB 전체 행을 읽어 [{"page_id", "campaignId", "title", "mark"}] 로 돌려준다.

    링크가 없거나 campaignId 를 못 읽은 행도 "campaignId": "" 로 남긴다(모드 1 이 건수로 알려 준다).
    조회에 실패하면 None — 호출 쪽(mode 1)은 이때 신청을 진행하지 않는다(중복 신청 방지).
    """
    tr = transport or _notion_http
    column = cfg["column"]
    out, cursor, pages = [], None, 0
    while pages < 50:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        status, data, err = tr("POST", f"/databases/{cfg['db_id']}/query", payload, cfg["token"])
        if status != 200 or not isinstance(data, dict):
            print(f"[경고] 노션 DB 조회 실패({_notion_err(data, status, err)})")
            return None
        for row in data.get("results") or []:
            props = row.get("properties") or {}
            out.append({
                "page_id": row.get("id"),
                "campaignId": _cid_from_link(_plain(props.get("링크"))),
                "title": _plain(props.get("상품명·브랜드")),
                "mark": _plain(props.get(column)),
            })
        cursor = data.get("next_cursor")
        pages += 1
        if not data.get("has_more") or not cursor:
            break
    return out


def notion_index_from_rows(rows: list) -> dict:
    """행 목록 → {campaignId: {"page_id", "title", "mark"}} (notion_record 의 중복 방지 색인)."""
    out = {}
    for row in rows or []:
        cid = (row.get("campaignId") or "").strip()
        if not cid:
            continue
        out[cid] = {"page_id": row.get("page_id"), "title": row.get("title") or "",
                    "mark": row.get("mark") or ""}
    return out


def notion_scan(cfg: dict, transport=None) -> dict | None:
    """노션 DB 전체를 읽어 {campaignId: {"page_id", "title", "mark"}} 로 돌려준다."""
    rows = notion_rows(cfg, transport)
    return None if rows is None else notion_index_from_rows(rows)


# ---------------------------------------------------------------------------
# 4-C. 계정별 참여율 — 노션 DB 의 계정 열(체크박스/참가자 열)이 몇 % 채워졌는지
#   · 대상 행: 진행 중인 행만(마감일이 지난 행·삭제(archived) 행 제외). 마감일이 없거나 비면 포함.
#   · 계정 열은 DB 스키마에서 자동 인식한다(하드코딩 없음). 체크박스 열이 있으면 그것을,
#     없으면 이 앱이 쓰는 rich_text 참가자 열을 계정 열로 본다.
#   · 계정 수만큼 반복 조회하지 않는다 — 스키마 1회 + 행 조회(페이지)로 끝난다.
# ---------------------------------------------------------------------------
NOTION_STATS_CACHE: dict = {"key": None, "at": 0.0, "value": None}
NOTION_STATS_CACHE_SECONDS = 30


def _stats_columns(properties: dict | None) -> list[str]:
    """참여율을 잴 계정 열 목록 — 체크박스 열 우선, 없으면 rich_text 참가자 열."""
    props = properties or {}
    boxes = [name for name, prop in props.items() if (prop or {}).get("type") == "checkbox"]
    if boxes:
        return boxes
    return _participant_columns(props)


def _stats_deadline_column(properties: dict | None) -> tuple[str | None, str]:
    """마감일 열(이름, 종류) — date 열을 우선, 없으면 이름에 '마감'이 든 rich_text."""
    props = properties or {}

    def by_name(candidates, kinds):
        for name, prop in candidates:
            if (prop or {}).get("type") in kinds and ("마감" in name or "종료" in name):
                return name, (prop or {}).get("type")
        return None, ""

    items = list(props.items())
    name, kind = by_name(items, ("date",))
    if name:
        return name, "date"
    name, kind = by_name(items, ("rich_text",))
    if name:
        return name, "rich_text"
    return None, ""


def _date_from_text(text: str, today=None):
    """문자열에서 마감일을 읽는다 — '2026-12-05', '2026.12.05', '12/5', '12월 5일'. 못 읽으면 None."""
    from datetime import date as _date

    text = str(text or "")
    full = re.search(r"(\d{4})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})", text)
    try:
        if full:
            return _date(int(full.group(1)), int(full.group(2)), int(full.group(3)))
        short = re.search(r"(\d{1,2})\s*[/.월]\s*(\d{1,2})\s*일?", text)
        if not short:
            return None
        base = (today or datetime.now().date())
        value = _date(base.year, int(short.group(1)), int(short.group(2)))
        if (base - value).days > 180:          # 연도가 없는 예전 날짜는 내년으로 본다
            value = _date(base.year + 1, int(short.group(1)), int(short.group(2)))
        return value
    except ValueError:
        return None


def _row_deadline(props: dict, name: str | None, kind: str, today):
    """한 행의 마감일(date) — 마감일 열이 없거나 값이 비면 None(대상에 포함)."""
    if not name:
        return None
    prop = (props or {}).get(name) or {}
    if kind == "date":
        value = prop.get("date")
        start = value.get("start") if isinstance(value, dict) else None
        if not start:
            return None
        try:
            return datetime.fromisoformat(str(start)[:10]).date()
        except ValueError:
            return None
    return _date_from_text(_plain(prop), today)


def _prop_checked(prop: dict | None) -> bool:
    """계정 열이 '체크됨'인지 — 체크박스 True 또는 rich_text/제목/선택 값이 비어 있지 않음."""
    prop = prop or {}
    kind = prop.get("type")
    if kind == "checkbox":
        return bool(prop.get("checkbox"))
    if kind in ("rich_text", "title"):
        return bool(_plain(prop).strip())
    if kind in ("select", "status"):
        value = prop.get(kind)
        return bool(value.get("name") if isinstance(value, dict) else value)
    return False


def notion_participation(cfg: dict, transport=None, now: datetime | None = None) -> dict:
    """계정 열별 참여율(%)을 계산한다 — 스키마 1회 + 행 조회(페이지) 1회.

    반환: {"ok": True, "target": N, "total": N, "excluded_deadline": N, "excluded_archived": N,
           "no_deadline": N, "deadline": 이름|None, "columns": [{"name","checked","total","pct"}]}
    실패: {"ok": False, "error": "노션 조회 실패: …"}
    """
    tr = transport or _notion_http
    token, db_id = cfg.get("token"), cfg.get("db_id")
    status, schema, err = tr("GET", f"/databases/{db_id}", None, token)
    if status != 200 or not isinstance(schema, dict):
        return {"ok": False, "error": f"노션 조회 실패: {_notion_err(schema, status, err)}"}
    properties = schema.get("properties") or {}
    columns = _stats_columns(properties)
    deadline_name, deadline_kind = _stats_deadline_column(properties)
    today = (now or datetime.now()).date()

    total = target = excluded_deadline = excluded_archived = no_deadline = 0
    checked = {name: 0 for name in columns}
    cursor, pages = None, 0
    while pages < 50:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        status, data, err = tr("POST", f"/databases/{db_id}/query", payload, token)
        if status != 200 or not isinstance(data, dict):
            return {"ok": False, "error": f"노션 조회 실패: {_notion_err(data, status, err)}"}
        for row in data.get("results") or []:
            if not isinstance(row, dict):
                continue
            total += 1
            if row.get("archived") or row.get("in_trash"):
                excluded_archived += 1
                continue
            props = row.get("properties") or {}
            deadline = _row_deadline(props, deadline_name, deadline_kind, today)
            if deadline is not None and deadline < today:
                excluded_deadline += 1
                continue
            if deadline is None and deadline_name:
                no_deadline += 1
            target += 1
            for name in columns:
                if _prop_checked(props.get(name)):
                    checked[name] += 1
        cursor = data.get("next_cursor")
        pages += 1
        if not data.get("has_more") or not cursor:
            break

    accounts = [{"name": name, "checked": checked[name], "total": target,
                 "pct": (int(round(100 * checked[name] / target)) if target else None)}
                for name in columns]
    return {"ok": True, "target": target, "total": total,
            "excluded_deadline": excluded_deadline, "excluded_archived": excluded_archived,
            "no_deadline": no_deadline, "deadline": deadline_name, "columns": accounts}


def _notion_stats_cache_key(cfg: dict) -> tuple:
    return cfg.get("db_id"), hashlib.sha1(str(cfg.get("token") or "").encode("utf-8")).hexdigest()[:8]


def notion_participation_cached(cfg: dict, transport=None, max_age: float | None = None) -> dict:
    """웹 버튼용 — 30초 안의 같은 조회는 캐시를 돌려준다(실패는 캐시하지 않는다)."""
    key = _notion_stats_cache_key(cfg)
    now = time.time()
    age_limit = NOTION_STATS_CACHE_SECONDS if max_age is None else float(max_age)
    if (NOTION_STATS_CACHE.get("key") == key
            and (now - float(NOTION_STATS_CACHE.get("at") or 0)) <= age_limit
            and isinstance(NOTION_STATS_CACHE.get("value"), dict)):
        return dict(NOTION_STATS_CACHE["value"])
    result = notion_participation(cfg, transport)
    if result.get("ok"):
        result["as_of"] = datetime.fromtimestamp(now).isoformat(timespec="seconds")
        NOTION_STATS_CACHE.update({"key": key, "at": now, "value": dict(result)})
    return result


def stats_line(result: dict, limit: int = 40) -> str:
    """참여율 한 줄(CLI·로그 공용) — '메인.엽 98% (49/50) · 서브.오 96% (48/50)'"""
    if not result.get("ok"):
        return str(result.get("error") or "노션 조회 실패")
    parts = []
    for item in (result.get("columns") or [])[:limit]:
        pct = "–" if item.get("pct") is None else f"{item['pct']}%"
        parts.append(f"{item['name']} {pct} ({item.get('checked', 0)}/{item.get('total', 0)})")
    return " · ".join(parts) or "계정 열이 없습니다"


def _print_notion_stats() -> int:
    """--stats — 노션 계정 열별 참여율만 출력한다."""
    cfg = load_notion_config()
    if not cfg:
        print("[참여율] 노션 설정(notion_secret.json)이 없습니다. 먼저 --setup-notion 으로 설정해 주세요.")
        return 1
    result = notion_participation(cfg)
    if not result.get("ok"):
        print(f"[참여율] {result.get('error')}")
        return 1
    print(f"[참여율] 대상 {result['target']}행(전체 {result['total']}행 · 마감 지난 행 {result['excluded_deadline']}건 제외"
          f" · 삭제 행 {result['excluded_archived']}건 제외 · 마감일 빈 행 {result['no_deadline']}건 포함)")
    for item in result["columns"]:
        pct = "–" if item["pct"] is None else f"{item['pct']}%"
        print(f"  {item['name']:<18} {pct:>4}  ({item['checked']}/{item['total']})")
    return 0


def _sort_items(items: list, sort_mode: str) -> list:
    """인기순 / 마감임박순 정렬(제자리)."""
    if sort_mode == "deadline":
        items.sort(key=lambda x: (x.get("remainingDays", 999), -(x.get("applicationCount") or 0)))
    else:
        items.sort(key=lambda x: -(x.get("applicationCount") or 0))
    return items


def select_notion_targets(rows: list, live_items: list, applied: set | None = None,
                          flt: dict | None = None, sort_mode: str = "popular",
                          include_unknown: bool = False,
                          ignore_categories: bool = False) -> tuple[list, list, dict]:
    """1번 모드: **노션 DB 에 이미 등록된 행 중 내 열이 비어 있는 행만** 신청 대상으로 고른다.

    · 노션 행의 링크에서 읽은 campaignId 로 카카오 목록(IN_PROGRESS)과 매칭한다.
    · 목록에 없는 행 = 모집 종료·삭제된 상품 → 건너뛴다(신청하지 않는다).
    · 카카오 목록에만 있고 노션에 없는 신규 상품은 절대 넣지 않는다.
    · 신청 이력(applied)에 있으면 건너뛴다.
    · 카테고리 기준(flt)은 기존 2번 모드와 똑같이 적용한다(ignore_categories=True 면 무시).

    반환: (신청 대상, 보류 목록, 통계 dict)
    """
    live = {}
    for item in live_items or []:
        cid = (item.get("campaignId") or "").strip()
        if cid:
            live[cid] = item
    stat = {"rows": len(rows or []), "no_link": 0, "checked": 0, "pending": 0,
            "dup": 0, "live": 0, "ended": 0, "applied": 0, "applied_checked": applied is not None,
            "deny": 0, "hold": 0, "targets": 0, "excluded": 0}
    local_excluded = load_excluded_campaign_ids()
    picked, held, seen = [], [], set()
    for row in rows or []:
        cid = (row.get("campaignId") or "").strip()
        if not cid:
            stat["no_link"] += 1
            continue
        if cid in local_excluded:
            stat["excluded"] = stat.get("excluded", 0) + 1
            continue
        if (row.get("mark") or "").strip():
            stat["checked"] += 1
            continue
        if cid in seen:          # 같은 캠페인이 여러 행에 있어도 신청은 한 번만
            stat["dup"] += 1
            continue
        seen.add(cid)
        stat["pending"] += 1
        item = live.get(cid)
        if item is None:          # 카카오 목록(모집 중)에 없음 → 모집 종료·삭제
            stat["ended"] += 1
            continue
        stat["live"] += 1
        if applied and cid in applied:
            stat["applied"] += 1
            continue
        if flt is not None and not ignore_categories:
            decision, _reason = classify(item, flt)
            if decision == "deny":
                stat["deny"] += 1
                continue
            if decision == "hold" and not include_unknown:
                stat["hold"] += 1
                held.append(item)
                continue
        picked.append(item)
    _sort_items(picked, sort_mode)
    _sort_items(held, sort_mode)
    stat["targets"] = len(picked)
    return picked, held, stat


def parse_steps(raw) -> list[str]:
    value = (raw or "").strip().lower()
    if value in ("none", "없음"):
        return []
    tokens = re.findall(r"[^,\s]+", value)
    if not tokens:
        return list(STEPS)
    aliases = {
        "apply": "apply", "응모": "apply", "체험단": "apply",
        "wish": "wish", "위시": "wish", "위시리스트": "wish", "위시리스트해제": "wish",
        "win": "win", "당첨": "win", "당첨확인": "win",
    }
    selected = set()
    for token in tokens:
        if token not in aliases:
            raise argparse.ArgumentTypeError(f"알 수 없는 실행 단계 '{token}' (응모, 위시, 당첨 중 선택)")
        selected.add(aliases[token])
    return [step for step in STEPS if step in selected]


def parse_limit(raw: str, default: int = LIMIT_DEFAULT) -> int | None:
    """개수 입력 문자열을 숫자로 바꿔 본다. 0/'all'/'전체' = 제한 없음(0). 잘못된 값은 None."""
    text = (raw or "").strip()
    if text == "":
        return default
    if text.lower() in ("all", "전체", "전부", "모두"):
        return 0
    if text.isdigit():
        return int(text)          # 0 이면 그대로 0(전체)
    return None


def ask_limit(default: int = LIMIT_DEFAULT, prompt: str | None = None) -> int:
    """신청 개수를 물어본다(Enter = 기본값, 0·'전체' = 제한 없이 전부)."""
    prompt = prompt or (f"몇 개 신청할까요? (그냥 Enter = {default}개, 0 또는 '전체' = 있는 것 전부): ")
    while True:
        try:
            raw = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return default
        value = parse_limit(raw, default)
        if value is not None:
            return value
        print("  숫자로 입력해 주세요. (예: 100 / 0 = 전체)")


def _limit_arg(text: str) -> int:
    """--limit 인자 해석: 숫자 또는 'all'/'전체'(= 0, 제한 없음)."""
    value = parse_limit(str(text), LIMIT_DEFAULT)
    if value is None:
        raise argparse.ArgumentTypeError("개수는 숫자(0 = 전체) 또는 'all'/'전체' 로 주세요.")
    return value


def ask_yes(prompt: str) -> bool:
    """예/아니오 한 번 물어보기(Enter = 아니오)."""
    try:
        raw = input(prompt + " [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return raw in ("y", "yes", "예", "네", "1")


def _participant_columns(properties: dict | None) -> list[str]:
    """노션 DB properties → '기록할 담당자 열' 후보(rich_text) 목록.

    메타 열(옵션·메커니즘·마감일·모집현황)은 제외하고, 기본 열(메인.엽)을 맨 앞에 둔다.
    """
    cols = []
    for name, prop in (properties or {}).items():
        if (prop or {}).get("type") != "rich_text":
            continue
        if name in NOTION_META_COLUMNS:
            continue
        cols.append(name)
    cols.sort(key=lambda n: (0 if n == NOTION_DEFAULT_COLUMN else 1, n))
    return cols


# ---------------------------------------------------------------------------
# 3-D. 카카오 닉네임 ↔ 노션 담당자 열 자동 매칭
#   노션 현황표의 담당자 열은 '메인.엽', '서브.오', '1팀.엽2(2200)' 처럼
#   접두사(메인·서브·1팀·2군 …) + 핵심 이름 + (괄호 설명) 으로 되어 있다.
#   카카오 로그인으로 읽은 닉네임(예: '이신엽', '오정원')을 그 핵심 이름과 비교해
#   이번에 기록할 열을 사람이 고르지 않아도 되게 한다.
# ---------------------------------------------------------------------------
NOTION_COLUMN_SEPARATORS = (".", "·", "ㆍ", "・", "/", "|", "-", "_", ":", " ")
NOTION_MAIN_PREFIX = "메인"   # 접두사가 같아 점수가 비길 때만 쓰는 아주 작은 가산점


def notion_column_core(name: str) -> tuple[str, str]:
    """담당자 열 이름 → (접두사, 핵심 이름).

      '메인.엽'        → ('메인', '엽')
      '서브.오'        → ('서브', '오')
      '1팀.엽2(2200)'  → ('1팀', '엽2')      ← 괄호 안 설명은 이름이 아니다
      '담당자'         → ('', '담당자')      ← 구분자가 없으면 열 이름 전체가 핵심
    """
    text = re.sub(r"\s+", " ", str(name or "")).strip()
    if not text:
        return "", ""
    prefix, core = "", text
    for sep in NOTION_COLUMN_SEPARATORS:
        if sep in core:
            head, tail = core.split(sep, 1)
            if head.strip() and tail.strip():
                prefix, core = head.strip(), tail.strip()
                break
    core = re.sub(r"\([^)]*\)|\[[^\]]*\]|\{[^}]*\}", "", core).strip()
    return prefix, core or text


def _same_name(text) -> str:
    """비교용 이름 — 공백·대소문자 차이를 없앤다."""
    return re.sub(r"\s+", "", str(text or "")).lower()


def match_notion_column_detail(nickname, columns, account_id=None) -> dict:
    """카카오 닉네임과 가장 잘 맞는 노션 담당자 열을 점수와 함께 고른다.

    돌려주는 dict: {"column": str|None, "score": int, "core": str|None,
                    "prefix": str|None, "reason": str, "nickname": str,
                    "account_id": str|None, "candidates": [(score, 열), …]}
      · score <= 0 (또는 후보 없음) 이면 column 은 None — 부르는 쪽이 기존 선택을 유지한다.

    점수(높을수록 확실):
      1000      열 이름과 완전 일치(공백·대소문자 무시)
      900+      핵심 이름과 완전 일치            ('엽2' 닉네임 → '1팀.엽2')
      860+      닉네임의 숫자를 뗀 값이 핵심 이름과 일치
      800+      핵심 이름(2글자 이상)이 닉네임 안에 들어 있음 ('김수아' → '수아')
      760+      닉네임이 핵심 이름 안에 들어 있음
      600+      핵심 이름과 닉네임이 매우 비슷함(유사도 0.75 이상)
      460~520   핵심 이름이 1글자 — 닉네임의 끝 글자(520) > 이름 첫 글자(500)
                > 성씨(480) > 이름 가운데 글자(460). 한국 이름 2~5글자일 때만 본다.
      접두사가 '메인'이면 같은 점수일 때 앞선다(+2).

    account_id 는 매칭에 쓰지 않고 결과에 함께 담기만 한다(어느 계정으로 고른 값인지 기록용).
    """
    result = {"column": None, "score": 0, "core": None, "prefix": None, "reason": "",
              "nickname": str(nickname or "").strip(), "account_id": account_id,
              "candidates": []}
    nick = _same_name(nickname)
    if not nick:
        result["reason"] = "카카오 계정 닉네임을 읽지 못했습니다."
        return result
    cols = [str(c).strip() for c in (columns or []) if str(c).strip()]
    if not cols:
        result["reason"] = "담당자 열 목록이 비어 있습니다."
        return result

    nick_digits_off = re.sub(r"\d+", "", nick) or nick
    scored = []
    for col in cols:
        prefix, core_raw = notion_column_core(col)
        core = _same_name(core_raw)
        if not core:
            continue
        score, reason = 0, ""
        if nick == _same_name(col):
            score, reason = 1000, "열 이름과 완전히 같음"
        elif nick == core:
            score, reason = 900 + min(len(core), 9), f"핵심 이름 '{core_raw}'와 같음"
        elif nick_digits_off == core:
            score, reason = 860 + min(len(core), 9), f"숫자를 뺀 닉네임이 '{core_raw}'와 같음"
        elif len(core) >= 2 and core in nick:
            score, reason = 800 + min(len(core), 9), f"핵심 이름 '{core_raw}'가 닉네임에 들어 있음"
        elif len(core) >= 2 and len(nick) >= 2 and nick in core:
            score, reason = 760 + min(len(nick), 9), f"닉네임이 '{core_raw}'에 들어 있음"
        elif len(core) >= 2 and len(nick) >= 2:
            ratio = difflib.SequenceMatcher(None, core, nick_digits_off).ratio()
            if ratio >= 0.75:
                score, reason = 600 + int(ratio * 100), f"'{core_raw}'와 닮음(유사도 {ratio:.2f})"
        if not score and len(core) == 1 and 2 <= len(nick_digits_off) <= 5 and core in nick_digits_off:
            name_part = nick_digits_off[1:]          # 한국 이름: 첫 글자 = 성씨
            if core == nick_digits_off[-1]:
                score, reason = 520, f"'{core_raw}'가 닉네임 끝 글자와 같음"
            elif core == name_part[:1]:
                score, reason = 500, f"'{core_raw}'가 이름 첫 글자와 같음"
            elif core == nick_digits_off[0]:
                score, reason = 480, f"'{core_raw}'가 닉네임 첫 글자(성씨)와 같음"
            elif core in name_part:
                score, reason = 460, f"'{core_raw}'가 이름 가운데 글자와 같음"
        if not score:
            continue
        if prefix == NOTION_MAIN_PREFIX:
            score += 2                                # 점수가 같을 때만 순서가 바뀌는 정도
        scored.append((score, col, core_raw, prefix, reason))

    if not scored:
        result["reason"] = (f"닉네임 '{result['nickname']}'와 비슷한 담당자 열을 찾지 못했습니다"
                            f"(담당자 열 {len(cols)}개 확인).")
        return result

    scored.sort(key=lambda x: (-x[0], 0 if x[3] == NOTION_MAIN_PREFIX else 1, x[1]))
    best = scored[0]
    result.update({"column": best[1], "score": best[0], "core": best[2], "prefix": best[3],
                   "reason": best[4],
                   "candidates": [(s, c) for s, c, *_rest in scored[:3]]})
    return result


def match_notion_column_by_nickname(nickname, columns, account_id=None):
    """카카오 닉네임으로 노션 담당자 열 이름을 고른다 — 확실한 후보가 없으면 None.

    None 을 돌려주면 부르는 쪽은 저장된(직전에 고른) 열을 그대로 쓴다.
    자세한 점수·이유가 필요하면 match_notion_column_detail() 을 쓴다.
    """
    detail = match_notion_column_detail(nickname, columns, account_id=account_id)
    return detail.get("column") if detail.get("score", 0) > 0 else None


def notion_columns_detail(db_id: str, token: str, transport=None) -> dict:
    """노션 DB 스키마를 읽어 (참가자 열 후보, 실패 사유)를 함께 돌려준다.

    돌려주는 dict: {"columns": list | None, "error": str | None}
      · columns 가 목록  → 읽음(실패 사유 없음)
      · columns 가 []    → DB 는 읽혔는데 참가자 rich_text 열이 없음
      · columns 가 None  → 스키마 조회 자체가 실패(토큰·DB ID·연결 권한)
    """
    db_id = normalize_notion_db_id(db_id)
    tr = transport or _notion_http
    status, data, err = tr("GET", f"/databases/{db_id}", None, token)
    if status != 200 or not isinstance(data, dict):
        message = f"노션 DB 스키마 조회 실패({_notion_err(data, status, err)})"
        print(f"[경고] {message}")
        NOTION_LAST_ERROR.update({"db_id": db_id, "message": message})
        return {"columns": None, "error": message}
    cols = _participant_columns(data.get("properties"))
    if not cols:
        message = "이 DB 에 담당자(rich_text) 열이 없습니다 — DB ID 를 확인해 주세요."
        print(f"[경고] {message}")
        NOTION_LAST_ERROR.update({"db_id": db_id, "message": message})
        return {"columns": [], "error": message}
    NOTION_LAST_ERROR.update({"db_id": db_id, "message": None})
    return {"columns": cols, "error": None}


def notion_list_columns(db_id: str, token: str, transport=None) -> list[str] | None:
    """노션 DB 스키마를 읽어 '기록할 참가자 열' 후보 rich_text 열을 돌려준다.

    읽지 못하면 None(실패 사유는 notion_last_error() 로 볼 수 있다).
    DB ID 는 URL·32자 형태로 들어와도 normalize_notion_db_id() 가 정리한다.
    """
    return notion_columns_detail(db_id, token, transport).get("columns")


def _notion_title(obj: dict) -> str:
    """노션 객체의 title 배열 → 문자열."""
    title = (obj or {}).get("title")
    if isinstance(title, str):
        return title.strip()
    parts = []
    for chunk in title or []:
        if isinstance(chunk, dict):
            parts.append(chunk.get("plain_text") or (chunk.get("text") or {}).get("content") or "")
    return "".join(parts).strip()


def notion_discover_databases(token: str, transport=None,
                             page_size: int = NOTION_SEARCH_PAGE_SIZE) -> list[dict] | None:
    """토큰(API 연결)만으로 '이 통합이 연결된 노션 DB'를 찾는다 — POST /v1/search.

    DB ID 를 몰라도 되게 하려는 것: 사용자는 노션에서 통합을 DB 화면 ⋯ → 연결 에
    추가해 두기만 하면 되고, 여기서 그 DB 들의 id·title·담당자 열까지 한 번에 읽는다.
    돌려주는 값: [{"id", "title", "columns"}] · 검색이 실패하면 None.
    """
    tr = transport or _notion_http
    found, seen, cursor = [], set(), None
    for _page in range(NOTION_SEARCH_PAGES_MAX):
        payload = {"filter": {"property": "object", "value": "database"},
                   "page_size": max(1, min(int(page_size or NOTION_SEARCH_PAGE_SIZE), 100))}
        if cursor:
            payload["start_cursor"] = cursor
        status, data, err = tr("POST", "/search", payload, token)
        if status != 200 or not isinstance(data, dict):
            message = f"노션 DB 목록 조회 실패({_notion_err(data, status, err)})"
            print(f"[경고] {message}")
            NOTION_LAST_SEARCH_ERROR.update({"message": message})
            return None
        for db in data.get("results") or []:
            if not isinstance(db, dict):
                continue
            db_id = normalize_notion_db_id(db.get("id"))
            if not db_id or db_id in seen:
                continue
            seen.add(db_id)
            found.append({"id": db_id, "title": _notion_title(db) or "(제목 없는 DB)",
                          "columns": _participant_columns(db.get("properties"))})
        cursor = data.get("next_cursor")
        if not data.get("has_more") or not cursor:
            break
    NOTION_LAST_SEARCH_ERROR.update({"message": None})
    return found


def pick_notion_database(databases: list[dict] | None, prefer_id: str | None = None) -> dict | None:
    """발견한 DB 중 '담당자 열이 있는' DB 하나를 기본으로 고른다.

    여럿이면 ① 기본 열(메인.엽)이 있는 DB ② 이름에 '체험단'이 들어간 DB ③ 담당자 열이 많은 DB 순.
    prefer_id(지금 저장된 DB)가 후보에 있으면 그 DB 를 먼저 쓴다(설정을 바꿔도 쓰던 DB 유지).
    """
    usable = [d for d in (databases or []) if d.get("columns")]
    if not usable:
        return None
    prefer = normalize_notion_db_id(prefer_id) if prefer_id else ""
    if prefer:
        for db in usable:
            if db.get("id") == prefer:
                return db

    def score(db: dict):
        cols = db.get("columns") or []
        return (1 if NOTION_DEFAULT_COLUMN in cols else 0,
                1 if "체험단" in (db.get("title") or "") else 0,
                len(cols))

    return sorted(usable, key=lambda db: (score(db), db.get("title") or ""))[-1]


def setup_notion(path: str | None = None, transport=None) -> dict | None:
    """notion_secret.json 을 대화형으로 만든다(설정 변경용).

    순서: ① API 토큰 → ② DB ID(Enter = 토큰으로 자동 찾기) → ③ DB 스키마를 읽어 참가자 열을 번호로 고르기.
    DB ID 는 몰라도 된다 — 토큰만 주면 이 통합(Integration)이 연결된 DB 를 찾아
    담당자 rich_text 열이 있는 DB 를 자동으로 고른다(여럿이면 가장 맞는 DB를 기본으로).
    이미 저장된 설정이 있으면 그 값이 기본값이 되어, 바꾸려는 항목만 입력하면 된다.
    저장한 파일은 .gitignore 에 등록되어 있어 커밋되지 않는다.
    이 화면은 '설정 변경'용이고, 실행할 때는 토큰·DB ID 를 묻지 않는다.
    """
    tr = transport or _notion_http
    p = Path(path or NOTION_SECRET_FILE)
    old = {}
    if p.is_file():
        try:
            old = json.loads(p.read_text(encoding="utf-8")) or {}
        except Exception:
            old = {}

    have_saved = bool(str(old.get("token") or "").strip() and str(old.get("db_id") or "").strip())
    print()
    print("=" * 60)
    print(" 노션 연동 설정 (notion_secret.json)")
    print("=" * 60)
    if have_saved:
        print(" 이미 저장된 설정이 있습니다. 이 화면은 '설정 변경'용입니다.")
        print("   · 그대로 쓸 거면 아무것도 바꾸지 말고 이 창을 닫아도 됩니다(실행할 때 다시 묻지 않습니다).")
        print(f"   · 지금 저장된 담당자 열: {old.get('column') or NOTION_DEFAULT_COLUMN}")
        print("   · Enter 만 누르면 저장된 값이 그대로 유지됩니다.")
    else:
        print(" 1) 노션에서 통합(토큰)을 만듭니다: https://www.notion.so/my-integrations")
        print(" 2) 현황표 DB 화면 오른쪽 위 ⋯ → 연결 → 위 통합을 추가합니다.")
        print(" 3) 아래에 토큰과 DB ID 를 붙여넣으면 열 목록을 보여 줍니다.")
    print()
    token_hint = " [Enter = 저장된 토큰 그대로]" if str(old.get("token") or "").strip() else ""
    try:
        token = input(f"노션 API 토큰(ntn_…){token_hint}: ").strip() or str(old.get("token") or "").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if not token:
        print("[안내] 토큰이 입력되지 않아 설정을 만들지 않았습니다.")
        return None

    db_default = normalize_notion_db_id(old.get("db_id") or NOTION_DEFAULT_DB_ID)
    hint = " (그냥 Enter = 토큰으로 자동 찾기" + (f" / 저장된 DB {db_default[-6:]}" if db_default else "") + ")"
    try:
        raw = input(f"노션 DB ID{hint}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    db_id = normalize_notion_db_id(raw)
    if raw and db_id != raw:
        # 페이지/DB 전체 URL 을 붙여넣은 경우 — ID 만 뽑아 저장한다(이걸 그대로 쓰면 조회가 실패한다)
        print(f"[안내] 붙여넣은 주소에서 DB ID 만 추출했습니다: {db_id}")

    databases: list[dict] = []
    if not db_id:
        # ②-2) DB ID 를 몰라도 된다 — 토큰으로 연결된 DB 를 찾아 고른다
        print("[안내] DB ID 없이 진행 — 토큰으로 연결된 노션 DB 를 찾습니다…")
        databases = notion_discover_databases(token, tr) or []
        usable = [d for d in databases if d.get("columns")]
        pick = pick_notion_database(databases, prefer_id=db_default)
        if pick:
            db_id = pick["id"]
            print(f"[자동 선택] '{pick.get('title')}' DB · 담당자 열 {len(pick.get('columns') or [])}개")
            if len(usable) > 1:
                print(f"   연결된 DB 가 {len(usable)}개라 가장 맞는 DB 를 기본으로 골랐습니다"
                      " — 바꾸려면 웹 조종판 ⚙ 설정 변경의 [연결된 DB]에서 고르세요.")
                for db in usable[:5]:
                    print(f"     · {db.get('title')}")
        elif db_default:
            db_id = db_default
            print(f"[안내] 노션에서 DB 를 자동으로 찾지 못해 저장된 DB ID 로 진행합니다: {db_id}")
        else:
            print("[안내] 노션에서 이 API 연결(Integration)을 DB 페이지에 추가했는지 확인해 주세요.")
            print("       (노션 DB 화면 오른쪽 위 ⋯ → 연결 에서 통합을 추가한 뒤 다시 실행하세요.)")
            return None

    # ③ 스키마를 읽어 참가자 열을 번호로 고른다.
    column = str(old.get("column") or NOTION_DEFAULT_COLUMN).strip() or NOTION_DEFAULT_COLUMN
    cols = notion_list_columns(db_id, token, tr)
    if cols:
        print()
        print(" 이 DB 에서 기록할 '참가자 열'을 번호로 고르세요:")
        for i, name in enumerate(cols, 1):
            print(f"   {i}) {name}")
        default_idx = cols.index(column) + 1 if column in cols else 1
        while True:
            try:
                raw = input(f" 번호 (그냥 Enter = {default_idx}번 {cols[default_idx - 1]}): ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                raw = ""
            if raw == "":
                column = cols[default_idx - 1]
                break
            if raw.isdigit() and 1 <= int(raw) <= len(cols):
                column = cols[int(raw) - 1]
                break
            print("  목록에 있는 번호를 입력해 주세요.")
    else:
        reason = notion_last_error() or "노션에서 열 목록을 읽지 못했습니다"
        print(f"[안내] {reason} — 참가자 열 이름을 직접 적어 주세요.")
        try:
            raw = input(f" 참가자 열 이름 (그냥 Enter = {column}): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raw = ""
        column = raw or column

    cfg = dict(old) if isinstance(old, dict) else {}
    db_changed = bool(str(old.get("db_id") or "").strip()) and \
        normalize_notion_db_id(old.get("db_id")) != db_id
    cfg.update({"enabled": True, "token": token, "db_id": db_id, "column": column})
    cfg.pop("_단계", None)
    if cols:
        cfg["_columns"] = list(cols)   # 열 목록을 기억해 두면 다음에 노션 읽기가 잠시 안 돼도 열을 고를 수 있다
    elif db_changed:
        cfg.pop("_columns", None)     # 다른 DB 로 바뀌었는데 못 읽었으면 이전 DB 의 열 목록은 버린다
    if databases:
        cfg["_databases"] = [{"id": d.get("id"), "title": d.get("title"), "columns": list(d.get("columns") or [])}
                             for d in databases]   # 다음에 웹에서 DB 를 바꿀 수 있게 찾은 목록을 기억한다
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(p, 0o600)   # 이 파일에는 토큰이 들어 있다
    except Exception:
        pass
    print()
    print(f"[완료] {p.resolve()} 에 저장했습니다. (기록할 열: {column})")
    print("       이제 실행할 때 토큰·DB ID 는 다시 묻지 않고, 담당자 열만 고르면 됩니다.")
    print("       열을 바꾸고 싶으면 이 파일을 메모장으로 열어 column 값만 고쳐도 됩니다.")
    print("       (토큰이 든 파일이라 .gitignore 에 등록되어 커밋되지 않습니다.)")
    return load_notion_config(str(p))


def ask_notion_column(cfg: dict, transport=None) -> str:
    """'어느 담당자(열)에 기록할지'만 묻는다. 기본값 = notion_secret.json 에 저장된(직전에 고른) 열.

    고른 열은 곧바로 파일에 저장해 다음 실행의 기본값으로 기억한다(토큰·DB ID 는 다시 묻지 않는다).
    노션에서 열 목록을 읽지 못하면 저장된 열을 그대로 쓰고 묻지 않는다.
    """
    saved = str(cfg.get("column") or NOTION_DEFAULT_COLUMN).strip() or NOTION_DEFAULT_COLUMN
    cols = notion_list_columns(cfg["db_id"], cfg["token"], transport)
    if not cols:
        cols = [str(c) for c in (cfg.get("columns") or []) if str(c).strip()]
        if cols:
            print(f"[안내] 노션에서 열 목록을 읽지 못했습니다({notion_last_error() or '연결 확인 필요'})."
                  f" 저장해 둔 열 {len(cols)}개로 고릅니다.")
    choices = [saved] + [c for c in cols if c != saved]
    if len(choices) <= 1:
        print(f"[노션] 기록할 담당자 열: '{saved}' (저장된 열 그대로 · 다시 묻지 않음)")
        return saved
    print()
    print(" 이번에는 어느 담당자 열에 기록할까요?")
    for i, name in enumerate(choices, 1):
        print(f"   {i}) {name}" + ("   ← 저장된 열(기본)" if i == 1 else ""))
    try:
        raw = input(f" 담당자 열 번호 (그냥 Enter = 1번 {saved}): ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        raw = ""
    pick = saved
    if raw.isdigit() and 1 <= int(raw) <= len(choices):
        pick = choices[int(raw) - 1]
    elif raw in choices:
        pick = raw
    elif raw:
        print(f"  목록에 없는 값이라 저장된 열 '{saved}' 을(를) 씁니다.")
    if pick != saved:
        if save_notion_column(pick, cfg.get("file")):
            print(f"[기억] 이번 실행은 '{pick}' 열 · 다음 실행부터도 '{pick}' 을(를) 기본으로 씁니다.")
        else:
            print(f"[안내] 이번 실행만 '{pick}' 열로 기록합니다(설정 파일 저장 실패).")
    else:
        print(f"[노션] 기록할 담당자 열: '{pick}'")
    return pick


def ask_run_mode() -> tuple[str, int]:
    """대화형 실행: 모드(1=노션 미체크만 / 2=카카오 전체 중 신청 안 한 것)와 개수를 물어본다."""
    print()
    print("실행 모드를 골라 주세요.")
    print("  1) 노션 미체크 목록만 불러오기 (신청 안 한 것만)")
    print("  2) 카카오 전체 중 신청 안 한 것 (인기순/마감임박순)")
    mode = ""
    while mode not in ("1", "2"):
        try:
            raw = input("번호 [1/2] (그냥 Enter = 2): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return "list", LIMIT_DEFAULT
        if raw == "":
            mode = "2"
        elif raw in ("1", "2"):
            mode = raw
        else:
            print("  1 또는 2 중에서 골라 주세요.")
    if mode == "1":
        return "notion", ask_limit(LIMIT_DEFAULT_UNCHECKED,
                                   f"몇 개 신청할까요? (그냥 Enter = {LIMIT_DEFAULT_UNCHECKED}개, 0 또는 '전체' = 전부): ")
    return "list", ask_limit(LIMIT_DEFAULT)


# ---------------------------------------------------------------------------
# 5. Playwright (로그인 / 신청) — 무거우므로 필요할 때만 import
# ---------------------------------------------------------------------------
class LoginRequired(Exception):
    pass


def _pick_device(p):
    for name in DEVICE_CANDIDATES:
        if name in p.devices:
            return p.devices[name]
    print("[경고] 등록된 iPhone 기기 프로필이 없어 기본 모바일 설정으로 실행합니다.")
    return {"user_agent": MOBILE_UA, "viewport": {"width": 390, "height": 844},
            "is_mobile": True, "has_touch": True, "device_scale_factor": 3}


def _browser_hint(exc) -> str:
    """playwright 가 내는 불친절한 오류를 사용자용 문장으로 바꾼다."""
    msg = str(exc)
    if "Executable doesn't exist" in msg or "playwright install" in msg:
        return "브라우저(크로미움)가 설치되지 않았습니다. run.bat 을 다시 실행해 주세요(자동 설치)."
    if "Host system is missing dependencies" in msg:
        return "브라우저 실행에 필요한 시스템 파일이 없습니다(리눅스: playwright install-deps)."
    return ""


def _launch(p, headless: bool, mode: str = "mobile"):
    """영구 프로필(kakao_profile)로 브라우저 실행.

    mode="mobile" : 체험단 신청용(iPhone 14 에뮬레이션). 데스크톱 UA 로 열면 /pc-restricted 로 막힌다.
    mode="desktop": 로그인용. gift 의 로그인 분기가 모바일 UA 에서는 '카카오톡 앱으로 열기'로 빠지므로
                    로그인만은 데스크톱 UA 로 진행한다(쿠키는 UA 와 무관하게 같은 프로필에 저장된다).
    """
    # playwright.sync_api.sync_playwright 로 연 브라우저(p)를 넘겨받는다(문서화용 주석).
    if mode == "desktop":
        opts = {"user_agent": DESKTOP_UA, "viewport": dict(DESKTOP_VIEWPORT)}
    else:
        opts = dict(_pick_device(p))
        opts.pop("default_browser_type", None)

    ctx = p.chromium.launch_persistent_context(
        str(Path(PROFILE_DIR).resolve()),
        headless=headless,
        locale="ko-KR",
        timezone_id="Asia/Seoul",
        args=["--disable-blink-features=AutomationControlled"],
        **opts,
    )
    ctx.set_default_timeout(8000)
    return ctx


def _restore_state(ctx) -> int:
    """kakao_state.json 이 있으면 쿠키를 프로필에 복원한다(프로필이 날아간 경우 대비)."""
    cookies = _load_state_cookies()
    if not cookies:
        return 0
    try:
        ctx.add_cookies(cookies)
        print(f"[세션] kakao_state.json 쿠키 {len(cookies)}개를 불러왔습니다.")
        return len(cookies)
    except Exception as exc:
        print(f"[경고] kakao_state.json 쿠키 복원 실패: {type(exc).__name__}")
        return 0


def _ensure_session(ctx) -> bool:
    """프로필 세션을 먼저 확인하고, 없을 때만 kakao_state.json 백업을 복원한다.

    (새 프로필에 이미 있는 세션을 오래된 백업 쿠키로 덮어써 로그아웃시키지 않기 위한 순서)
    """
    if _logged_in(ctx):
        return True
    if _restore_state(ctx) and _logged_in(ctx):
        print("[세션] kakao_state.json 백업 세션으로 로그인 상태를 확인했습니다.")
        return True
    return False


def _login_probe(ctx) -> tuple:
    """(status, error) — HISTORY_API 를 한 번 호출해 로그인 여부를 본다. 200 이면 로그인 상태."""
    try:
        resp = ctx.request.get(
            f"{HISTORY_API}?page=0&size=1",
            headers={"User-Agent": MOBILE_UA, "Referer": LOGIN_TARGET},
        )
        return resp.status, ""
    except Exception as exc:
        return None, str(exc)[:120]


def _logged_in(ctx) -> bool:
    return _login_probe(ctx)[0] == 200


def _login_url(target: str = LOGIN_TARGET) -> str:
    """gift 세션을 발급하는 '데스크톱 웹 로그인' 입구 주소(2026-11-20 실측).

    gift 번들(chunk-ZOOQ4WOZ.js)의 인증 서비스는
        login() → isKakaotalk || isMobileOrTablet ? loginApp() : getWebAuthUrl()
    로 갈라진다. 즉 모바일 UA 에서는 로그인 버튼이 /giftbox-redirect(카카오톡 앱 안내)로 빠지고,
    그 화면의 '카카오 계정으로 로그인하기'는 accounts.kakao.com → /unsup/giftbox 로 돌아와
    gift 세션을 만들지 못한다. 그래서 모바일 창에서 손으로 로그인해도 체험단 페이지는 계속 로그아웃 상태다.

    데스크톱 분기의 getWebAuthUrl() 이 만드는 주소는 UA 와 무관하게 동작하며,
    shopping-userauth-web → kauth.kakao.com/oauth/authorize → accounts.kakao.com/login
    → gift.kakao.com/a/v1/web/login 순서로 돌아와 gift 쿠키를 실제로 발급한다.
    """
    inner = f"{GIFT_WEB_LOGIN}?redirectUrl={urllib.parse.quote(target, safe='')}"
    return f"{AUTH_WEB}/login?channel=GIFT&redirect_url={urllib.parse.quote(inner, safe='')}"


def _cookie_summary(cookies: list) -> dict:
    """도메인별 쿠키 개수만 센다(쿠키 값은 절대 출력하지 않는다)."""
    out: dict = {}
    for c in cookies or []:
        domain = str(c.get("domain") or "").lstrip(".")
        if domain:
            out[domain] = out.get(domain, 0) + 1
    return out


def _domain_count(summary: dict, host: str) -> int:
    """해당 호스트에 직접 설정된 쿠키만 센다('kakao.com' 이 '*.kakao.com' 까지 세지 않게)."""
    return int(summary.get(host, 0)) + int(summary.get("." + host, 0))


def _enter_pressed() -> bool:
    """검은 창에서 Enter 가 눌렸는지 논블로킹으로 확인(터미널이 아니면 무시)."""
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return False
        if os.name == "nt":
            import msvcrt
            if msvcrt.kbhit():
                msvcrt.getwch()
                return True
            return False
        import select
        readable, _, _ = select.select([sys.stdin], [], [], 0)
        if readable:
            sys.stdin.readline()
            return True
    except Exception:
        pass
    return False


def _wait_for_login(page, ctx, wait_seconds: int = LOGIN_WAIT_SECONDS) -> tuple:
    """2초 간격으로 로그인 여부를 폴링한다. Enter 를 누르면 즉시 한 번 더 확인한다.

    (2초에 1회만 조회한다. 상대 서비스에 부담을 주지 않도록 0.1초 간격으로 두드리지 않는다.)
    반환: (로그인여부, 확인횟수)
    """
    deadline = time.time() + wait_seconds
    checks = 0
    while True:
        checks += 1
        if _login_probe(ctx)[0] == 200:
            return True, checks
        if time.time() >= deadline:
            return False, checks

        waited = 0.0
        while waited < LOGIN_POLL_SECONDS:
            try:
                page.wait_for_timeout(100)
            except Exception:  # 사용자가 창을 닫은 경우
                return _login_probe(ctx)[0] == 200, checks
            waited += 0.1
            if _enter_pressed():
                break
        left = int(max(0, deadline - time.time()))
        print(f"\r  [대기] 로그인 감지 중… {wait_seconds - left}s / {wait_seconds}s "
              f"(Enter 로 즉시 확인)      ", end="", flush=True)


def _verify_mobile_session(p, attempts: int = 2) -> tuple:
    """로그인 후 실제 신청에 쓰는 모바일(iPhone 14) 화면에서도 세션이 유지되는지 확인한다.

    반환: (HISTORY_API 상태코드 또는 None, 오류문자열, 안내 dict)

    실측(2026-12-08): 데스크톱 창에서 로그인해 HISTORY_API 200 을 받은 '직후' 새로 띄운 모바일 창은
    401 을 돌려줬다. gift 세션(JSESSIONID 등)은 브라우저를 닫으면 사라지는 쿠키라 프로필 폴더에
    남지 않고, 로그인 때 저장한 kakao_state.json 에만 들어 있다. 신청 단계(_ensure_session)는 그
    백업을 복원해 통과하는데, 이 검증만 복원 없이 프로필로만 확인해 '로그인 실패(코드 3)'로 끝냈다.

    → ① 새 모바일 창의 프로필 확인 ② 안 되면 kakao_state.json 세션 복원 후 재확인
      ③ 그래도 안 되면 신청 화면을 한 번 열어(재진입) gift 세션을 다시 받게 한 뒤 재확인
      ④ 한 번 더(새 창으로) 반복 — 첫 창을 열 때의 프로필 잠금·쿠키 기록 지연도 덮는다.
    """
    status, err = None, ""
    note: dict = {}
    total = max(1, int(attempts or 1))
    for attempt in range(1, total + 1):
        try:
            ctx = _launch(p, headless=True, mode="mobile")
        except Exception as exc:
            note = {"attempt": attempt, "launch_error": f"{type(exc).__name__}: {str(exc)[:80]}"}
            status, err = "launch_error", note["launch_error"]
            time.sleep(0.5 * attempt)
            continue
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            status, err = _login_probe(ctx)
            if status != 200:
                restored = _restore_state(ctx)
                if restored:
                    note["restored"] = restored
                    status, err = _login_probe(ctx)
            if status != 200:
                # 재진입: 신청 화면을 실제로 열면 gift 번들의 /a/v1/web/login 이 세션을 다시 만든다.
                try:
                    page.goto(LOGIN_TARGET, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1200)
                    note["reentry"] = True
                except Exception:
                    pass
                status, err = _login_probe(ctx)
            if status == 200:
                note["attempt"] = attempt
                return 200, "", note
        finally:
            try:
                ctx.close()
            except Exception:
                pass
        if attempt < total:
            time.sleep(0.6 * attempt)
    note.setdefault("attempt", total)
    return status, err, note


def _active_is(loc):
    """이 칸이 지금 document.activeElement 인지. 확인할 수 없으면 None(판단 보류)."""
    try:
        return bool(loc.evaluate("el => el === document.activeElement"))
    except Exception:
        return None


def _focus_login_password(page, wait_seconds: float = LOGIN_FOCUS_WAIT_SECONDS) -> bool:
    """로그인 창의 비밀번호 입력칸으로 커서를 옮긴다(비밀번호 입력·클릭 제출은 하지 않음).

    실사용 보고(2026-12-01): 창이 열려도 커서가 비밀번호가 아니라 주소창에 있어 바로 타이핑이 안 됐다.
      · DOM focus() 만으로는 크롬 창의 UI 포커스(주소창)가 웹 화면으로 넘어오지 않는다.
      · 그래서 ① 창을 앞으로(bring_to_front·window.focus) ② 비밀번호 칸이 보일 때까지 기다린 뒤
        ③ 실제 좌표 클릭으로 캐럿을 넣고 ④ document.activeElement 로 확인하는 순서로 바꿨다.
        ③이 막히면 DOM focus() 로 폴백하고, 포커스는 편의 기능이라 어떤 경우에도 예외를 밖으로 던지지 않는다.
    """
    # ① 창을 앞으로 — 주소창이 아니라 웹 화면이 키보드를 받게 한다.
    try:
        page.bring_to_front()
    except Exception:
        pass
    try:
        page.evaluate("() => window.focus()")
    except Exception:
        pass
    try:
        deadline = time.time() + max(0.0, float(wait_seconds or 0))
    except (TypeError, ValueError):
        deadline = time.time()
    attempts = 0
    max_attempts = 12                # 짧은 시간에 수백 번 되풀이하지 않게 횟수도 제한
    while attempts < max_attempts:
        attempts += 1
        # ② 비밀번호 칸이 실제로 그려질 때까지 잠깐 기다린다(비동기 렌더링 대비).
        try:
            page.wait_for_selector(LOGIN_PASSWORD_WAIT_SELECTOR, state="visible", timeout=500)
        except Exception:
            pass
        for sel in LOGIN_PASSWORD_SELECTORS:
            try:
                loc = page.locator(sel).first
                if not _visible(loc):
                    continue
                try:
                    loc.scroll_into_view_if_needed(timeout=1000)
                except Exception:
                    pass
                # ③ 첫 순위: 실제 좌표 클릭 — 캐럿을 넣고 크롬의 주소창 포커스를 웹 화면으로 옮긴다.
                try:
                    loc.click(timeout=2000)
                    if _active_is(loc) is not False:
                        return True
                except Exception:
                    pass
                # ③-2: Playwright focus()
                try:
                    loc.focus(timeout=2000)
                    if _active_is(loc) is not False:
                        return True
                except Exception:
                    pass
                # ③-3: 페이지 안에서 직접 focus()
                try:
                    loc.evaluate("el => el.focus()")
                    if _active_is(loc) is not False:
                        return True
                except Exception:
                    pass
            except Exception:
                continue          # 다음 셀렉터로 넘어간다(화면 개편·일시 렌더링 실패 대비)
        if time.time() >= deadline:
            return False
        # ④ 화면이 늦게 떠도 다시 시도(사용자는 잠깐 기다리기만 하면 된다).
        delay = min(LOGIN_FOCUS_RETRY_MS / 1000.0, max(0.0, deadline - time.time()))
        started = time.time()
        try:
            page.wait_for_timeout(int(delay * 1000))
        except Exception:
            pass
        if time.time() - started < delay * 0.5:     # 즉시 반환하는 환경에서도 촘촘히 돌지 않게
            time.sleep(delay)
    return False


def _fill_login_id(page, login_id: str, wait_seconds: float = LOGIN_ID_FILL_WAIT_SECONDS,
                   focus_wait_seconds: float = LOGIN_FOCUS_WAIT_SECONDS) -> bool:
    """로그인 창의 아이디 입력칸에 login_id 를 미리 채운다(비밀번호는 채우지 않음).

    카카오 로그인 주소(accounts.kakao.com/login)로 넘어간 뒤 화면이 그려질 때까지 잠깐 기다렸다가
    보이는 첫 입력칸에 fill() 한다. 셀렉터는 화면 개편에 대비해 여러 개를 차례로 시도하고,
    하나도 못 찾거나 fill 이 실패해도 로그인 대기 흐름이 끊기지 않도록 예외를 밖으로 던지지 않는다.
    """
    login_id = (login_id or "").strip()
    if not login_id:
        return False
    try:
        deadline = time.time() + max(0.0, float(wait_seconds or 0))
    except (TypeError, ValueError):
        deadline = time.time()
    while True:
        for sel in LOGIN_ID_SELECTORS:
            try:
                loc = page.locator(sel).first
                if not _visible(loc):
                    continue
                loc.fill(login_id, timeout=3000)
                print(f"[로그인] 저장된 아이디를 미리 채웠습니다: {login_id}")
                if _focus_login_password(page, focus_wait_seconds):
                    print("         커서를 비밀번호 칸으로 옮겼습니다 — 마우스 없이 비밀번호만 치고 Enter "
                          "(비밀번호는 화면·로그에 남지 않습니다).")
                else:
                    print("         [안내] 비밀번호 칸에 커서를 두지 못했습니다 — 창에서 비밀번호 칸을 한 번 누른 뒤 "
                          "비밀번호를 입력해 주세요(비밀번호는 화면·로그에 남지 않습니다).")
                return True
            except Exception:
                continue          # 다음 셀렉터로 넘어간다(화면 개편·일시 렌더링 실패 대비)
        if time.time() >= deadline:
            break
        try:
            page.wait_for_timeout(400)
        except Exception:
            time.sleep(0.4)
    print("[안내] 아이디 입력칸을 자동으로 찾지 못했습니다. 화면에서 직접 입력해 주세요.")
    return False


# ---- 자동 로그인 — 비밀번호는 이 PC에만(DPAPI 암호화) -------------------------
#   · 저장 파일은 프로그램 폴더의 credentials.dat 하나뿐이다. 저장소·깃허브·클라우드로 보내지 않는다.
#   · 저장 내용은 Windows DPAPI(CryptProtectData, 현재 사용자 계정 스코프)로 암호화한 바이트만이다.
#     DPAPI 를 쓸 수 없는 환경(리눅스·맥 등)에서는 저장하지 않고 매번 입력받는다(평문 대체 없음).
CREDENTIALS_FILE = "credentials.dat"
CREDENTIALS_MAGIC = b"KGT1"          # 형식 식별자(비밀번호 아님). 그 뒤가 DPAPI 암호문이다.
CRYPTPROTECT_UI_FORBIDDEN = 0x1
AUTO_LOGIN_WAIT_SECONDS = 90
AUTO_LOGIN_POLL_SECONDS = 2
# 로그인이 막혔을 때(캡차·2단계 인증·다른 기기 확인) 화면에 나오는 문구 — 우회하지 않고 멈춘다.
LOGIN_BLOCK_MARKERS = (
    "자동입력 방지", "보안 문자", "보안문자", "captcha", "Captcha",
    "2단계 인증", "2단계인증", "추가 인증", "추가인증", "인증 코드", "인증번호 입력",
    "다른 기기에서 로그인", "다른 기기", "기기 확인",
)
LOGIN_ERROR_MARKERS = (
    "올바르지 않습니다", "일치하지 않습니다", "계정 또는 비밀번호를 확인",
)


def _dpapi_blob(data: bytes):
    """ctypes DATA_BLOB — DPAPI 입출력 구조체."""
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buffer = ctypes.create_string_buffer(data, len(data) or 1)
    return DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))


def dpapi_available() -> bool:
    """이 PC에서 DPAPI 암호화를 쓸 수 있는지(윈도우)."""
    return os.name == "nt"


def dpapi_protect(data: bytes) -> bytes:
    """DPAPI 로 암호화(현재 윈도우 사용자 계정 스코프). 실패하면 예외."""
    import ctypes
    source = _dpapi_blob(data)
    target = _dpapi_blob(b"")
    ok = ctypes.windll.crypt32.CryptProtectData(       # type: ignore[attr-defined]
        ctypes.byref(source), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(target))
    if not ok:
        raise OSError("DPAPI 암호화에 실패했습니다")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)   # type: ignore[attr-defined]


def dpapi_unprotect(data: bytes) -> bytes:
    """DPAPI 암호문을 푼다(이 PC·이 윈도우 계정에서만 가능). 실패하면 예외."""
    import ctypes
    source = _dpapi_blob(data)
    target = _dpapi_blob(b"")
    ok = ctypes.windll.crypt32.CryptUnprotectData(     # type: ignore[attr-defined]
        ctypes.byref(source), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(target))
    if not ok:
        raise OSError("DPAPI 복호화에 실패했습니다")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)   # type: ignore[attr-defined]


def credentials_path(path=None) -> Path:
    return Path(path) if path is not None else Path(CREDENTIALS_FILE)


_CREDENTIALS_LOCK = threading.Lock()


def _read_credentials(target: Path) -> list[dict]:
    if not dpapi_available():
        return []
    try:
        raw = target.read_bytes()
        if not raw.startswith(CREDENTIALS_MAGIC):
            return []
        data = json.loads(dpapi_unprotect(raw[len(CREDENTIALS_MAGIC):]).decode("utf-8"))
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    entries = data.get("entries") if data.get("version") == 2 else [data]
    if not isinstance(entries, list):
        return []
    saved = {}
    for entry in entries:
        if isinstance(entry, dict):
            login_id = str(entry.get("login_id") or "").strip()
            password = str(entry.get("password") or "")
            if login_id and password:
                saved[login_id.casefold()] = {"login_id": login_id, "password": password}
    return list(saved.values())


def _write_credentials(target: Path, entries: list[dict]) -> None:
    payload = json.dumps({"version": 2, "entries": entries}, ensure_ascii=False).encode("utf-8")
    blob = dpapi_protect(payload)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
            temp_path = Path(f.name)
            f.write(CREDENTIALS_MAGIC + blob)
        temp_path.replace(target)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def save_credentials(login_id: str, password: str, path=None) -> dict:
    """계정의 암호를 DPAPI로 암호화해 저장한다."""
    login_id = str(login_id or "").strip()
    if not login_id or not password:
        return {"ok": False, "error": "아이디와 비밀번호가 있어야 저장할 수 있습니다."}
    if not dpapi_available():
        return {"ok": False, "error": "이 PC(Windows)에서만 암호를 저장할 수 있습니다 — 저장하지 않고 매번 입력받습니다."}
    target = credentials_path(path)
    with _CREDENTIALS_LOCK:
        entries = {entry["login_id"].casefold(): entry for entry in _read_credentials(target)}
        entries[login_id.casefold()] = {"login_id": login_id, "password": password}
        try:
            _write_credentials(target, list(entries.values()))
        except Exception as exc:
            return {"ok": False, "error": f"암호를 저장하지 못했습니다({type(exc).__name__}) — 다음 실행에서 다시 입력해 주세요."}
    return {"ok": True, "path": str(target), "count": len(entries)}


def load_credentials(login_id: str | None = None, password: bool = True, path=None) -> dict | None:
    """지정한 계정, 또는 유일하게 저장된 계정의 자격을 읽는다."""
    entries = _read_credentials(credentials_path(path))
    if login_id is None:
        saved = entries[0] if len(entries) == 1 else None
    else:
        key = str(login_id).strip().casefold()
        saved = next((entry for entry in entries if entry["login_id"].casefold() == key), None)
    if saved and not password:
        return {"login_id": saved["login_id"]}
    return saved


def credentials_state(path=None) -> dict:
    """화면 표시용 저장 상태와 계정 목록을 반환한다."""
    target = credentials_path(path)
    ids = [entry["login_id"] for entry in _read_credentials(target)]
    login_id = ids[0] if len(ids) == 1 else None
    return {"saved": bool(ids), "login_id": login_id, "masked": _mask_login_id(login_id) if login_id else None,
            "file": target.name, "dpapi": dpapi_available(), "ids": ids, "count": len(ids)}


def delete_credentials(login_id: str | None = None, path=None) -> dict:
    """지정한 계정의 암호 또는 암호 파일 전체를 지운다."""
    target = credentials_path(path)
    missing = "저장된 암호가 없습니다."
    with _CREDENTIALS_LOCK:
        entries = _read_credentials(target)
        remaining = []
        if login_id is not None:
            key = str(login_id).strip().casefold()
            remaining = [entry for entry in entries if entry["login_id"].casefold() != key]
            if len(remaining) == len(entries):
                return {"ok": True, "removed": False, "detail": missing, "count": len(entries)}
        try:
            if remaining:
                _write_credentials(target, remaining)
            else:
                try:
                    target.unlink()
                except FileNotFoundError:
                    return {"ok": True, "removed": False, "detail": missing, "count": 0}
        except Exception as exc:
            return {"ok": False, "removed": False, "count": len(entries),
                    "error": f"저장된 암호를 지우지 못했습니다({type(exc).__name__})."}
    return {"ok": True, "removed": True, "detail": "이 PC에 저장된 암호를 지웠습니다.", "count": len(remaining)}


def _mask_login_id(login_id: str) -> str:
    """아이디 가림 — 앞 3자와 끝 2자만 남긴다(예: abc***@kakao.com → abc***om)."""
    text = str(login_id or "")
    if len(text) <= 4:
        return "●" * len(text)
    return f"{text[:3]}{'●' * min(4, len(text) - 5)}{text[-2:]}"


def mask_password(value: str | None = None) -> str:
    """로그·화면에 쓰는 비밀번호 마스크(값 자체는 쓰지 않는다)."""
    return "●●●●" if value is None or str(value) else "(없음)"


def accounts_login_ids(path: str | Path | None = None) -> list[str]:
    """계정 메모장(accounts.txt)의 아이디 목록 — 주석·빈 줄 무시, 중복 제거."""
    target = Path(path) if path is not None else Path("accounts.txt")
    try:
        text = target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return []
    out, seen = [], set()
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        account = line.split("|", 1)[1].strip() if "|" in line else line
        if not account or account.casefold() in seen:
            continue
        seen.add(account.casefold())
        out.append(account)
    return out


SETTINGS_FILE = "state/settings.json"
EXCLUDED_FILE = "state/excluded_campaigns.json"
ACCOUNT_MAP_FILE = "state/notion_account_map.json"
SESSION_ACCOUNT_FILE = "state/session_account.json"
_LOCAL_STATE_LOCK = threading.RLock()


def _read_local_state(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_local_state(path, data: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                     delete=False) as file:
        pending = Path(file.name)
    try:
        pending.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)


def normalize_gap(value=1, unit="min") -> dict:
    unit = unit if unit in ("min", "sec") else "min"
    scale = 60 if unit == "min" else 1
    try:
        number = float(value) if not isinstance(value, bool) else math.nan
    except (ValueError, TypeError, OverflowError):
        number = math.nan
    seconds = round(min(3600, max(0, number * scale)), 1) if math.isfinite(number) else 60
    return {"batch_gap_value": round(seconds / scale, 10), "batch_gap_unit": unit,
            "batch_gap_sec": seconds}


def gap_seconds(value=1, unit="min") -> float:
    return normalize_gap(value, unit)["batch_gap_sec"]


def parse_gap_text(value) -> float:
    match = re.fullmatch(r"\s*([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))\s*(min|sec|m|s|분|초)?\s*",
                         str(value), re.IGNORECASE)
    if not match:
        raise argparse.ArgumentTypeError("대기 시간은 초 또는 단위와 함께 입력하세요(90, 1.5m, 2분).")
    return gap_seconds(match[1], "min" if (match[2] or "").lower() in ("min", "m", "분") else "sec")


def format_gap(seconds: float) -> str:
    minutes, seconds = divmod(round(seconds, 1), 60)
    if minutes and seconds:
        return f"{int(minutes)}분 {seconds:g}초"
    return f"{int(minutes)}분" if minutes else f"{seconds:g}초"


def _normalize_settings(data: dict) -> dict:
    if "batch_gap_value" in data:
        gap = normalize_gap(data["batch_gap_value"], data.get("batch_gap_unit", "min"))
    elif "batch_gap_sec" in data:
        gap = normalize_gap(data["batch_gap_sec"], "sec")
    else:
        gap = normalize_gap()
    excluded = data.get("participate_exclude")
    gap["participate_exclude"] = list(dict.fromkeys(
        key.strip().casefold() for key in excluded if isinstance(key, str) and key.strip()
    )) if isinstance(excluded, list) else []
    return gap


def load_settings(path=None) -> dict:
    return _normalize_settings(_read_local_state(path or SETTINGS_FILE))


def save_settings(updates: dict, path=None) -> dict:
    target = path or SETTINGS_FILE
    with _LOCAL_STATE_LOCK:
        current = load_settings(target)
        if "batch_gap_sec" in updates and not {"batch_gap_value", "batch_gap_unit"} & updates.keys():
            current.update(normalize_gap(updates["batch_gap_sec"], "sec"))
        current.update({key: updates[key] for key in current if key in updates and key != "batch_gap_sec"})
        result = _normalize_settings(current)
        _write_local_state(target, result)
        return result


def eligible_batch_accounts(accounts) -> list[str]:
    saved = {account.casefold() for account in credentials_state().get("ids", [])}
    return [account for account in accounts if account.casefold() in saved]


def selected_batch_accounts(accounts, settings=None) -> list[str]:
    excluded = set((load_settings() if settings is None else settings)["participate_exclude"])
    return [account for account in accounts if account.casefold() not in excluded]


def account_map_path(path=None) -> Path:
    return Path(path or ACCOUNT_MAP_FILE)


def load_account_map(path=None) -> dict:
    return {key: {field: row.get(field, "") for field in ("account", "column", "nickname", "source", "at")}
            for key, row in _read_local_state(account_map_path(path)).items()
            if isinstance(row, dict) and all(isinstance(row.get(field, ""), str)
                                             for field in ("account", "column", "nickname", "source", "at"))
            and row.get("column")}


def save_account_column(account, column, nickname="", source="manual", path=None) -> dict:
    account, column = account.strip(), column.strip()
    if not account:
        return {}
    key = account.casefold()
    with _LOCAL_STATE_LOCK:
        mapping = load_account_map(path)
        existing = mapping.get(key, {})
        if source != "manual" and (existing.get("source") == "manual" or
                                   (source == "nickname" and existing.get("source") == "run")):
            return existing
        if not column:
            mapping.pop(key, None)
            entry = {}
        else:
            entry = {"account": account, "column": column, "nickname": nickname, "source": source,
                     "at": datetime.now().isoformat(timespec="seconds")}
            mapping[key] = entry
        _write_local_state(account_map_path(path), mapping)
        return entry


def account_map_column(account, path=None) -> str | None:
    return load_account_map(path).get(account.strip().casefold(), {}).get("column")


def remember_session_account(login_id: str) -> None:
    _write_local_state(SESSION_ACCOUNT_FILE, {"login_id": login_id})


def session_account() -> str | None:
    saved = _read_local_state(SESSION_ACCOUNT_FILE).get("login_id")
    return saved if isinstance(saved, str) else None


def forget_session_account() -> None:
    Path(SESSION_ACCOUNT_FILE).unlink(missing_ok=True)


def _body_text(page, limit: int = 4000) -> str:
    """화면 본문 텍스트(로그인 확인·차단 화면 감지용). 실패하면 빈 문자열."""
    for getter in (lambda: page.inner_text("body", timeout=2500),
                   lambda: page.evaluate("() => (document.body && document.body.innerText) || ''")):
        try:
            text = getter()
            if isinstance(text, str) and text.strip():
                return text[:limit]
        except Exception:
            continue
    return ""


def login_blocked_reason(text: str) -> str | None:
    """캡차·2단계 인증·다른 기기 확인 문구가 보이면 그 사유(자동 우회 금지)."""
    lowered = str(text or "")
    for marker in LOGIN_BLOCK_MARKERS:
        if marker.lower() in lowered.lower():
            if marker in ("자동입력 방지", "보안 문자", "보안문자", "captcha", "Captcha"):
                return "자동입력 방지(캡차) 화면이 떴습니다"
            if marker in ("2단계 인증", "2단계인증", "추가 인증", "추가인증", "인증 코드", "인증번호 입력"):
                return "2단계 인증 화면이 떴습니다"
            if marker in ("다른 기기에서 로그인", "다른 기기", "기기 확인"):
                return "다른 기기 로그인 확인 화면이 떴습니다"
            return "추가 확인 화면이 떴습니다"
    return None


def login_error_reason(text: str) -> str | None:
    """아이디·비밀번호가 틀렸다는 안내 문구를 찾아 사유로 돌려준다."""
    for marker in LOGIN_ERROR_MARKERS:
        if marker in str(text or ""):
            return f"아이디 또는 비밀번호가 맞지 않습니다(화면: '{marker}')"
    return None


def _fill_login_password(page, password: str) -> bool:
    """로그인 창의 비밀번호 칸을 채운다(값은 로그에 남기지 않는다)."""
    if not password:
        return False
    for sel in LOGIN_PASSWORD_SELECTORS:
        try:
            loc = page.locator(sel).first
            if not _visible(loc):
                continue
            loc.fill(password, timeout=4000)
            return True
        except Exception:
            continue
    return False


def _submit_login(page) -> str | None:
    """비밀번호 칸에서 Enter → 실패하면 [로그인] 버튼 클릭. 성공한 방법을 돌려준다."""
    for sel in LOGIN_PASSWORD_SELECTORS:
        try:
            loc = page.locator(sel).first
            if not _visible(loc):
                continue
            loc.press("Enter", timeout=4000)
            return "Enter"
        except Exception:
            continue
    clicked = _click_first(page, [r"^로그인$", r"로그인", r"^Login$", r"확인"])
    return f"버튼:{clicked}" if clicked else None


def _login_attempt(page, ctx, login_id: str, password: str,
                   wait_seconds: int = AUTO_LOGIN_WAIT_SECONDS) -> dict:
    """열린 로그인 창에서 아이디·비밀번호를 채우고 결과를 확인한다(자동 우회 없음).

    반환: {"ok": bool, "detail": str, "blocked": str|None, "cookies": int}
    """
    for attempt in range(2):
        result = _login_attempt_once(page, ctx, login_id, password, wait_seconds)
        if not result.pop("timed_out", False) or attempt == 1:
            return result
        # 화면 확인만 늦었고 실제로는 로그인됐을 수 있다 — 다시 시도하기 전에 한 번 더 확인한다.
        if _login_probe(ctx)[0] == 200:
            return {"ok": True, "detail": "로그인 확인(HISTORY_API 200 · 확인 지연)", "blocked": None}
        print("[자동 로그인] 로그인 확인이 늦어 한 번 다시 시도합니다.")


def _login_attempt_once(page, ctx, login_id, password, wait_seconds) -> dict:
    try:
        page.goto(_login_url(), wait_until="domcontentloaded", timeout=60000)
    except Exception as exc:
        return {"ok": False, "detail": f"로그인 페이지를 열지 못했습니다({_wish_exception(exc)})", "blocked": None}
    try:
        page.bring_to_front()      # 확인 화면(2단계 인증 등)이 뜨면 사용자가 바로 볼 수 있게
    except Exception:
        pass
    if hasattr(page, "get_by_role"):
        _click_first(page, (r"다른 계정으로 로그인", r"계정 추가"))
    if not _fill_login_id(page, login_id):
        return {"ok": False, "detail": "로그인 화면에서 아이디 칸을 찾지 못했습니다.", "blocked": None}
    if not _fill_login_password(page, password):
        return {"ok": False, "detail": "로그인 화면에서 비밀번호 칸을 찾지 못했습니다.", "blocked": None}
    method = _submit_login(page)
    if not method:
        return {"ok": False, "detail": "로그인 버튼을 찾지 못했습니다(화면에서 직접 눌러 주세요).", "blocked": None}

    deadline = time.time() + max(5, int(wait_seconds or 0))
    while time.time() < deadline:
        status, err = _login_probe(ctx)
        if status == 200:
            return {"ok": True, "detail": f"로그인 확인(HISTORY_API 200 · {method})", "blocked": None}
        text = _body_text(page)
        blocked = login_blocked_reason(text)
        if blocked:
            try:
                page.bring_to_front()
            except Exception:
                pass
            return {"ok": False, "blocked": blocked,
                    "detail": f"{blocked} — 자동으로 넘기지 않았습니다. 열린 창에서 직접 마쳐 주세요."}
        wrong = login_error_reason(text)
        if wrong:
            return {"ok": False, "detail": wrong, "blocked": None}
        try:
            page.wait_for_timeout(int(AUTO_LOGIN_POLL_SECONDS * 1000))
        except Exception:
            break
    return {"ok": False, "blocked": None, "timed_out": True,
            "detail": f"{wait_seconds}초 안에 로그인이 확인되지 않았습니다."}


def _save_login_state(ctx) -> str:
    """로그인 성공 후 세션 백업(storage_state)을 저장하고 경로/사유를 돌려준다."""
    try:
        ctx.storage_state(path=STATE_FILE)
        return str(Path(STATE_FILE).resolve())
    except Exception as exc:
        return f"저장 실패({type(exc).__name__})"


def run_auto_login(mode: str = "desktop", login_id: str = "", password: str | None = None,
                   save: bool = False, wait_seconds: int = AUTO_LOGIN_WAIT_SECONDS) -> int:
    """한 번 누르면 카카오 로그인이 끝나는 자동 로그인(웹 조종판·CLI 공용).

    · 비밀번호는 인자로 받거나(웹), 이 PC에 저장된 DPAPI 암호문에서만 읽는다.
    · CLI 에서 저장값이 없으면 getpass 로 숨겨 입력받는다(명령줄·로그에 남기지 않음).
    · 캡차·2단계 인증·다른 기기 확인이 뜨면 우회하지 않고 창을 앞으로 보여 준 뒤 멈춘다.
    반환: 0 성공 / 1 실패 / 3 로그인은 됐지만 신청 화면 검증 실패
    """
    from playwright.sync_api import sync_playwright

    login_id = str(login_id or "").strip()
    saved = load_credentials(login_id or None)
    if not login_id and saved:
        login_id = saved["login_id"]
    if not login_id:
        ids = accounts_login_ids()
        if len(ids) == 1:
            login_id = ids[0]
        else:
            print("[자동 로그인] 아이디를 고르지 않았습니다." +
                  (" accounts.txt 의 아이디 중 하나를 --login-id 로 지정해 주세요." if ids else
                   " accounts.txt 에 아이디를 먼저 적어 주세요(웹 조종판 [⚙ 아이디 관리])."))
            return 1
    if saved and saved["login_id"].lower() != login_id.lower():
        saved = None
    if not password:
        password = (saved or {}).get("password") or ""
    if not password:
        if sys.stdin and sys.stdin.isatty():
            import getpass
            password = getpass.getpass(f"카카오 비밀번호({login_id}, 화면에 남지 않음): ")
        if not password:
            print("[자동 로그인] 비밀번호가 없습니다. 웹 조종판에서 입력하거나, 저장된 암호가 있는지 확인해 주세요.")
            return 1

    print(f"[자동 로그인] {login_id} · 비밀번호 {mask_password(password)}")
    # 남아 있던 세션이 이 아이디의 것이 아니면(또는 어느 계정인지 모르면) 브라우저 프로필째 지우고 시작한다.
    #   쿠키만 지우면 accounts.kakao.com 의 로컬 저장소가 남아 이전 계정으로 되돌아갈 수 있다.
    if login_id and (session_account() or "").casefold() != login_id.casefold():
        if Path(STATE_FILE).exists() or Path(PROFILE_DIR).exists():
            print("[세션] 남아 있던 세션을 지우고 이 계정으로 새로 로그인합니다.")
            logout(quiet=True)
    ok = False
    verify_status = None
    with sync_playwright() as p:
        ctx = _launch(p, headless=False, mode=mode)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            existing = _ensure_session(ctx)
            if existing and (session_account() or "").casefold() != login_id.casefold():
                print("[세션] 남아 있던 다른 계정 세션을 지우고 새로 로그인합니다.")
                ctx.clear_cookies()
                Path(STATE_FILE).unlink(missing_ok=True)
                forget_session_account()
                reset_session_cache()
                existing = False
            if existing:
                print("[자동 로그인] 이미 로그인 세션이 있습니다 — 세션만 다시 저장했습니다.")
                _save_login_state(ctx)
                ok = True
            else:
                print("[자동 로그인] 열린 창에서 아이디·비밀번호를 채우고 로그인합니다…")
                result = _login_attempt(page, ctx, login_id, password, wait_seconds)
                if result["ok"]:
                    try:
                        page.wait_for_timeout(1500)      # 쿠키 안정화
                    except Exception:
                        pass
                    saved_path = _save_login_state(ctx)
                    remember_session_account(login_id)
                    print(f"[자동 로그인] 성공 — {result['detail']} · 세션 저장: {saved_path}")
                    ok = True
                else:
                    print(f"[자동 로그인] 실패 — {result['detail']}")
                    if result.get("blocked"):
                        print("  → 열린 크롬 창에서 확인을 마친 뒤 [로그인 확인]을 눌러 주세요.")
        finally:
            try:
                ctx.close()
            except Exception:
                pass
        if ok:
            try:
                state = login_state()
                print(f"[자동 로그인] 지금 상태: {state.get('detail')}")
            except Exception:
                pass
            try:
                verify_status, verify_err, verify_note = _verify_mobile_session(p)
            except Exception:
                verify_status, verify_note = "launch_error", {}

    if ok:
        if verify_status == 200:
            print("  - [검증] 신청 화면(모바일 모드)에서도 세션 유지 확인 (HISTORY_API 200)")
            if verify_note.get("restored"):
                print(f"  - [세션] 저장한 세션 쿠키 {verify_note['restored']}개를 모바일 창에 다시 붙였습니다.")
        elif verify_status == "launch_error":
            print("  - [안내] 신청 화면 검증은 건너뜁니다.")
        else:
            # 데스크톱 창에서 HISTORY_API 200 으로 로그인은 확인됐다. 이 검증의 401 만으로 계정 전체를
            # 실패(코드 3)로 끝내면, 신청 단계(_ensure_session)에서 세션을 복원해 정상 진행될 계정까지 멈춘다.
            # 경고만 남기고 신청 단계의 판정에 맡긴다.
            print(f"  - [경고] 신청 화면(모바일 모드)에서 세션이 인식되지 않았습니다(HTTP {verify_status})."
                  " 로그인 자체는 확인됐으니 신청 단계에서 세션을 다시 확인합니다.")
        if save:
            res = save_credentials(login_id, password)
            if res.get("ok"):
                print(f"  - [저장] 이 PC에만 암호를 암호화 저장했습니다(DPAPI · {Path(res['path']).name}).")
            else:
                print(f"  - [저장 안 함] {res.get('error')}")
        return 0
    return 1


def run_login(mode: str = "desktop", login_id: str = "") -> int:
    from playwright.sync_api import sync_playwright

    login_url = _login_url()
    where = "데스크톱 크기" if mode == "desktop" else "모바일(iPhone) 크기"
    with sync_playwright() as p:
        ctx = _launch(p, headless=False, mode=mode)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        if _ensure_session(ctx):
            try:
                page.wait_for_timeout(300)
                ctx.storage_state(path=STATE_FILE)
            except Exception:
                pass
            ctx.close()
            print("[완료] 이미 로그인 세션이 있습니다. 세션을 kakao_state.json 에 다시 저장했습니다.")
            status, err, _note = _verify_mobile_session(p)
            if status == 200:
                print("  - [검증] 신청 화면(모바일 모드)에서도 세션 유지 확인 (HISTORY_API 200)")
            elif status == "launch_error":
                print(f"  - [안내] 신청 화면 검증은 건너뜀(창 실행 실패: {err}). 실제 신청(웹 조종판 [자동 신청 시작])에서 확인됩니다.")
            else:
                print(f"  - [경고] 신청 화면(모바일 모드)에서 세션이 인식되지 않습니다"
                      f"(HTTP {status if status is not None else '없음'}{(' ' + err) if err else ''}).")
                print("           웹 조종판의 [🔑 로그인](또는 scripts\run_login.bat)으로 다시 로그인해 주세요.")
                print("           로그인 자체는 확인됐습니다 — 신청 단계에서 세션을 다시 확인합니다.")
            print("       이제 run.bat 을 실행하면 웹 조종판에서 미리보기·신청을 할 수 있습니다.")
            return 0

        print()
        print("=" * 68)
        print(f" 1) 열린 브라우저 창은 [{where}] 입니다. (로그인 전용 창)")
        print("    카카오 로그인 화면이 자동으로 뜹니다. 카카오톡 QR / 아이디 로그인 모두 가능합니다.")
        print(" 2) 로그인을 마치면 자동으로 감지됩니다. (2초마다 확인, 최대 3분)")
        print("    기다리지 않으려면 이 검은 창에서 Enter 를 누르세요.")
        print(" 3) 창이 저절로 닫히고 [완료] 로그인 세션이 감지·저장되었습니다! 가 나오면 끝입니다.")
        print("=" * 68)
        login_id = (login_id or "").strip()
        if login_id:
            print(f"  로그인 아이디 '{login_id}' 를 아이디 칸에 미리 채우고, 커서를 비밀번호 칸으로 옮깁니다.")
            print("  → 마우스 없이 비밀번호만 치고 Enter 를 누르면 됩니다.")
        print(f"  로그인 주소: {login_url}")
        print()
        try:
            page.goto(login_url, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            print(f"[경고] 로그인 페이지를 여는 중 지연이 있었습니다({type(exc).__name__}). 창을 직접 확인해 주세요.")
        try:
            page.bring_to_front()     # 새 크롬 창을 앞으로 — 주소창이 아니라 웹 화면이 키보드를 받게
        except Exception:
            pass

        # 아이디 미리 채우기 — 실패해도 아래 로그인 대기 흐름은 그대로 이어집니다.
        _fill_login_id(page, login_id)

        # 수동 로그인은 QR 등으로 어떤 계정을 사용했는지 확정할 수 없다.
        forget_session_account()
        ok, checks = _wait_for_login(page, ctx, LOGIN_WAIT_SECONDS)

        if ok:
            print("\r" + " " * 70 + "\r", end="")
            try:
                page.wait_for_timeout(1500)  # 쿠키 안정화 대기
            except Exception:
                pass
            saved = ""
            try:
                ctx.storage_state(path=STATE_FILE)
                saved = str(Path(STATE_FILE).resolve())
            except Exception as exc:
                saved = f"저장 실패({type(exc).__name__})"
            cookies = []
            try:
                cookies = ctx.cookies()
            except Exception:
                pass
            summary = _cookie_summary(cookies)
            ctx.close()
            print("[완료] 로그인 세션이 감지·저장되었습니다!")
            print(f"  - 프로필 폴더: {Path(PROFILE_DIR).resolve()}")
            print(f"  - 세션 백업: {saved}")
            print(f"  - 확인 횟수: {checks}회")
            print(f"  - 쿠키 도메인: {', '.join(f'{d}({n})' for d, n in sorted(summary.items())) or '없음'}")
            if mode == "desktop":
                # 데스크톱에서 만든 세션이 실제 신청용 모바일 화면에서도 통하는지 바로 확인
                status, err, _note = _verify_mobile_session(p)
                if status == 200:
                    print("  - [검증] 신청 화면(모바일 모드)에서도 세션 유지 확인 (HISTORY_API 200)")
                elif status == "launch_error":
                    print(f"  - [안내] 신청 화면 검증은 건너뜀(창 실행 실패: {err}). 실제 신청(웹 조종판 [자동 신청 시작])에서 확인됩니다.")
                else:
                    print(f"  - [경고] 신청 화면(모바일 모드)에서 세션이 인식되지 않습니다"
                          f"(HTTP {status if status is not None else '없음'}{(' ' + err) if err else ''}).")
                    print("           로그인 자체는 확인됐습니다 — 신청 단계에서 세션을 다시 확인합니다.")
                    print("           계속 401 이면 모바일 화면에서 직접 로그인해 보세요: python main.py --login-mobile")
            print("  이제 run.bat 을 실행해 웹 조종판에서 진행하세요.")
            return 0

        # ---- 실패 진단 ----
        status, err = _login_probe(ctx)
        try:
            current_url = page.url
        except Exception:
            current_url = "(알 수 없음)"
        try:
            cookies = ctx.cookies()
        except Exception:
            cookies = []
        summary = _cookie_summary(cookies)
        ctx.close()

        print("\r" + " " * 70 + "\r", end="")
        print("[확인 필요] 로그인이 확인되지 않았습니다.")
        print(f"  - HISTORY_API 응답: HTTP {status if status is not None else '없음'}"
              f"{(' ' + err) if err else ''}")
        print(f"  - 현재 브라우저 주소: {current_url}")
        print(f"  - 저장된 쿠키: {', '.join(f'{d}({n})' for d, n in sorted(summary.items())) or '없음'}")
        print(f"    (핵심: gift.kakao.com {_domain_count(summary, 'gift.kakao.com')}개 / "
              f"kakao.com {_domain_count(summary, 'kakao.com')}개 / "
              f"shopping-userauth-web.kakao.com {_domain_count(summary, 'shopping-userauth-web.kakao.com')}개)")
        print("  - gift 세션은 로그인 후 gift.kakao.com/a/v1/web/login 를 거쳐야 만들어집니다.")
        print("    계정 로그인만 하고 그 화면에 머물렀다면 세션이 만들어지지 않습니다.")
        print("    위 주소가 accounts.kakao.com 이면 로그인이 끝나지 않은 상태입니다.")
        print("    웹 조종판의 [🔑 로그인](또는 scripts\run_login.bat)으로 로그인을 끝까지 마쳐 주세요.")
        return 1


# ---- 신청 화면 조작 헬퍼 ---------------------------------------------------
def _visible(loc) -> bool:
    try:
        return loc.count() > 0 and loc.first.is_visible()
    except Exception:
        return False


def _click_first(page, patterns, scope=None, timeout: int = 3000) -> str | None:
    """보이는 버튼/링크 중 패턴에 맞는 첫 요소를 클릭. 성공 시 사용한 텍스트 반환."""
    root = scope or page
    for pat in patterns:
        rx = re.compile(pat)
        for loc in (
            root.get_by_role("button", name=rx),
            root.locator("a", has_text=rx),
            root.locator("button", has_text=rx),
            root.locator("[role=button]", has_text=rx),
        ):
            try:
                if loc.count() == 0:
                    continue
                item = loc.first
                if not item.is_visible():
                    continue
                item.click(timeout=timeout)
                return pat
            except Exception:
                continue
    return None


def _session_get(page, url: str, referer: str):
    headers = {"User-Agent": MOBILE_UA, "Accept": "application/json, text/plain, */*"}
    if referer:
        headers["Referer"] = referer
    return page.context.request.get(url, headers=headers, timeout=20000)


def _json_get(page, url: str, referer: str = "") -> tuple:
    """브라우저 세션 쿠키를 그대로 쓴 JSON GET. 반환: (data, 오류문자열). 401 은 LoginRequired."""
    try:
        resp = _session_get(page, url, referer)
    except Exception as exc:
        return None, f"{type(exc).__name__}: {str(exc)[:80]}"
    if resp.status == 401:
        raise LoginRequired()
    if resp.status != 200:
        return None, f"HTTP {resp.status}"
    try:
        return resp.json(), ""
    except Exception:
        return None, "JSON 아님"


def fetch_campaign_detail(page, cid: str) -> tuple:
    """캠페인 상세를 읽어 옵션 목록·위시 필요 여부·신청 여부를 확보한다.

    신청 페이지(pw-trial-campaign-apply)와 상세 페이지가 쓰는 것과 같은 API 다.
    반환: (detail dict 또는 None, 오류문자열)
    """
    if not cid:
        return None, "campaignId 없음"
    data, err = _json_get(page, DETAIL_API.format(cid=cid), APPLY_PAGE.format(cid=cid))
    if not isinstance(data, dict) or not data.get("campaignId"):
        return None, err or "상세 응답 형식 아님"
    return data, ""


def option_choices(detail: dict | None) -> list:
    """상세 응답의 옵션 목록 → [(id, 이름)]"""
    out = []
    for opt in (detail or {}).get("options") or []:
        oid = opt.get("id")
        if oid is not None:
            out.append((oid, opt.get("value") or ""))
    return out


def apply_url(cid: str, detail: dict | None) -> tuple:
    """신청 페이지 주소. 옵션이 있는 캠페인은 optionId 를 query 로 넘겨야 신청이 성립한다.

    (번들 chunk-2BRB6BUS: apply 페이지는 옵션을 화면에서 고르지 않고 activatedRoute.queryParams
     의 optionId 만 읽는다. 없으면 selectedOption=null → POST body 에 optionId 가 빠져 서버가 거부한다.)
    반환: (url, 옵션 이름)
    """
    opts = option_choices(detail)
    base = APPLY_PAGE.format(cid=cid)
    if opts:
        return f"{base}?optionId={opts[0][0]}", str(opts[0][1])
    return base, ""


def _wish_state(page, product_id) -> bool | None:
    """위시 담김 여부(친구 공개 기준). 판단할 수 없으면 None.

    실측 응답(2026-11-20): 담기 전 {"wished": false, "wishCount": 6069}
    → wished 가 참일 때만 visibleTo("others"|"me")가 붙는다.
    """
    if not product_id:
        return None
    data, _ = _json_get(page, WISH_STATE_API.format(pid=product_id), DETAIL_PAGE.format(cid=""))
    if not isinstance(data, dict):
        return None
    if data.get("wished") is not True:
        return False
    visible = data.get("visibleTo")
    if visible is None:
        return None  # 공개 범위를 응답에서 확인 못함 → 성공/실패 단정하지 않는다
    return visible == "others"


def _ensure_wish(page, detail: dict | None, enabled: bool = True) -> str:
    """체험단 신청 STEP 1 — 상품을 위시(선물함)에 담는다.

    신청 페이지(/apply)에는 위시 버튼이 없다. 위시는 상세 페이지에서만 담을 수 있고,
    상세 페이지는 위시하지 않은 상품의 신청 버튼을 레이어로 막는다.
    그래서 실제 사용자 순서와 같이 상세 페이지에서 담는다.
    """
    if not enabled:
        return "위시 단계 생략"
    if not detail:
        return "위시 확인 불가(상세 정보 없음)"
    if detail.get("wishable") is False:
        return "위시 대상 아님"

    cid = detail.get("campaignId") or ""
    pid = detail.get("productId")
    try:
        page.goto(DETAIL_PAGE.format(cid=cid), wait_until="domcontentloaded")
        page.wait_for_timeout(int(random.uniform(1000, 1600)))
    except Exception as exc:
        return f"위시 페이지 열기 실패({type(exc).__name__})"
    try:
        body = page.inner_text("body", timeout=4000)
    except Exception:
        body = ""

    if "위시 했어요" in body:
        return "이미 위시함"
    clicked = _click_first(page, [r"위시에\s*담기", r"위시\s*담기", r"찜하기"])
    if not clicked:
        if _wish_state(page, pid) is True:
            return "이미 위시함"
        return "위시 버튼 없음(위시 못 함)"

    page.wait_for_timeout(int(random.uniform(800, 1300)))
    _click_first(page, [r"친구\s*공개로\s*담기", r"^확인$", r"^담기$", r"^위시$"])
    page.wait_for_timeout(400)
    state = _wish_state(page, pid)
    if state is True:
        return "위시 담기 완료"
    if state is False:
        return "위시 담기 실패(서버 미반영)"
    return f"위시 담기 시도({clicked})"


# ---- 위시(선물함) 목록 읽기 · 발표 완료 위시 정리 -----------------------------
#   노션 현황표(🎁 카카오 체험단 응모 현황표)는 마감·발표가 지난 행이 주기적으로 삭제된다.
#   그래서 "노션 DB 에 없는 위시 = 이미 발표가 끝난(종료된) 품목"으로 보고, 그 품목만 위시에서 뺀다.
#   · 위시 목록: /a/v1/wish/wishes/all (2026-12-02 실측). 못 읽으면 위시 화면 DOM 으로 폴백.
#   · 삭제: DELETE /a/v1/items/{productId}/wishes/wish → 위시 상태 GET 으로 반영 확인.
#   · 안전: 노션 조회 성공 + 최소 행 수 + 미리보기 확인(토큰) + 위험 비율 재확인.
# ---------------------------------------------------------------------------

def _wish_product(entry) -> dict | None:
    """위시 응답의 한 항목 → {"productId", "title", "brand", "url"}.

    응답 모양이 개편돼도 읽히도록 product 중첩형과 평평한(flat) 형식을 모두 받는다.
    상품 ID 를 못 읽은 항목은 지울 수 없으므로 목록에서 뺀다(None).
    """
    if not isinstance(entry, dict):
        return None
    product = entry.get("product") if isinstance(entry.get("product"), dict) else entry
    raw_id = (product.get("id") if product.get("id") is not None else None) \
        or product.get("productId") or entry.get("productId")
    try:
        pid = int(raw_id)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    title = product.get("name") or product.get("productName") or product.get("giftName") \
        or product.get("title") or entry.get("productName") or entry.get("name") or ""
    if not isinstance(title, str):
        title = str(title or "")
    brand = product.get("brandName") or entry.get("brandName") or ""
    brand_obj = product.get("brand")
    if not brand and isinstance(brand_obj, dict):
        brand = brand_obj.get("name") or ""
    return {"productId": pid, "title": title.strip(), "brand": str(brand or "").strip(),
            "url": f"{BASE}/product/{pid}"}


def parse_wish_page(data) -> tuple:
    """위시 목록 응답 한 페이지 → (항목 목록, nextKey, last 여부)."""
    if not isinstance(data, dict):
        return [], None, True
    wish_list = data.get("wishList") if isinstance(data.get("wishList"), dict) else data
    contents = wish_list.get("contents")
    if contents is None:
        contents = data.get("contents")
    items = [_wish_product(row) for row in (contents or []) if isinstance(row, dict)]
    next_key = data.get("nextKey") or wish_list.get("nextKey")
    last = wish_list.get("last")
    if last is None:
        last = data.get("last")
    return [it for it in items if it], (str(next_key) if next_key else None), bool(last)


# 위시 화면 DOM 폴백 — API 주소가 바뀌었을 때 화면의 상품 링크에서 상품 ID 를 읽는다.
WISH_DOM_JS = """() => {
  const out = [], seen = new Set();
  const push = (href, text, alt) => {
    const m = String(href || "").match(/\\/(?:product|gift)\\/(\\d{5,})/);
    const pid = m ? Number(m[1]) : 0;
    if (!pid || seen.has(pid)) return;
    seen.add(pid);
    const name = String(alt || (text || "").split("\\n")[0] || "").trim();
    out.push({productId: pid, title: name, href: href || ""});
  };
  document.querySelectorAll('a[href*="/product/"], a[href*="/gift/"]').forEach(a => {
    const img = a.querySelector("img");
    push(a.getAttribute("href"), a.innerText, img ? (img.getAttribute("alt") || "") : "");
  });
  document.querySelectorAll("[data-product-id]").forEach(el => {
    push("/product/" + el.getAttribute("data-product-id"), el.innerText, "");
  });
  const empty = /위시.*(?:없습니다|없어요|비어)/.test(document.body.innerText);
  return out.length || empty ? out : null;
}"""


_last_wish_error: ContextVar[str] = ContextVar("last_wish_error", default="")
# 위시 조회 진단 기록 — 이번 실행에서 시도한 API 주소·상태·응답 본문, 대체 경로 결과를 모아 둔다.
_WISH_DIAG: ContextVar[dict | None] = ContextVar("wish_diag", default=None)
WISH_DIAG_BODY_CHARS = 200          # 로그·덤프에 남기는 응답 본문 앞부분
WISH_PAGE_BODY_CHARS = 200          # 위시 화면 본문 앞부분


def get_last_wish_error() -> str:
    """현재 실행 컨텍스트에서 마지막 위시 목록 조회가 실패한 이유."""
    return _last_wish_error.get()


def _wish_exception(exc: Exception) -> str:
    return f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"


def _diag_begin() -> dict:
    """이번 위시 조회의 진단 기록을 새로 시작한다."""
    diag = {"api": [], "dom": [], "notes": []}
    _WISH_DIAG.set(diag)
    return diag


def _diag_add(kind: str, text):
    diag = _WISH_DIAG.get()
    if isinstance(diag, dict):
        diag.setdefault(kind, []).append(text if isinstance(text, dict) else str(text))


def _excerpt(text, limit: int = WISH_DIAG_BODY_CHARS) -> str:
    """응답 본문 앞부분 — 줄바꿈·연속 공백을 한 줄로 눌러 로그에 넣는다."""
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _body_head(resp, limit: int = WISH_DIAG_BODY_CHARS) -> str:
    """응답 객체에서 본문 앞부분을 읽는다(Playwright text(), 없으면 json()). 실패하면 빈 문자열."""
    try:
        text = resp.text()
    except Exception:
        try:
            text = json.dumps(resp.json(), ensure_ascii=False)
        except Exception:
            return ""
    return _excerpt(text, limit)


# 위시 화면에서 상태를 읽는 JS — URL·제목·로그인 폼·본문 앞부분(스크린샷 없이 텍스트만).
WISH_PAGE_FACTS_JS = """() => {
  const body = (document.body && document.body.innerText) || "";
  return {
    url: location.href,
    title: document.title || "",
    loginForm: !!document.querySelector('input[type="password"], input[name="loginId"], input#loginId'),
    body: body.slice(0, %d),
  };
}""" % WISH_PAGE_BODY_CHARS


# 위시 화면 안에서 같은 API 를 다시 부르는 JS(주소는 호출할 때마다 넣는다).
WISH_PAGE_FETCH_JS = """async (url) => {
  try {
    const r = await fetch(url, {credentials: 'include', headers: {'Accept': 'application/json, text/plain, */*'}});
    let body = '';
    try { body = await r.text(); } catch (e) {}
    return {status: r.status, body: String(body).slice(0, 200000)};
  } catch (e) {
    return {error: String((e && e.message) || e)};
  }
}"""


def _wish_page_facts(page) -> dict:
    """진단에 쓰는 화면 상태 — 현재 URL·제목·로그인 폼 존재·쿠키 수·본문 앞부분."""
    facts = {"url": "", "title": "", "login_form": None, "cookies": None,
             "cookie_text": "", "body": ""}
    try:
        facts["url"] = str(getattr(page, "url", "") or "")
    except Exception:
        pass
    try:
        raw = page.evaluate(WISH_PAGE_FACTS_JS)
        if isinstance(raw, dict):
            facts["url"] = str(raw.get("url") or facts["url"])
            facts["title"] = str(raw.get("title") or "")
            facts["login_form"] = bool(raw.get("loginForm"))
            facts["body"] = _excerpt(raw.get("body"), WISH_PAGE_BODY_CHARS)
    except Exception:
        pass
    try:
        cookies = page.context.cookies()
        if isinstance(cookies, list):
            facts["cookies"] = len(cookies)
            summary = _cookie_summary(cookies)
            facts["cookie_text"] = ", ".join(f"{d}({n})" for d, n in sorted(summary.items())) or "없음"
    except Exception:
        pass
    return facts


def _wish_failure_reason(page, api_errors, dom_error: str = "") -> str:
    """실패 사유 — 로그인 상태·시도한 API 주소/상태/본문·대체 경로 결과를 한 줄에 모두 담는다."""
    facts = _wish_page_facts(page)
    cookies = facts.get("cookies")
    login = "로그인: " + (f"쿠키 {cookies}개" if isinstance(cookies, int) else "쿠키 확인 불가")
    login += f" · 현재 URL {facts.get('url') or '알 수 없음'}"
    api = " / ".join(dict.fromkeys(str(e) for e in (api_errors or []) if str(e).strip()))
    parts = [login, "API: " + (api or "시도 기록 없음")]
    if dom_error:
        parts.append("대체 경로: " + str(dom_error))
    return " · ".join(parts)


def write_wish_diag(page, reason: str, path: Path | None = None) -> Path | None:
    """실패 진단 덤프를 logs/wish_diag_YYYYMMDD-HHMMSS.txt 로 남긴다(텍스트만, 스크린샷 없음).

    사용자가 이 파일 하나만 보내면 원인을 알 수 있게 URL·제목·로그인 폼·쿠키·API 응답 본문·
    DOM 결과를 모두 담는다. 쓰기에 실패해도 위시 조회 흐름을 막지 않는다(None).
    """
    try:
        facts = _wish_page_facts(page)
        diag = _WISH_DIAG.get() or {}
        stamp = datetime.now()
        target = Path(path) if path is not None else LOG_DIR / f"wish_diag_{stamp:%Y%m%d-%H%M%S}.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        login_form = facts.get("login_form")
        lines = [
            "카카오 체험단 — 위시 목록 진단 덤프",
            version_text(),
            f"시각: {stamp:%Y-%m-%d %H:%M:%S}",
            f"사유: {reason}",
            "",
            f"현재 URL: {facts.get('url') or '알 수 없음'}",
            f"페이지 제목: {facts.get('title') or '알 수 없음'}",
            "로그인 폼: " + ("있음" if login_form else ("없음" if login_form is False else "확인 불가")),
            f"쿠키: {facts.get('cookie_text') or '확인 불가'}",
            f"페이지 본문 앞 {WISH_PAGE_BODY_CHARS}자: {facts.get('body') or '(없음)'}",
            "",
            "API 시도:",
        ]
        attempts = diag.get("api") or []
        for number, attempt in enumerate(attempts, 1):
            status = attempt.get("status")
            line = f"  {number}) {attempt.get('url') or '(주소 없음)'} → HTTP {status if status is not None else '없음'}"
            if attempt.get("note"):
                line += f" · {attempt['note']}"
            lines.append(line)
        if not attempts:
            lines.append("  (기록 없음)")
        lines.append("")
        dom = diag.get("dom") or []
        lines.append("대체 경로(위시 화면/DOM):" if dom else "대체 경로: (시도 기록 없음)")
        lines.extend(f"  - {item}" for item in dom)
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return target
    except Exception:
        return None


def _wish_list_url(cursor=None, size=None) -> str:
    """위시 목록 API 주소 — nextKey 페이지에도 size 를 붙인다(한 페이지 10개 → 50개)."""
    query = []
    if size:
        query.append(f"size={int(size)}")
    if cursor:
        query.append(f"nextKey={urllib.parse.quote(str(cursor), safe='')}")
    return f"{WISH_LIST_API}?{'&'.join(query)}" if query else WISH_LIST_API


def _wish_partial_warning(message: str) -> None:
    """상한·커서 반복처럼 '일부만 읽은' 상황은 실패로 만들지 않고 경고만 남긴다."""
    _last_wish_error.set(f"경고: {message}")
    _diag_add("notes", message)
    print(f"[위시] [경고] {message}")


def _wish_list_in_page(page, max_pages: int = WISH_LIST_MAX_PAGES) -> tuple:
    """위시 화면 안에서 같은 API 를 fetch 로 다시 부른다(쿠키가 그대로 붙는다).

    반환: (상품 목록 | None, 안내문). 401 이면 LoginRequired.
    페이지 상한·커서 반복으로 더 못 읽어도 그때까지 모인 목록을 돌려준다(안내문에 사유).
    """
    items, seen, cursor = [], set(), None
    limit = max(1, int(max_pages or 1))
    size = WISH_LIST_PAGE_SIZE
    for number in range(1, limit + 1):
        url = _wish_list_url(cursor, size)
        try:
            raw = page.evaluate(WISH_PAGE_FETCH_JS, url)
        except Exception as exc:
            return None, f"페이지 안 fetch 실패 ({_wish_exception(exc)})"
        if not isinstance(raw, dict):
            return None, "페이지 안 fetch 응답 형식이 아닙니다"
        if raw.get("error"):
            return None, f"페이지 안 fetch 오류 ({_excerpt(raw.get('error'), 120)})"
        status = raw.get("status")
        body = str(raw.get("body") or "")
        if status == 401:
            raise LoginRequired(f"위시 화면 안 fetch ({url}) HTTP 401")
        if status != 200:
            return None, f"페이지 안 fetch HTTP {status} · 본문: {_excerpt(body) or '(없음)'}"
        try:
            data = json.loads(body)
        except Exception as exc:
            return None, (f"페이지 안 fetch 본문 JSON 읽기 실패 ({_wish_exception(exc)}) "
                          f"· 본문: {_excerpt(body) or '(없음)'}")
        batch, next_cursor, last = parse_wish_page(data)
        if not isinstance(data, dict) or (not batch and not last):
            return None, f"페이지 안 fetch 응답에 위시 목록이 없습니다 · 본문: {_excerpt(body) or '(없음)'}"
        for item in batch:
            if item["productId"] in seen:
                continue
            seen.add(item["productId"])
            items.append(item)
        if last or not next_cursor:
            return items, f"페이지 안 fetch 성공 ({number}페이지 · 상품 {len(items)}개)"
        if next_cursor == cursor:
            return items, f"페이지 안 fetch nextKey 반복 ({next_cursor}) · 모인 상품 {len(items)}개로 계속"
        cursor = next_cursor
    return items, f"페이지 안 fetch 페이지 상한({limit}) · 모인 상품 {len(items)}개로 계속"


def wish_list_from_dom(page, scrolls: int = 4) -> list | None:
    """API 가 막혔을 때의 대체 경로 — 위시 화면을 열고 ① 화면 안 fetch ② DOM 순서로 읽는다.

    못 읽으면 None. 시도한 단계와 결과는 사유 문자열과 진단 덤프에 남는다.
    """
    def fail(reason):
        current_url = getattr(page, "url", "") or WISH_LIST_REFERER
        prior = get_last_wish_error()
        message = f"DOM 폴백 ({current_url}): {reason or '사유 없음'}"
        _last_wish_error.set(f"{prior + ' / ' if prior else ''}{message}")
        _diag_add("dom", message)

    try:
        page.goto(WISH_LIST_REFERER, wait_until="domcontentloaded", timeout=30000)
    except Exception as exc:
        fail(f"페이지 이동 실패 ({_wish_exception(exc)})")
        return None
    # ① 위시 화면 안에서 같은 API 재요청 — 화면이 쓰는 쿠키·헤더 그대로다.
    try:
        page_items, note = _wish_list_in_page(page)
    except LoginRequired as exc:
        fail(f"페이지 안 fetch 로그인 만료 ({exc})")
        raise
    except Exception as exc:
        page_items, note = None, f"페이지 안 fetch 실패 ({_wish_exception(exc)})"
    _diag_add("dom", f"페이지 안 fetch: {note}")
    if page_items is not None:
        return page_items
    notes = []
    try:
        page.wait_for_selector(
            'a[href*="/product/"], a[href*="/gift/"], [data-product-id], '
            'text=/위시.*(?:없습니다|없어요|비어)/', timeout=4000,
        )
    except Exception as exc:
        notes.append(f"렌더링 대기 ({_wish_exception(exc)})")
    for _ in range(max(0, int(scrolls or 0))):
        try:
            page.mouse.wheel(0, 1200)
            page.wait_for_timeout(400)
        except Exception as exc:
            notes.append(f"스크롤 ({_wish_exception(exc)})")
            break
    try:
        raw = page.evaluate(WISH_DOM_JS)
    except Exception as exc:
        fail(" / ".join([*notes, f"상품 링크 읽기 실패 ({_wish_exception(exc)})"]))
        return None
    if not isinstance(raw, list):
        fail(" / ".join([*notes, "상품 링크나 빈 위시 안내를 확인하지 못했습니다"]))
        return None
    items = [_wish_product(row) for row in raw if isinstance(row, dict)]
    items = [it for it in items if it]
    _diag_add("dom", f"DOM: 상품 링크 {len(raw)}개 → 상품 {len(items)}개"
              + (f" · {', '.join(notes)}" if notes else ""))
    return items


def _request_wish_page(page, url: str) -> tuple:
    """반환: (목록 응답, HTTP 상태, 오류 설명, 재시도 가능 여부, 목록 형식 오류 여부, 응답 본문 앞부분)."""
    try:
        resp = _session_get(page, url, WISH_LIST_REFERER)
    except Exception as exc:
        detail = _wish_exception(exc)
        transient = isinstance(exc, (ConnectionError, TimeoutError)) or bool(re.search(
            r"timeout|timed out|ECONN|EAI_AGAIN|ETIMEDOUT|EPIPE|socket hang up|network error|ERR_(?:NETWORK|CONNECTION|TIMED_OUT)",
            detail, re.IGNORECASE,
        ))
        _diag_add("api", {"url": url, "status": None, "note": detail})
        return None, None, detail, transient, False, ""
    status = resp.status
    body_head = _body_head(resp)
    if status == 401:
        _diag_add("api", {"url": url, "status": status, "note": f"로그인 필요 · 본문: {body_head or '(없음)'}"})
        raise LoginRequired()
    try:
        data = resp.json()
    except Exception as exc:
        note = f"JSON 읽기 실패 ({_wish_exception(exc)})"
        _diag_add("api", {"url": url, "status": status, "note": f"{note} · 본문: {body_head or '(없음)'}"})
        return None, status, f"{note} · 본문: {body_head or '(없음)'}", 500 <= status < 600, False, body_head

    body = data if isinstance(data, dict) else {}
    error = body.get("error")
    code = error.get("errorCode") if isinstance(error, dict) else None
    if code is None:
        code = body.get("errorCode")
    if status != 200:
        _diag_add("api", {"url": url, "status": status,
                         "note": (f"errorCode={code}" if code is not None else "") + f" · 본문: {body_head or '(없음)'}"})
        return None, status, f"errorCode={code}" if code is not None else "", 500 <= status < 600, False, body_head
    nested = body.get("wishList")
    contents = nested.get("contents") if isinstance(nested, dict) else None
    if isinstance(contents, list) or (contents is None and isinstance(body.get("contents"), list)):
        _diag_add("api", {"url": url, "status": status,
                         "note": f"정상 · 상품 {len(contents if isinstance(contents, list) else body.get('contents') or [])}개"})
        return data, status, "", False, False, body_head
    reason = "wishList/contents 목록 형식 오류"
    if code is not None:
        reason += f" (errorCode={code})"
    _diag_add("api", {"url": url, "status": status, "note": f"{reason} · 본문: {body_head or '(없음)'}"})
    return None, status, reason, False, True, body_head


def _wish_fail_and_dump(page, api_errors, dom_error: str = "") -> None:
    """실패 사유를 (비지 않게) 정하고 진단 덤프를 남긴다 — 사유 문자열은 호출부가 읽는다."""
    reason = _wish_failure_reason(page, api_errors, dom_error)
    path = write_wish_diag(page, reason)
    if path is not None:
        reason += f" · 진단 파일: {path}"
    _last_wish_error.set(reason or "원인을 확인하지 못했습니다(사유 없음)")


def fetch_wish_list(page, max_pages: int = WISH_LIST_MAX_PAGES) -> list | None:
    """위시 전체를 읽는다. 첫 페이지 실패 시 대체 경로(fetch·DOM), 중간 실패 시 None, 401 시 LoginRequired.

    어떤 실패 경로에서도 사유가 비지 않는다 — 로그인 상태·API 주소/HTTP 상태/응답 본문·대체 경로 결과를
    모두 담고, logs/wish_diag_*.txt 에 같은 내용의 텍스트 덤프를 남긴다.
    페이지 상한·nextKey 반복으로 끝까지 읽지 못하면 실패로 보지 않고 그때까지 모은 목록을 돌려주되
    경고를 남긴다(위시 삭제는 목록에 있는 것만 지우므로 일부만 읽은 쪽이 안전하다).
    """
    _last_wish_error.set("")
    _diag_begin()
    items, seen_products, seen_cursors = [], set(), set()
    cursor = None
    limit = max(1, int(max_pages or 1))
    with_size = True
    location = ""
    for number in range(1, limit + 1):
        url = _wish_list_url(cursor, WISH_LIST_PAGE_SIZE if with_size else None)
        errors = []
        retries = 0
        while True:
            location = f"API {number}페이지 {url}"
            try:
                data, status, detail, transient, invalid_body, _body = _request_wish_page(page, url)
            except LoginRequired as exc:
                _wish_fail_and_dump(page, [f"{location} (HTTP 401)"])
                raise LoginRequired(get_last_wish_error() or f"{location} (HTTP 401)") from exc
            if status is not None:
                location += f" (HTTP {status})"
            if data is not None:
                break
            entry = f"{location}: {detail}" if detail else location
            errors.append(entry)
            if transient and retries < 2:
                retries += 1
                time.sleep(0.2 * retries)
                continue
            if with_size and (status == 400 or invalid_body):
                # size 파라미터를 거부하는 응답이면 이 페이지부터 size 없이 다시 부른다.
                with_size = False
                url = _wish_list_url(cursor, None)
                continue
            if number == 1:
                _last_wish_error.set(" / ".join(dict.fromkeys(errors)))
                try:
                    result = wish_list_from_dom(page)
                except LoginRequired as exc:
                    _wish_fail_and_dump(page, errors, get_last_wish_error())
                    raise LoginRequired(get_last_wish_error() or str(exc)) from exc
                if result is not None:
                    _last_wish_error.set("")
                    return result
                _wish_fail_and_dump(page, errors, get_last_wish_error())
                return None
            _wish_fail_and_dump(page, errors)
            return None

        batch, cursor, last = parse_wish_page(data)
        for item in batch:
            pid = item["productId"]
            if pid not in seen_products:
                seen_products.add(pid)
                items.append(item)
        if last or not cursor:
            return items
        if cursor in seen_cursors:
            _wish_partial_warning(f"{location}: nextKey 반복 ({cursor}) — 모인 위시 {len(items)}개로 계속합니다")
            return items
        seen_cursors.add(cursor)

    _wish_partial_warning(f"{location}: nextKey가 남았지만 페이지 상한({limit})에 닿았습니다 — "
                          f"모인 위시 {len(items)}개로 계속합니다")
    return items


def wish_remove(page, product_id) -> dict:
    """위시에서 상품 하나를 뺀다(DELETE). 성공 후 위시 상태 GET 으로 반영을 확인한다.

    반환: {"ok": bool, "status": int|None, "verified": bool|None, "url": str, "error": str}
    · verified=True  서버가 '위시 아님'으로 응답
    · verified=None  삭제는 2xx 였지만 반영을 확인하지 못함(성공으로 단정하지 않되 실패도 아님)
    """
    try:
        pid = int(product_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "상품 ID 가 올바르지 않습니다."}
    headers = {"User-Agent": MOBILE_UA, "Accept": "application/json, text/plain, */*",
               "Referer": WISH_LIST_REFERER}
    last_error = ""
    for tpl in WISH_DELETE_APIS:
        url = tpl.format(pid=pid)
        try:
            resp = page.context.request.delete(url, headers=headers, timeout=20000)
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {str(exc)[:60]}"
            continue
        status = getattr(resp, "status", None)
        if status == 401:
            raise LoginRequired()
        if status in (200, 201, 202, 204):
            state = _wish_state(page, pid)
            if state is False:
                return {"ok": True, "status": status, "verified": True, "url": url}
            if state is None:
                return {"ok": True, "status": status, "verified": None, "url": url}
            last_error = "서버가 아직 위시로 응답(삭제 미반영)"
            continue
        last_error = f"HTTP {status}"
        if status in (404, 405):
            continue             # 주소 후보를 바꿔 다시 시도
    return {"ok": False, "status": None, "verified": None, "error": last_error or "삭제 실패"}


def _norm_wish_text(text) -> str:
    """상품명 비교용 정규화 — 대소문자·공백·기호·[브랜드] 제거."""
    text = str(text or "").lower()
    text = re.sub(r"\[[^\]]*\]", " ", text)
    return re.sub(r"[^0-9a-z가-힣]", "", text)


def _wish_title_match(a: str, b: str) -> bool:
    """정규화된 두 상품명이 한쪽을 포함하는지(짧은 쪽 4자 이상일 때만)."""
    if not a or not b:
        return False
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 4 and short in long_


def wish_plan_token(candidates) -> str:
    """미리보기 목록의 지문 — 확정 시 목록이 그대로인지 비교하는 데 쓴다."""
    ids = sorted(str(c.get("productId")) for c in (candidates or []) if c.get("productId") is not None)
    return hashlib.sha1(("|".join(ids)).encode("utf-8")).hexdigest()[:16]


def wish_cleanup_plan(wish_items, notion_rows, live_items=None,
                      min_notion_rows: int = WISH_MIN_NOTION_ROWS) -> dict:
    """위시 목록 − 노션 DB 차집합 → 삭제 후보.

    동작
      · 위시 상품이 노션 DB 행(캠페인 링크·상품명)에 있으면 보존
      · 지금 모집 중인 체험단(카카오 목록)에 있으면 보존 — 노션에 아직 안 적힌 신규 상품을 지우지 않는다
      · 둘 다 아니면 삭제 후보(이미 마감·발표가 끝나 노션에서 지워진 품목)
    안전장치
      · 노션 조회 실패(None) → 진행하지 않음
      · 노션 행 < min_notion_rows → 진행하지 않음(0건·소수건일 때 전량 삭제 방지)
      · 노션 행에서 캠페인 링크를 하나도 못 읽음 → 진행하지 않음(대조 불가)
    """
    if notion_rows is None:
        return {"ok": False, "error": "노션 DB 를 읽지 못했습니다(토큰·DB ID·연결 권한 확인). "
                                     "지우지 않고 멈췄습니다."}
    rows = [r for r in (notion_rows or []) if isinstance(r, dict)]
    min_rows = max(1, int(min_notion_rows or 1))
    if len(rows) < min_rows:
        return {"ok": False, "error": f"노션 DB 행이 {len(rows)}건뿐입니다(안전 기준 {min_rows}건). "
                                     "일시적인 조회 문제일 수 있어 지우지 않고 멈췄습니다."}
    notion_cids = {(r.get("campaignId") or "").strip() for r in rows}
    notion_cids.discard("")
    if not notion_cids:
        return {"ok": False, "error": "노션 행에서 캠페인 링크를 하나도 읽지 못했습니다. "
                                     "대조할 수 없어 지우지 않고 멈췄습니다."}
    notion_titles = [t for t in (_norm_wish_text(r.get("title")) for r in rows) if len(t) >= 4]
    live = [i for i in (live_items or []) if isinstance(i, dict)]
    live_by_pid = {}
    for item in live:
        try:
            live_by_pid[int(item.get("productId"))] = (item.get("campaignId") or "").strip()
        except (TypeError, ValueError):
            continue
    live_titles = [t for t in (_norm_wish_text(item.get("campaignTitle") or item.get("title"))
                               for item in live) if len(t) >= 4]

    items, seen = [], set()
    for raw in wish_items or []:
        item = _wish_product(raw) if isinstance(raw, dict) else None
        if not item:
            continue
        if item["productId"] in seen:
            continue
        seen.add(item["productId"])
        items.append(item)

    candidates, kept, skipped = [], [], []
    for item in items:
        pid, title = item["productId"], _norm_wish_text(item.get("title"))
        cid = live_by_pid.get(pid) or ""
        if cid and cid in notion_cids:
            kept.append({**item, "reason": "노션 DB에 있음"})
            continue
        if title and any(_wish_title_match(title, nt) for nt in notion_titles):
            kept.append({**item, "reason": "노션 DB에 있음(상품명 일치)"})
            continue
        if cid:
            kept.append({**item, "reason": "모집 중(노션에 아직 없음)"})
            continue
        if title and any(_wish_title_match(title, lt) for lt in live_titles):
            kept.append({**item, "reason": "모집 중(노션에 아직 없음)"})
            continue
        if not title:
            skipped.append({**item, "reason": "상품명을 읽지 못해 보류"})
            continue
        candidates.append({**item, "reason": "노션에 없음(마감·발표 완료 추정)"})

    total = len(items)
    risk = bool(len(candidates) >= WISH_RISK_MIN_COUNT and total and
                len(candidates) > total * WISH_RISK_SHARE)
    summary = (f"위시 {total}개 · 노션 {len(rows)}행 · 삭제 후보 {len(candidates)}개"
               f" / 보존 {len(kept)}개 · 확인 불가 {len(skipped)}개")
    if not live:
        summary += " · ⚠️ 모집 중 목록 0건(네트워크 확인)"
    if risk:
        summary += f" · ⚠️ 전체의 {round(len(candidates) * 100 / total)}% 라 한 번 더 확인이 필요합니다"
    return {"ok": True, "wish_count": total, "notion_rows": len(rows), "live_count": len(live),
            "candidates": candidates, "candidate_count": len(candidates),
            "kept": kept, "skipped": skipped,
            "token": wish_plan_token(candidates), "risk": risk, "summary": summary}


def _ensure_default_address(page) -> str:
    """배송지는 사이트가 계정 기본 배송지로 자동 채운다.

    이미 채워져 있으면 아무 것도 건드리지 않는다. '배송지 변경하기'를 눌러 레이어를 열면
    신청 버튼이 가려져 오히려 실패한다. 비어 있을 때만 '배송지 선택하기'로 기본 배송지를 고른다.
    """
    try:
        body = page.inner_text("body", timeout=3000)
    except Exception:
        body = ""
    if "배송지" not in body:
        return "배송지 영역 없음(무시)"

    need_select = "입력된 배송지 정보가 없어요" in body or "배송지 선택하기" in body
    if not need_select:
        return "기본 배송지 자동 선택됨"

    clicked = _click_first(page, [r"배송지\s*선택하기", r"배송지\s*선택", r"주소\s*선택"])
    if not clicked:
        return "배송지 비어 있음(선택 버튼 못 찾음)"
    page.wait_for_timeout(800)

    picked = _click_first(page, [r"기본\s*배송지", r"^선택$", r"^배송지$"])
    if not picked:
        # 라디오 버튼 첫 항목이라도 선택
        try:
            radio = page.locator("input[type=radio]").first
            if radio.count() > 0:
                radio.check(force=True)
                picked = "라디오 첫 항목"
        except Exception:
            pass
    _click_first(page, [r"^확인$", r"^저장$", r"^적용$"])
    page.wait_for_timeout(500)
    return f"배송지 선택: {picked or '실패'}"


def apply_failure_hint(text: str) -> str:
    """신청 실패 화면에서 원인을 사람이 읽을 수 있는 문장으로 바꾼다."""
    if not text:
        return ""
    if APPLY_DENIED_TEXT in text:
        return "화면 팝업: 체험단에 응모하지 못했어요 / 고객센터로 문의(서버가 신청을 거부)"
    if "배송지 정보를 입력해주세요" in text:
        return "화면 팝업: 배송지 정보를 입력해주세요"
    if "옵션" in text and "optionId" in text:
        return "화면 오류: 옵션(optionId) 누락"
    return ""


def _check_agreements(page) -> int:
    """필수 동의 체크박스가 있으면 체크."""
    count = 0
    try:
        boxes = page.locator("input[type=checkbox]")
        for i in range(min(boxes.count(), 10)):
            box = boxes.nth(i)
            try:
                if box.is_visible() and not box.is_checked():
                    box.check(force=True)
                    count += 1
            except Exception:
                continue
    except Exception:
        pass
    return count


def _dump_failure(page, cid: str, tag: str = "fail"):
    LOG_DIR.mkdir(exist_ok=True)
    try:
        html = page.content()
        path = LOG_DIR / f"{tag}_{cid}_{datetime.now():%Y%m%d_%H%M%S}.html"
        path.write_text(html, encoding="utf-8")
        return path
    except Exception:
        return None


def apply_one(page, campaign: dict, skip_wishlist: bool = False,
              pre_submit_delay: tuple[float, float] = (0.0, 0.0)) -> dict:
    """캠페인 1건 신청. 결과 dict 반환(status: 성공/스킵/실패/불확실).

    pre_submit_delay: [신청 완료하기]를 누르기 **직전**에 기다릴 (최소, 최대) 초.
    사람이 신청서를 확인하고 누르는 것처럼 보이게 하고, 연속 클릭 신호를 줄인다.
    """
    cid = campaign.get("campaignId") or ""
    result = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "campaignId": cid,
        "title": campaign.get("campaignTitle", ""),
        "brand": (campaign.get("brand") or {}).get("name", ""),
        "category": category_label(campaign),
        "applicationCount": campaign.get("applicationCount") or 0,
        "recruitmentCount": campaign.get("recruitmentCount") or 0,
        "remainingDays": campaign.get("remainingDays"),
        "option": "",
        "skip_wishlist": bool(skip_wishlist),
        "status": "실패",
        "reason": "",
    }

    api_calls = []

    def on_response(resp):
        try:
            if APPLY_API_PATH in resp.url and resp.request.method == "POST":
                body = None
                try:
                    body = resp.json()
                except Exception:
                    try:
                        body = resp.text()[:300]
                    except Exception:
                        body = None
                payload = None
                try:
                    payload = resp.request.post_data_json
                except Exception:
                    pass
                api_calls.append({"status": resp.status, "body": body, "payload": payload})
        except Exception:
            pass

    page.on("response", on_response)
    try:
        # 0) 상세 정보: 신청 페이지가 쓰는 것과 같은 API 로 옵션·위시·신청 여부를 먼저 확인한다.
        detail, detail_err = fetch_campaign_detail(page, cid)
        if detail:
            if detail.get("applied") is True:
                result.update(status="스킵", reason="이미 신청한 체험단")
                return result
            if detail.get("campaignStatus") not in (None, "IN_PROGRESS"):
                result.update(status="스킵", reason=f"모집 중 아님({detail.get('campaignStatus')})")
                return result

        # 1) STEP 1: 위시 담기 — 신청 페이지에는 버튼이 없어 상세 페이지에서 해야 한다.
        wish = _ensure_wish(page, detail, enabled=not skip_wishlist)

        # 2) 신청 페이지: 옵션이 있는 캠페인은 optionId 를 query 로 넘겨야 신청이 성립한다.
        url, opt_name = apply_url(cid, detail)
        result["option"] = opt_name or ""
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(int(random.uniform(1200, 2000)))

        try:
            body_text = page.inner_text("body", timeout=4000)
        except Exception:
            body_text = ""

        # 로그인이 플렸거나 세션이 만료된 경우
        if "accounts.kakao.com" in page.url or "/login" in page.url \
                or "giftbox-redirect" in page.url or "/unsup/" in page.url \
                or "카카오계정으로 로그인" in body_text or "로그인이 필요" in body_text \
                or "선물함 로그인 안내" in body_text or "카카오 계정으로 로그인하기" in body_text:
            raise LoginRequired()
        if "pc-restricted" in page.url:
            result.update(status="실패", reason="PC 제한 화면으로 이동(모바일 UA 확인 필요)")
            return result

        if "이미 신청" in body_text:
            result.update(status="스킵", reason="이미 신청한 체험단")
            return result
        if "모집이 마감" in body_text or "모집 마감" in body_text:
            result.update(status="스킵", reason="모집 마감")
            return result

        addr = _ensure_default_address(page)
        agree = _check_agreements(page)
        option_note = f"옵션:{opt_name[:18]}" if opt_name else "옵션 없음"
        if detail is None:
            option_note += f"(상세 조회 실패: {detail_err or '알 수 없음'})"

        # 최종 제출 직전 잠깐 대기 (신청 후가 아니라 누르기 전에 쉬어 간다)
        dmin, dmax = pre_submit_delay or (0.0, 0.0)
        if dmax > 0:
            wait_s = random.uniform(dmin, dmax)
            print(f"[제출 전 {wait_s:.1f}s 대기] ", end="", flush=True)
            time.sleep(wait_s)

        clicked = _click_first(page, [
            r"신청\s*완료하기", r"체험단\s*신청하기", r"신청\s*완료", r"신청하기", r"^신청$",
        ])
        if not clicked:
            path = _dump_failure(page, cid)
            result.update(status="실패", reason=f"신청 버튼을 찾지 못함(화면 저장: {path})")
            return result

        page.wait_for_timeout(900)

        # 확인 모달 처리
        modal = None
        for sel in ("[role=dialog]", "div[class*=modal]", "div[class*=Modal]", "div[class*=dialog]"):
            loc = page.locator(sel)
            if _visible(loc):
                modal = loc.first
                break
        if modal is not None:
            _click_first(page, [r"^확인$", r"^동의하고 신청$", r"^신청$", r"^예$", r"^네$"], scope=modal)

        # 결과 확인: 신청 완료 페이지 이동 / 성공 응답 / 완료 문구
        deadline = time.time() + 12
        success = False
        while time.time() < deadline:
            if "/applied/" in page.url:
                success = True
                break
            if api_calls and api_calls[-1].get("status") in (200, 201):
                success = True
                break
            if api_calls and api_calls[-1].get("status") not in (200, 201) and api_calls[-1].get("status"):
                break
            page.wait_for_timeout(500)

        if not success:
            try:
                tail = page.inner_text("body", timeout=2500)
            except Exception:
                tail = ""
            if re.search(r"신청\s*(이)?\s*완료", tail) and APPLY_DENIED_TEXT not in tail:
                success = True
            elif "이미 신청" in tail:
                result.update(status="스킵", reason="이미 신청한 체험단")
                return result
        else:
            tail = ""

        if api_calls:
            last = api_calls[-1]
            (LOG_DIR).mkdir(exist_ok=True)
            try:
                (LOG_DIR / "last_apply_request.json").write_text(
                    json.dumps(api_calls[-3:], ensure_ascii=False, indent=1), encoding="utf-8"
                )
            except Exception:
                pass
            if success:
                result.update(status="성공",
                              reason=f"POST {last['status']} / 배송지:{addr} / {wish} / 동의{agree}건 / {option_note}")
            else:
                body = last.get("body")
                server_msg = ""
                if isinstance(body, dict):
                    server_msg = str(body.get("errorMessage") or body.get("message") or "")[:60]
                    if body.get("errorCode") is not None:
                        server_msg += f"(code {body.get('errorCode')})"
                hint = apply_failure_hint(tail) or "서버 응답에 표준 에러 봉투 없음(500·게이트웨이·차단 응답)"
                result.update(status="실패",
                              reason=f"신청 응답 {last['status']} {server_msg or str(body)[:80]} / {hint} / {option_note}")
            return result

        if success:
            result.update(status="성공",
                          reason=f"신청 완료 화면 확인 / 배송지:{addr} / {wish} / 동의{agree}건 / {option_note}")
        else:
            path = _dump_failure(page, cid)
            result.update(status="불확실", reason=f"결과 확인 실패(화면 저장: {path})")
        return result

    except LoginRequired:
        raise
    except Exception as exc:
        path = _dump_failure(page, cid)
        result.update(status="실패", reason=f"{type(exc).__name__}: {str(exc)[:100]}")
        return result
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass


def _print_step_summary(summary: str, summaries: list[str] | None):
    if summaries is None:
        print(summary)
    else:
        summaries.append(summary)


def run_wish_cleanup_step(page, args, *, summaries: list[str] | None = None) -> dict:
    deleted = failed = skipped = 0
    try:
        cfg = getattr(args, "notion_cfg", None) or load_notion_config()
        if not cfg:
            print("[위시] 노션 설정이 없어 위시리스트 해제를 건너뜁니다(대조할 DB 필요).")
            return {"ok": True, "deleted": 0, "failed": 0, "skipped": 0}
        rows = notion_rows(cfg)
        if rows is None or len(rows) < WISH_MIN_NOTION_ROWS:
            print(f"[위시] {wish_cleanup_plan([], rows)['error']}")
            return {"ok": True, "deleted": 0, "failed": 0, "skipped": 0}
        items = fetch_wish_list(page)
        if items is None:
            reason = get_last_wish_error() or "원인을 확인하지 못했습니다(사유 없음)"
            print("[위시] 위시 목록을 읽지 못했습니다. 지우지 않고 멈췄습니다.")
            print(f"  사유: {reason}")
            if "진단 파일:" in reason:
                print("  → 위 진단 파일(logs/wish_diag_*.txt) 하나만 보내 주시면 원인을 확인할 수 있습니다.")
            return {"ok": False, "deleted": 0, "failed": 0, "skipped": 0}
        live = getattr(args, "live_items", None)
        if live is None:
            live = collect_campaigns(10)
        plan = wish_cleanup_plan(items, rows, live)
        if not plan["ok"]:
            print(f"[위시] {plan['error']}")
            return {"ok": True, "deleted": 0, "failed": 0, "skipped": 0}
        candidates = plan["candidates"]
        n = len(candidates)
        if plan["risk"]:
            share = round(100 * n / plan["wish_count"])
            skipped = n
            print(f"[위시] 삭제 후보가 전체의 {share}%입니다 — 안전을 위해 자동 삭제를 멈췄습니다. "
                  "수동 [🧹 발표 완료 위시 정리]로 확인해 주세요.")
        elif not candidates:
            print("[위시] 지울 품목이 없습니다 — 위시와 노션이 이미 맞습니다.")
        elif not live:
            skipped = n
            print("[위시] 모집 중 목록을 확인하지 못해 자동 삭제를 멈췄습니다.")
        else:
            skipped = n
            streak_fail = 0
            for idx, candidate in enumerate(candidates, 1):
                if stop_requested():
                    print("[위시] 중단 요청 — 남은 품목은 그대로 두었습니다.")
                    break
                res = wish_remove(page, candidate["productId"])
                skipped -= 1
                if res.get("ok"):
                    # verified=None 은 '삭제 요청 2xx, 반영 확인 불가' — 성공으로 세되 사유를 남긴다.
                    deleted += 1
                    streak_fail = 0
                    message = "위시에서 지웠습니다." if res.get("verified") is not False else "삭제 요청 성공(서버 반영은 확인 못함)."
                else:
                    failed += 1
                    streak_fail += 1
                    reason = res.get("error") or "삭제 실패"
                    message = f"실패: {reason}"
                print(f"  ({idx}/{n}) {candidate.get('title') or ''} … → {message}")
                if streak_fail >= 3 and skipped:
                    print("[위시] 연속 3건 실패 — 남은 품목은 두고 멈췄습니다.")
                    break
                if skipped and not stop_requested():
                    time.sleep(random.uniform(0.6, 1.1))
        return {"ok": failed == 0, "deleted": deleted, "failed": failed, "skipped": skipped}
    finally:
        _print_step_summary(f"[위시] 정리 끝 — 삭제 {deleted}건 / 실패 {failed}건 / 건너뜀 {skipped}건",
                            summaries)


def fetch_apply_history(page, status=None, max_pages: int = 30) -> tuple:
    rows = []
    for number in range(max_pages):
        params = {"page": number, "size": 50}
        if status is not None:
            params["status"] = status
        url = f"{HISTORY_API}?{urllib.parse.urlencode(params)}"
        data, error = _json_get(page, url, referer=APPLY_HISTORY_REFERER)
        batch = data.get("contents") if isinstance(data, dict) else None
        if not isinstance(batch, list) or any(not isinstance(row, dict) for row in batch):
            return None, error or f"신청 이력 응답 형식을 읽을 수 없습니다(페이지 {number})."
        rows.extend(batch)
        if data.get("isLast") or not batch:
            return rows, ""
        if number + 1 < max_pages:
            time.sleep(random.uniform(0.3, 0.6))
    return None, f"페이지 상한({max_pages})까지 신청 이력의 끝을 확인하지 못했습니다."


def classify_apply_status(row: dict) -> tuple[str, str]:
    status = row.get("applyStatus")
    campaign = row.get("campaignStatus")
    if not status:
        return "unknown", "확인 불가"
    if status == "WIN" and campaign in ("SHIPPING", "REVIEW_WRITING", "COMPLETED"):
        return "win", "당첨"
    if status == "LOSE":
        return "lose", "미당첨"
    if campaign == "IN_PROGRESS":
        return "pending", "응모 진행중"
    if campaign == "SELECTION":
        return "selecting", "당첨자 선정중"
    return "closed", "진행 종료"


_WINNER_STATE_LOCK = threading.Lock()


def _load_winner_state(path: Path, *, warn: bool = False) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        # 손상된 기록 파일 때문에 당첨 확인 전체를 막지 않는다.
        if warn:
            print("[경고] 당첨 기록 파일(kakao_winners.json)을 읽지 못해 새로 시작합니다.")
        return {}
    winners = state.get("winners") if isinstance(state, dict) else None
    if not isinstance(winners, dict):
        if warn:
            print("[경고] 당첨 기록 파일(kakao_winners.json)의 winners 항목이 올바르지 않아 새로 시작합니다.")
        return {}
    return winners


def _save_winner_state(path: Path, winners: dict):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as out:
            temp_path = Path(out.name)
            json.dump({"winners": winners}, out, ensure_ascii=False, indent=2)
            out.write("\n")
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def set_winner_review(history_id, done, path: str | None = None) -> dict:
    """당첨 기록 한 건에 후기 작성 여부를 저장한다."""
    target = Path(path or WINNER_STATE_FILE)
    history_id = str(history_id)
    try:
        with _WINNER_STATE_LOCK:
            winners = _load_winner_state(target)
            record = winners.get(history_id)
            if not isinstance(record, dict):
                return {"ok": False, "error": "당첨 기록에서 그 항목을 찾지 못했습니다."}
            record["review_done"] = bool(done)
            record["review_done_at"] = (datetime.now(timezone(timedelta(hours=9))).isoformat(timespec="seconds")
                                        if done else "")
            _save_winner_state(target, winners)
    except OSError:
        return {"ok": False, "error": "당첨 기록을 저장하지 못했습니다."}
    return {"ok": True, "history_id": history_id, "review_done": record["review_done"],
            "review_done_at": record["review_done_at"]}


def winner_account_name(page=None) -> str:
    """현재 페이지의 닉네임을 읽고, 실패하면 저장 세션으로 확인한다."""
    try:
        evaluate = getattr(page, "evaluate", None)
        if callable(evaluate):
            name = evaluate("""async () => {
                try {
                    const r = await fetch('/a/v1/header', {credentials:'include'});
                    if (!r.ok) return null;
                    const d = await r.json();
                    return (d && d.user && d.user.nickname) || null;
                } catch (e) { return null; }
            }""")
            if isinstance(name, str) and name.strip():
                return name.strip()
    except Exception:
        pass

    try:
        name = (fetch_account() or {}).get("nickname")
        if isinstance(name, str) and name.strip():
            return name.strip()
    except Exception:
        pass
    print("[경고] 로그인 계정 이름을 확인하지 못해 계정 칸을 비워 둡니다.")
    return ""


def winner_check(page, *, summaries: list[str] | None = None) -> dict:
    rows, error = fetch_apply_history(page)
    if rows is None:
        print(f"[당첨] 신청 이력을 읽지 못했습니다: {error}")
        return {"ok": False, "error": error}

    counts = dict.fromkeys(("win", "lose", "pending", "selecting", "closed", "unknown"), 0)
    classified = [(row, *classify_apply_status(row)) for row in rows]
    for _, kind, _ in classified:
        counts[kind] += 1
    account = winner_account_name(page) if counts["win"] else ""
    if rows and counts["unknown"] == len(rows):
        print("[경고] 당첨 여부 필드를 읽지 못했습니다(사이트 응답 형식 변경 가능). 0건으로 단정하지 않습니다.")
    elif counts["unknown"]:
        print(f"[경고] 신청 {counts['unknown']}건에서 당첨 여부 필드를 읽지 못했습니다.")

    data, error = _json_get(page, f"{HISTORY_API}?page=0&size=1&status=WIN",
                            referer=APPLY_HISTORY_REFERER)
    total = data.get("totalCount") if isinstance(data, dict) else None
    if type(total) is not int or total < 0:
        print(f"[경고] 당첨 건수를 교차 확인하지 못했습니다: {error or 'totalCount 확인 불가'}")
    elif total != counts["win"]:
        print(f"[경고] 서버 당첨 {total}건과 목록에서 분류한 당첨 {counts['win']}건이 다릅니다.")

    state_path = Path(WINNER_STATE_FILE)
    with _WINNER_STATE_LOCK:
        winners = _load_winner_state(state_path, warn=True)
        now = datetime.now(timezone(timedelta(hours=9)))
        checked_at = now.isoformat(timespec="seconds")
        LOG_DIR.mkdir(exist_ok=True, parents=True)
        path = LOG_DIR / f"winners_{now:%Y%m%d_%H%M%S}.csv"
        messages, new_count = [], 0
        with path.open("w", encoding="utf-8-sig", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(("확인시각", "구분", "상품명", "브랜드", "applyHistoryId", "campaignId",
                             "발표일", "배송예정", "후기마감", "링크", "새당첨"))
            for row, kind, label in classified:
                history_id = str(row.get("applyHistoryId") or "")
                title = row.get("campaignTitle") or ""
                brand_data = row.get("brand")
                brand = (brand_data.get("name") or "") if isinstance(brand_data, dict) else ""
                ship = row.get("shipPlanAt") or ""
                due = row.get("reviewDueAt") or ""
                campaign_id = row.get("campaignId") or ""
                announce_at = row.get("announceAt") or ""
                link = (BASE + "/giftbox/trial-campaign/applied/" + urllib.parse.quote(history_id, safe="")
                        if history_id else "")
                is_new = kind == "win" and bool(history_id) and history_id not in winners
                if kind == "win" and history_id:
                    record = winners.get(history_id)
                    if not isinstance(record, dict):
                        record = {}
                    fields = {
                        "title": title, "brand": brand, "account": account,
                        "campaign_id": campaign_id, "announce_at": announce_at,
                        "ship": ship, "due": due, "link": link,
                    }
                    for key, value in fields.items():
                        record[key] = value or record.get(key) or ""
                    record["first_seen"] = record.get("first_seen") or checked_at
                    record["checked_at"] = now.isoformat(timespec="microseconds")
                    winners[history_id] = record
                if is_new:
                    new_count += 1
                    details = [f"배송 예정 {ship}" if ship else "", f"후기 마감 {due}" if due else "", link]
                    name = f"{title} ({brand})" if brand else title
                    messages.append(f"[당첨] ★ 새 당첨: {name} — " + " · ".join(filter(None, details)))
                if kind == "win" and due:
                    try:
                        deadline = datetime.fromisoformat(str(due).replace("Z", "+00:00"))
                    except ValueError:
                        pass
                    else:
                        if deadline.tzinfo is not None:
                            deadline = deadline.astimezone(now.tzinfo)
                        if 0 <= (deadline.date() - now.date()).days <= 3:
                            messages.append(f"[당첨] ⏰ 후기 마감 임박: {title} · {due}" + (f" · {link}" if link else ""))
                writer.writerow((checked_at, label, title, brand, history_id, campaign_id,
                                 announce_at, ship, due, link, "Y" if is_new else ""))
        _save_winner_state(state_path, winners)

    summary = (f"[당첨] 신청 {len(rows)}건 · 당첨 {counts['win']}건(새 당첨 {new_count}건)"
               f" · 선정중 {counts['selecting']}건 · 응모 진행중 {counts['pending']}건"
               f" · 미당첨 {counts['lose']}건 · 진행 종료 {counts['closed']}건")
    if counts["unknown"]:
        summary += f" · 확인 불가 {counts['unknown']}건"
    _print_step_summary(summary, summaries)
    # 당첨이 한꺼번에 많이 잡혀도 로그가 넘치지 않게 앞의 20건만 보여 준다.
    for message in messages[:20]:
        print(message)
    if len(messages) > 20:
        print(f"[당첨] 표시하지 않은 알림 {len(messages) - 20}건은 아래 CSV 에서 확인하세요.")
    print(f"[당첨] 결과 파일: {path}")
    return {"ok": True, "total": len(rows), **counts, "new": new_count, "path": path}


def _run_apply_step(page, candidates: list, args, summaries: list[str]) -> int:
    if not candidates:
        print("[응모] 신청할 후보가 없습니다 — 이 단계는 건너뜁니다.")
        return 0

    targets = candidates[: args.limit] if args.limit and args.limit > 0 else list(candidates)
    notion_cfg = getattr(args, "notion_cfg", None)
    scope = f"상위 {len(targets)}개" if args.limit and args.limit > 0 else f"전체 {len(targets)}개(제한 없음)"
    print(f"\n[신청 시작] 후보 {len(candidates)}개 중 {scope} "
          f"(정렬: {'마감임박' if args.sort == 'deadline' else '인기순'})")
    notion_index = getattr(args, "notion_index", None)
    if notion_cfg:
        print(f"            노션 기록 사용: 열 '{notion_cfg['column']}' ({notion_cfg['file']})")
        if notion_index is None:
            notion_index = notion_scan(notion_cfg)
            if notion_index is None:
                print("            (노션 DB 를 미리 읽지 못했습니다 — 건별 쿼리로만 중복을 확인합니다)")
            else:
                print(f"            기존 행 {len(notion_index)}건 확인")
        args.notion_index = notion_index

    results = []
    notion_ok = notion_fail = 0
    try:
        for idx, item in enumerate(targets, 1):
            if stop_requested():
                print("\n[중단] 중단 요청을 받아 남은 상품은 신청하지 않습니다.")
                break
            title = (item.get("campaignTitle") or "")[:36]
            print(f"\n({idx}/{len(targets)}) {title} … ", end="", flush=True)
            try:
                res = apply_one(page, item, skip_wishlist=args.skip_wishlist,
                               pre_submit_delay=(args.delay_min, args.delay_max))
            except LoginRequired:
                print("로그인 필요 → 중단")
                raise
            results.append(res)
            print(f"{res['status']} ({res['reason'][:80]})")
            # 노션 기록: 성공 건만, 건별 즉시. 노션 오류가 나도 신청 루프는 계속된다.
            if res.get("status") == "성공" and notion_cfg:
                rec = notion_record(notion_cfg, res, index=notion_index)
                if rec["status"] == "failed":
                    notion_fail += 1
                    print(f"    └ 노션 기록 실패: {rec['detail']}")
                else:
                    notion_ok += 1
                    print(f"    └ 노션 기록: {rec['detail']} (열: {notion_cfg['column']})")
            if idx < len(targets):
                # 다음 상품 이동은 짧게만(긴 대기는 신청 버튼 직전에 이미 했다)
                time.sleep(random.uniform(GAP_MIN, GAP_MAX))
    finally:
        ok = sum(1 for r in results if r["status"] == "성공")
        skip = sum(1 for r in results if r["status"] == "스킵")
        fail = sum(1 for r in results if r["status"] in ("실패", "불확실"))
        summaries.append(f"결과 요약: 성공 {ok}건 / 스킵 {skip}건 / 실패·불확실 {fail}건")
        if notion_cfg:
            summaries.append(f"노션 기록: {notion_ok}건 성공 / {notion_fail}건 실패 (참가자 열: {notion_cfg['column']})")
        if any("고객센터로 문의" in (r.get("reason") or "") for r in results):
            print("\n[안내] '체험단에 응모하지 못했어요 / 고객센터로 문의' 팝업이 뜬 건이 있습니다.")
            print("       이 문구는 신청 POST 가 서버에서 거부됐는데 표준 에러 응답이 아닐 때 뜼니다.")
            print("       사유 란의 '신청 응답 <status>' 와 logs/last_apply_request.json 을 확인해 주세요.")
        if results:
            try:
                path = save_results_csv(results)
            except OSError as exc:
                print(f"[오류] 응모 결과 파일 저장 실패: {exc}")
                fail += 1
            else:
                print(f"결과 파일: {path.resolve()}")
            print("\n[성공 목록]")
            for r in results:
                if r["status"] == "성공":
                    print(f"  - {r['title']} [{r['brand']}]")
    return 0 if fail == 0 else 3


def _pre_run_auto_login(args) -> None:
    """실행 전 세션이 만료됐고 이 PC에 저장된 암호가 있으면 자동 로그인을 **한 번** 시도한다.

    - 이미 로그인 상태(200)·확인 불가(네트워크)면 아무 것도 하지 않는다.
    - 자동 로그인이 막히면(캡차·2단계 인증) 창을 앞에 보여 주고 파이프라인은 기존 오류로 안내한다.
    """
    if getattr(args, "auto_login", False):
        return                    # --auto-login 은 main() 에서 이미 처리했다
    try:
        state = login_state()
    except Exception:
        return
    if state.get("state") != "none":
        return
    saved = load_credentials()
    if not saved:
        return
    print("[로그인] 저장된 세션이 만료됐습니다 — 이 PC에 저장된 암호로 자동 로그인을 1회 시도합니다.")
    try:
        rc = run_auto_login(login_id=saved["login_id"], password=saved["password"])
    except Exception as exc:
        print(f"[로그인] 자동 로그인 중 오류: {type(exc).__name__}: {str(exc)[:120]}")
        return
    if rc == 0:
        print("[로그인] 자동 로그인 완료 — 이어서 실행합니다.")
    else:
        print("[로그인] 자동 로그인도 실패했습니다 — 아래 안내대로 직접 로그인해 주세요.")


def run_pipeline(candidates: list, args) -> int:
    from playwright.sync_api import sync_playwright

    steps = args.steps
    print(f"[단계] {' → '.join(STEP_LABELS[step] for step in steps)} (체크된 단계만)")
    summaries = []
    rc = 0
    _pre_run_auto_login(args)
    with sync_playwright() as p:
        ctx = _launch(p, headless=args.headless, mode="mobile")
        try:
            if not _ensure_session(ctx):
                status, err = _login_probe(ctx)
                try:
                    cookies = ctx.cookies()
                except Exception:
                    cookies = []
                summary = _cookie_summary(cookies)
                print(f"[중단] 로그인 세션이 없습니다 (HISTORY_API HTTP {status}{(' ' + err) if err else ''}).")
                print(f"       쿠키: {', '.join(f'{d}({n})' for d, n in sorted(summary.items())) or '없음'}")
                print(f"       (핵심: gift.kakao.com {_domain_count(summary, 'gift.kakao.com')}개 / "
                      f"kakao.com {_domain_count(summary, 'kakao.com')}개 / "
                      f"shopping-userauth-web.kakao.com {_domain_count(summary, 'shopping-userauth-web.kakao.com')}개)")
                print(r"       먼저 웹 조종판의 [🔑 로그인](scripts\run_login.bat)으로 "
                      "로그인을 끝까지 마쳐 주세요.")
                print("       (체험단 화면에서 뜨는 '카카오 계정으로 로그인하기'로는 gift 세션이 만들어지지 않습니다.)")
                return 2
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            for idx, step in enumerate(steps, 1):
                if stop_requested():
                    print("[중단] 중단 요청을 받아 남은 단계는 실행하지 않습니다.")
                    break
                print(f"\n[{idx}/{len(steps)}] {STEP_LABELS[step]}")
                try:
                    if step == "apply":
                        rc = max(rc, _run_apply_step(page, candidates, args, summaries))
                    else:
                        if step == "wish":
                            result = run_wish_cleanup_step(page, args, summaries=summaries)
                        else:
                            result = winner_check(page, summaries=summaries)
                        if not result["ok"]:
                            rc = max(rc, 3)
                except LoginRequired as exc:
                    message = ("[중단] 로그인이 풀렸습니다. 웹 조종판의 [🔑 로그인]으로"
                               " 다시 로그인한 뒤 재실행하세요.")
                    print(f"{message} ({exc})" if step == "wish" and str(exc) else message)
                    rc = 2
                    break
                except Exception as exc:
                    print(f"[오류] {STEP_LABELS[step]} 단계 실패: {type(exc).__name__}: {exc}")
                    rc = max(rc, 3)
        finally:
            ctx.close()
            if summaries:
                print("\n" + "=" * 60)
                for summary in summaries:
                    print(summary)
                print("=" * 60)
    return rc


def run_apply(candidates: list, args) -> int:
    """기존 응모 호출부를 파이프라인으로 연결한다."""
    if not hasattr(args, "steps"):
        args.steps = ["apply"]
    return run_pipeline(candidates, args)


# ---------------------------------------------------------------------------
# 6. 진입점
# ---------------------------------------------------------------------------
def _prepare_apply_candidates(args, mode: str) -> tuple[list, list, int]:
    flt = load_filter()
    items = collect_campaigns(args.max_pages)
    args.live_items = items
    if not items:
        print("[안내] 진행 중인 체험단을 가져오지 못했습니다. 네트워크 또는 사이트 변경 여부를 확인하세요.")
        return [], [], 1

    applied = collect_applied_ids()
    if mode != "notion":
        candidates, held, _ = build_candidates(
            items, flt, args.sort, applied, include_unknown=args.include_unknown
        )
        return candidates, held, 0

    # ── 1번 모드: 노션 DB 에 이미 등록된 행 중 내 열이 비어 있는 상품만 신청한다.
    #    카카오 목록에만 있고 노션에 없는 신규 상품은 절대 넣지 않는다.
    notion_cfg = args.notion_cfg
    if not notion_cfg:
        print("[중단] 1번 모드(노션 미체크만)는 노션 설정이 필요합니다.")
        print("       배치로 실행하려면: python main.py --setup-notion")
        return [], [], 1
    rows = notion_rows(notion_cfg)
    if rows is None:
        print("[중단] 노션 DB 를 읽지 못해 미체크 목록을 확인할 수 없습니다.")
        print("       (중복 신청을 막기 위해 이번 응모는 진행하지 않습니다.)")
        return [], [], 1
    args.notion_index = notion_index_from_rows(rows)
    candidates, held, nstat = select_notion_targets(
        rows, items, applied=applied, flt=flt, sort_mode=args.sort,
        include_unknown=args.include_unknown, ignore_categories=args.notion_all)
    print(f"[노션] DB {nstat['rows']}행 중 내 열({notion_cfg['column']}) 체크 완료 {nstat['checked']}행 제외"
          f" → 미체크 {nstat['pending']}건")
    if nstat["no_link"]:
        print(f"       링크(캠페인 주소)가 없어 건너뛴 행 {nstat['no_link']}행")
    print(f"       지금 모집 중 {nstat['live']}건 · 카카오 목록에 없음(모집 종료·삭제) {nstat['ended']}건 제외")
    if nstat["applied_checked"]:
        print(f"       이미 신청한 건 {nstat['applied']}건 제외")
    else:
        print("       (신청 이력을 확인하지 못했습니다 — 웹 조종판 [🔑 로그인]으로 로그인하면 이미 신청한 건도 걸러집니다)")
    if nstat["dup"]:
        print(f"       같은 캠페인이 여러 행에 있어 1건으로 합침 {nstat['dup']}행")
    if args.notion_all:
        print("       카테고리 기준 무시(--notion-all): 제외 카테고리도 대상에 포함")
    elif nstat["deny"] or nstat["hold"]:
        print(f"       카테고리 기준 제외 {nstat['deny']}건 · 카테고리 미확인 보류 {nstat['hold']}건")
    print(f"     → 신청 대상 {len(candidates)}건 (노션에 없는 신규 상품은 넣지 않습니다)")
    if not candidates:
        print("미체크 상품이 없습니다. (노션 DB 기준 · 지금 모집 중인 것만)")
    return candidates, held, 0


def _run_cli_batch(argv: list, gap: float) -> int:
    accounts = selected_batch_accounts(eligible_batch_accounts(accounts_login_ids()))
    if not accounts:
        print("[일괄] 선택된 계정이 없습니다. 아이디 · 비밀번호 관리에서 참여 대상을 선택해 주세요.")
        return 1
    apply_argv = []
    remaining = iter(argv)
    for arg in remaining:
        if arg == "--gap":
            next(remaining, None)
        elif arg not in ("--auto-participate-all", "--batch-all") and not arg.startswith("--gap="):
            apply_argv.append(arg)
    if not any(arg == "--limit" or arg.startswith("--limit=") for arg in apply_argv):
        pending = "--notion-pending" in apply_argv or "--only-notion-unchecked" in apply_argv
        apply_argv.extend(("--limit", str(LIMIT_DEFAULT_UNCHECKED if pending else LIMIT_DEFAULT)))

    results = []
    interrupted = False
    try:
        for index, account in enumerate(accounts):
            success = False
            try:
                if run_auto_login(login_id=account) == 0:
                    success = main(apply_argv) == 0
            except (Exception, SystemExit) as exc:
                print(f"[일괄] {account} 처리 중 오류({type(exc).__name__}: {str(exc)[:120]})")
            finally:
                cleared = logout().get("ok")
                results.append((account, success and cleared))
            if not cleared:
                break
            if gap and index + 1 < len(accounts):
                print(f"[대기] 다음 계정까지 약 {format_gap(gap)} 대기합니다 — {accounts[index + 1]}")
                time.sleep(gap)
    except KeyboardInterrupt:
        interrupted = True
        print("[일괄] 사용자 중단")
    finally:
        for account, success in results:
            print(f"[일괄] {account} — {'성공' if success else '실패'}")
    return 130 if interrupted else int(not all(success for _, success in results))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="카카오 선물하기 체험단 자동 신청 (모바일 에뮬레이션)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--auto-participate-all", "--batch-all", action="store_true",
                    help="저장된 암호가 있는 선택 계정으로 차례로 실행")
    ap.add_argument("--gap", type=parse_gap_text, help="계정 사이 대기(예: 90, 1.5m, 2분)")
    ap.add_argument("--login", action="store_true", help="최초 1회 카카오 로그인 후 세션 저장")
    ap.add_argument("--login-mobile", action="store_true",
                    help="--login 과 함께: 모바일(iPhone) 화면에서 로그인 (데스크톱 로그인으로 세션이 안 잡힐 때)")
    ap.add_argument("--login-id", dest="login_id", default="",
                    help="--login 과 함께: 계정 메모장(accounts.txt)에서 고른 로그인 아이디(메일·전화번호)를 "
                         "로그인 창에 미리 채운다(비밀번호는 채우지 않음)")
    ap.add_argument("--logout", action="store_true",
                    help="저장된 카카오 로그인 세션을 지운다(다른 계정으로 다시 로그인할 수 있게)")
    ap.add_argument("--auto-login", dest="auto_login", action="store_true",
                    help="저장된 아이디·(선택 저장된) 비밀번호로 한 번에 카카오 로그인 — 캡차·2단계 인증은 멈추고 창을 보여 준다")
    ap.add_argument("--save-password", dest="save_password", action="store_true",
                    help="--auto-login 과 함께: 로그인 성공 뒤 이 PC에만 암호화 저장(Windows DPAPI · 평문 저장 없음)")
    ap.add_argument("--delete-password", dest="delete_password", action="store_true",
                    help="이 PC에 저장된 암호(credentials.dat)를 지운다 — 로그인 세션은 그대로")
    ap.add_argument("--stats", dest="stats", action="store_true",
                    help="노션 계정 열별 참여율(진행 중 행 기준 퍼센트)만 출력하고 종료")
    ap.add_argument("--dry-run", action="store_true", help="실제 신청 없이 후보 목록만 출력")
    ap.add_argument("--steps", type=parse_steps, default="",
                    help="실행할 단계 (기본: apply,wish,win = 셋 다)")
    ap.add_argument("--limit", type=_limit_arg, default=None,
                    help=f"실제 신청할 최대 개수 — 0 또는 all/전체 = 제한 없이 전부 "
                         f"(미지정 시 실행하면서 물어봄, Enter 시 기본 {LIMIT_DEFAULT})")
    ap.add_argument("--sort", choices=["popular", "deadline"], default="popular",
                    help="정렬 방식: popular(신청자 많은 순, 기본) / deadline(마감 임박 순)")
    ap.add_argument("--max-pages", type=int, default=30, help="목록 API 최대 페이지 수 (기본 30)")
    ap.add_argument("--delay-min", type=float, default=5.0,
                    help="[신청 완료하기] 클릭 직전 최소 대기 초 (기본 5.0)")
    ap.add_argument("--delay-max", type=float, default=7.0,
                    help="[신청 완료하기] 클릭 직전 최대 대기 초 (기본 7.0)")
    ap.add_argument("--headless", action="store_true", help="브라우저 창 없이 실행(디버깅 어려움)")
    ap.add_argument("--skip-wishlist", action="store_true",
                    help="위시(선물함)에 담는 단계를 건너뜀")
    ap.add_argument("--include-unknown", action="store_true",
                    help="카테고리 정보가 없는 상품까지 신청 대상에 포함(기본은 보류)")
    ap.add_argument("--notion-pending", "--only-notion-unchecked", dest="notion_pending",
                    action="store_true",
                    help="노션 DB 에 이미 등록된 행 중 내 열 체크가 없는 상품만 신청 (노션에 없는 카카오 신규 상품은 제외)")
    ap.add_argument("--notion-all", dest="notion_all", action="store_true",
                    help="1번 모드에서 카테고리 기준(제외 카테고리·제외 키워드)까지 무시하고 노션 미체크 행 전부를 대상으로 함")
    ap.add_argument("--notion-column", dest="notion_column", default=None,
                    help=f"노션 참가자 열 이름 (기본: notion_secret.json 의 column, 없으면 '{NOTION_DEFAULT_COLUMN}')")
    ap.add_argument("--ask-column", dest="ask_column", action="store_true",
                    help="실행 전에 '어느 담당자 열에 기록할지'만 묻는다 (기본값 = 직전에 고른 열 · scripts\run_auto.bat 이 사용)")
    ap.add_argument("--setup-notion", dest="setup_notion", action="store_true",
                    help="노션 연동 설정(notion_secret.json)을 대화형으로 만들고 종료")
    ap.add_argument("--no-notion", dest="no_notion", action="store_true",
                    help="노션 기록을 끄고 CSV 만 저장")
    argv = list(sys.argv[1:] if argv is None else argv)
    args = ap.parse_args(argv)
    reset_stop()      # 새 실행 — 이전 중단 요청을 지운다
    print(version_text())    # 실행 로그 맨 위: 구버전으로 도는지 바로 알 수 있게

    if not args.steps:
        print("[중단] 실행할 단계가 없습니다. 체크박스를 하나 이상 선택해 주세요.")
        return 2

    if args.auto_participate_all:
        gap = args.gap if args.gap is not None else load_settings()["batch_gap_sec"]
        return _run_cli_batch(argv, gap)

    if args.logout:
        return 0 if logout().get("ok") else 1

    if args.delete_password:
        res = delete_credentials()
        print(f"[저장된 암호] {res.get('detail') or res.get('error')}")
        return 0 if res.get("ok") else 1

    if args.stats:
        return _print_notion_stats()

    if args.auto_login:
        try:
            return run_auto_login(login_id=args.login_id or "", save=args.save_password)
        except ImportError:
            print("[오류] playwright 가 설치되지 않았습니다. run.bat 을 다시 실행해 주세요(자동 설치).")
            return 1
        except Exception as exc:
            print(f"[오류] 자동 로그인 실행 실패: {_browser_hint(exc) or f'{type(exc).__name__}: {exc}'}")
            return 1

    if args.setup_notion:
        return 0 if setup_notion() else 1

    if args.delay_min > args.delay_max:
        args.delay_min, args.delay_max = args.delay_max, args.delay_min

    if args.login or args.login_mobile:
        try:
            return run_login("mobile" if args.login_mobile else "desktop", login_id=args.login_id or "")
        except ImportError:
            print("[오류] playwright 가 설치되지 않았습니다. run.bat 을 다시 실행해 주세요(자동 설치).")
            return 1
        except Exception as exc:
            hint = _browser_hint(exc)
            if hint:
                print(f"[오류] {hint}")
            else:
                print(f"[오류] 로그인 실행 실패: {type(exc).__name__}: {exc}")
            return 1

    if "apply" not in args.steps:
        if args.dry_run:
            print_table([], 0, header="■ 신청 후보 (실제 신청 대상)")
            print("\n※ dry-run 모드입니다. 실제 신청은 하나도 하지 않았습니다.")
            return 0
        return _run_selected_steps([], args)

    # ── 실행 모드/개수: 인자를 주면 그대로, 안 주면 대화형으로 물어본다(배치·자동화는 인자로).
    interactive = (not (args.login or args.login_mobile or args.dry_run or args.logout)) and sys.stdin.isatty()
    limit_given = args.limit is not None   # 개수를 안 주면 대화형 마법사(모드→개수→담당자 열)
    mode = "notion" if args.notion_pending else "list"
    if args.limit is None:
        if interactive and mode == "notion":
            # --notion-pending 을 이미 줬으면 모드는 다시 묻지 않고 개수만 묻는다.
            args.limit = ask_limit(LIMIT_DEFAULT_UNCHECKED,
                                   f"몇 개 신청할까요? (그냥 Enter = {LIMIT_DEFAULT_UNCHECKED}개, 0 또는 '전체' = 전부): ")
        elif interactive:
            mode, args.limit = ask_run_mode()
        else:
            args.limit = LIMIT_DEFAULT_UNCHECKED if mode == "notion" else LIMIT_DEFAULT
    if args.limit < 0:
        args.limit = 0
    if args.limit == 0:
        print("[안내] 신청 개수 0 → 제한 없이 대상 전체를 신청합니다.")

    # ── 노션 설정: 한 번 저장해 두면 토큰·DB ID 는 다시 묻지 않는다.
    #    설정이 없을 때(첫 실행)만 만들지 물어보고, '설정 변경'은 --setup-notion 또는 웹의 ⚙ 설정 변경으로 한다.
    notion_cfg = None
    if not args.no_notion:
        state = notion_secret_state()
        notion_cfg = load_notion_config(column=args.notion_column)
        if notion_cfg:
            print(f"[노션] 저장된 설정을 그대로 씁니다 · 담당자 열 '{notion_cfg['column']}'"
                  " · 토큰·DB ID 는 다시 묻지 않습니다.")
        elif interactive and state == "missing":
            if ask_yes("노션 연동 설정 파일(notion_secret.json)이 없습니다.\n"
                       "지금 한 번만 입력해 저장할까요? (건너뛰려면 Enter)"):
                notion_cfg = setup_notion()
            else:
                p = Path(NOTION_SECRET_FILE)
                if not p.is_file():
                    try:
                        p.write_text(json.dumps(
                            {"enabled": False, "_단계": "노션 기록을 쓰지 않음. 쓰려면 --setup-notion 으로 다시 설정"},
                            ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    except Exception:
                        pass
                print("[안내] 노션 기록 없이 진행합니다. (나중에 쓰려면 python main.py --setup-notion)")
        elif state == "disabled":
            print("[안내] 노션 기록이 꺼져 있습니다(enabled=false). 켜려면 python main.py --setup-notion")
        elif state == "incomplete":
            print("[안내] notion_secret.json 의 토큰·DB ID 가 비어 있어 노션 기록을 건너뜁니다."
                  "\n       채우려면 python main.py --setup-notion")
    args.notion_cfg = notion_cfg

    # ── 담당자(열) 선택: 실행할 때 유일하게 물어보는 노션 항목. 기본값 = 직전에 고른 열.
    if notion_cfg and not args.notion_column and (args.ask_column or (interactive and not limit_given)):
        notion_cfg["column"] = ask_notion_column(notion_cfg)
        args.notion_cfg = notion_cfg

    try:
        candidates, held, prep_rc = _prepare_apply_candidates(args, mode)
    except Exception as exc:
        print(f"[오류] 응모 후보 준비 실패: {type(exc).__name__}: {exc}")
        candidates, held, prep_rc = [], [], 1
    if prep_rc and (args.dry_run or args.steps == ["apply"]):
        return prep_rc

    if args.dry_run:
        print()
        print_table(candidates, args.limit, header="■ 신청 후보 (실제 신청 대상)")
        if held:
            print("\n※ 아래 상품은 카카오 목록에 카테고리 정보가 없어 자동 신청에서 빠졌습니다.")
            print("  (필요하면 --include-unknown 옵션으로 함께 신청할 수 있습니다.)")
            print_table(held, len(held), header="■ 보류 목록 (참고용)")
        if candidates:
            path = save_candidates_csv(candidates, args.limit, held)
            print(f"후보 목록 저장: {path.resolve()}")
        print("\n※ dry-run 모드입니다. 실제 신청은 하나도 하지 않았습니다.")
        print("※ 실제 신청: run.bat → 웹 조종판 [자동 신청 시작] (또는 python main.py --limit 100 / --limit 0 = 전체)")
        return 0

    if held and not args.include_unknown:
        print(f"※ 카테고리 미확인 {len(held)}개는 자동 신청에서 제외했습니다.")

    rc = _run_selected_steps(candidates, args)
    return rc or prep_rc


def _run_selected_steps(candidates: list, args) -> int:
    try:
        return run_apply(candidates, args)
    except ImportError:
        print("[오류] playwright 가 설치되지 않았습니다. run.bat 을 다시 실행해 주세요(자동 설치).")
        return 1
    except Exception as exc:
        hint = _browser_hint(exc)
        print(f"[오류] {hint or f'{type(exc).__name__}: {exc}'}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""카카오 체험단 자동 신청 — 자동 업데이트(v3.5).

두 가지 방식:
 1) 이 폴더가 git 저장소(.git 있음)면  → git pull --ff-only
 2) ZIP 으로 받은 폴더면              → GitHub 에서 최신 ZIP 을 내려받아 덮어쓴다

사용자 파일은 절대 덮어쓰지 않는다(KEEP 목록). 특히 자동 로그인 암호(credentials.dat)는
이 PC 밖으로 나가지 않고, 업데이트 뒤에도 그대로 남는다.
"""
from __future__ import annotations

import io
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

REPO = "sim2339-alt/kakao-gift-trial-auto"
REPO_ZIP_URL = f"https://codeload.github.com/{REPO}/zip/refs/heads/main"
BASE = Path(__file__).resolve().parent

# 업데이트가 덮어쓰면 안 되는 사용자 파일·폴더(프로그램 폴더 기준 최상위 이름)
KEEP_TOP = {
    ".git", "__pycache__", ".venv", "venv",
    "accounts.txt",            # 로그인 아이디 메모장
    "accounts.txt.bak",        # 메모장 저장 전 백업 1부
    "notion_secret.json",      # 노션 토큰·DB ID
    "config.json",             # 사이즈·제외 키워드 등 사용자 설정
    "kakao_state.json",        # 로그인 세션 백업
    "kakao_winners.json",      # 당첨 기록
    "kakao_profile",           # 브라우저 프로필(로그인 세션)
    "credentials.dat",         # 자동 로그인 암호(DPAPI 암호문 · 이 PC 전용)
    "state",                   # 계정 대기·참여 선택·노션 열 연결
    "logs",                    # 실행 로그·진단 덤프
    "dumps",                   # 화면 덤프
}
KEEP_SUFFIX = (".csv",)
# ZIP 배포본에 커밋 해시를 적어 두는 파일(로그의 [버전] 줄에 쓴다) — 업데이트할 때마다 새 값으로 다시 쓴다.
COMMIT_STAMP = "build_commit.txt"


def _stamp_build_commit(base: Path) -> None:
    """build_commit.txt 를 GitHub 최신 커밋으로 다시 쓴다(못 받으면 지워서 옛 해시가 남지 않게)."""
    target = base / COMMIT_STAMP
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{REPO}/commits/main",
            headers={"User-Agent": "kakao-gift-trial-auto-updater/1.0",
                     "Accept": "application/vnd.github.sha"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            sha = resp.read().decode("utf-8", errors="replace").strip()
        if re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            target.write_text(sha + "\n", encoding="utf-8")
            return
    except Exception:
        pass
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass


def _git_pull(base: Path) -> dict:
    try:
        proc = subprocess.run(["git", "pull", "--ff-only"], cwd=str(base),
                              capture_output=True, text=True, timeout=120)
    except FileNotFoundError:
        return {"ok": False, "method": "git",
                "message": "git 이 설치되어 있지 않습니다. update.bat 을 다시 실행하거나 새 ZIP 을 받아 주세요."}
    except subprocess.TimeoutExpired:
        return {"ok": False, "method": "git", "message": "git pull 응답이 없습니다. 잠시 뒤 다시 시도해 주세요."}
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        return {"ok": False, "method": "git", "message": f"git pull 실패: {out[-400:] or '알 수 없는 오류'}"}
    changed = "Already up to date" not in out and "최신" not in out
    return {"ok": True, "method": "git", "changed": changed,
            "message": ("새 버전으로 업데이트했습니다. 이 창을 닫고 run.bat 을 다시 실행해 주세요."
                        if changed else "이미 최신 버전입니다.")}


def _keep(name: str) -> bool:
    return name in KEEP_TOP or name.endswith(KEEP_SUFFIX)


def _zip_update(base: Path) -> dict:
    req = urllib.request.Request(REPO_ZIP_URL, headers={
        "User-Agent": "kakao-gift-trial-auto-updater/1.0",
        "Accept": "application/zip",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
    except urllib.error.HTTPError as exc:
        return {"ok": False, "method": "zip", "message": f"최신 파일을 받지 못했습니다(HTTP {exc.code})."}
    except Exception as exc:
        return {"ok": False, "method": "zip", "message": f"인터넷 연결을 확인해 주세요: {exc}"}
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return {"ok": False, "method": "zip", "message": "받은 파일이 압축 파일이 아닙니다. 다시 시도해 주세요."}
    names = archive.namelist()
    if not names:
        return {"ok": False, "method": "zip", "message": "빈 압축 파일을 받았습니다."}
    top = names[0].split("/")[0] + "/"
    copied = 0
    with tempfile.TemporaryDirectory() as tmp:
        archive.extractall(tmp)
        root = Path(tmp) / top.rstrip("/")
        if not root.is_dir():
            return {"ok": False, "method": "zip", "message": "압축 파일 구조를 읽지 못했습니다."}
        for src in root.rglob("*"):
            if not src.is_file():
                continue
            rel = src.relative_to(root)
            if _keep(rel.parts[0]):
                continue                 # 사용자 파일은 그대로 둔다
            dst = base / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1
    _stamp_build_commit(base)
    return {"ok": True, "method": "zip", "changed": copied > 0,
            "message": (f"{copied}개 파일을 새 버전으로 바꿨습니다. 이 창을 닫고 run.bat 을 다시 실행해 주세요."
                        if copied else "바꿀 파일이 없습니다(이미 최신).")}


def update(base: Path | None = None) -> dict:
    """업데이트 실행 — git 저장소면 pull, 아니면 ZIP."""
    base = Path(base or BASE)
    if (base / ".git").exists():
        return _git_pull(base)
    return _zip_update(base)


def main() -> int:
    print("=" * 60)
    print(" 카카오 체험단 자동 신청 — 업데이트")
    print("=" * 60)
    print(" 사용자 파일(accounts.txt · notion_secret.json · config.json · credentials.dat ·")
    print(" 로그인 세션 · 프로필 · logs)은 덮어쓰지 않습니다.")
    print()
    result = update()
    print(result.get("message"))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())

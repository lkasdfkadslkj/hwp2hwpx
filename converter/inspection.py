import os
import logging
import sqlite3
import hashlib
from datetime import datetime
from pathlib import Path

# pywin32 라이브러리 임포트 (pyhwpx 설치 시 의존성으로 자동 설치됨)
import win32con
import win32file
import pywintypes

from .config import (
    DEFAULT_EXCLUDE_DIRS, FILE_WRITE_ATTRIBUTES, OLE2_MAGIC, HWP3_MAGIC, FileStatus,
)
from .history import get_history_record

def calculate_file_hash(filepath: Path, chunk_size: int = 8192) -> str:
    hasher = hashlib.sha256()
    try:
        with open(filepath, 'rb') as f:
            while chunk := f.read(chunk_size):
                hasher.update(chunk)
        return hasher.hexdigest()
    except Exception:
        return ""

def copy_file_times(src_path: Path, dest_path: Path) -> bool:
    """
    원본 파일의 생성/수정/접근 시각을 변환 결과 파일에 복사합니다.
    윈도우 탐색기에서 변환된 HWPX가 원본 HWP와 동일한 날짜로 표시되도록 합니다.
    (파일시스템 타임스탬프만 복사하며, 문서 내부의 메타데이터와는 무관합니다.)
    """
    try:
        st = src_path.stat()

        # 1. 생성 시각 복사 (Windows 전용 API 필요)
        #    속성 전용 접근(FILE_WRITE_ATTRIBUTES)은 공유 잠금의 영향을 받지 않으므로,
        #    한글 프로세스가 저장 직후 파일을 열어 두고 있어도 공유 위반 없이 동작함
        creation_time = getattr(st, 'st_birthtime', None) or st.st_ctime
        handle = win32file.CreateFile(
            str(dest_path), FILE_WRITE_ATTRIBUTES,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE, None,
            win32con.OPEN_EXISTING, win32con.FILE_ATTRIBUTE_NORMAL, None)
        try:
            win32file.SetFileTime(handle, pywintypes.Time(creation_time), None, None)
        finally:
            handle.Close()

        # 2. 수정/접근 시각 복사 — 반드시 마지막에 os.utime으로 수행
        #    (pywintypes.Time은 마이크로초 절삭으로 mtime이 원본보다 작아질 수 있고,
        #     그러면 should_convert의 '원본 <= 결과물' 비교가 깨져 매번 재변환됨.
        #     os.utime은 stat 값이 손실 없이 왕복되어 두 시각이 정확히 일치함)
        os.utime(dest_path, (st.st_atime, st.st_mtime))
        return True
    except Exception as e:
        logging.warning(f"[경고] 파일 시간 복사 실패 ({dest_path.name}): {e} — 변환 자체는 정상 완료되었습니다.")
        return False

def read_hwp_attributes(path: Path) -> tuple[bool, bool]:
    """
    HWP 5.x FileHeader 스트림의 속성 플래그를 읽어 (암호 설정 여부, 배포용 문서 여부)를 반환합니다.
    HWP 5.0 스펙: 시그니처(32바이트) + 버전(4바이트) 뒤 4바이트가 속성 플래그
    (bit0: 압축, bit1: 암호, bit2: 배포용 문서). 판별 불가 시 (False, False).
    """
    try:
        data = path.read_bytes()
        idx = data.find(b"HWP Document File")
        if idx < 0 or idx + 40 > len(data):
            return False, False
        flags = int.from_bytes(data[idx + 36:idx + 40], "little")
        return bool(flags & 0x02), bool(flags & 0x04)
    except Exception:
        return False, False

def _is_valid_hwp_head(head: bytes) -> bool:
    """파일 선두 바이트로 유효한 HWP 포맷(5.x/3.x)인지 판별합니다."""
    return head[:8] == OLE2_MAGIC or head.startswith(HWP3_MAGIC)

def is_valid_hwp(path: Path) -> bool:
    """
    HWP 파일의 매직 바이트를 확인하여 유효한 한글 문서 포맷인지 사전에 검증합니다.
    HWP 5.x(OLE2 Compound Document)와 HWP 3.x(텍스트 시그니처)를 모두 인식합니다.
    """
    try:
        with open(path, 'rb') as f:
            head = f.read(32)
        return _is_valid_hwp_head(head)
    except Exception:
        return False

def should_convert(file_path: Path, db_conn: sqlite3.Connection = None) -> tuple[FileStatus, str, str, float]:
    """
    파일의 속성, 수정 시각, 그리고 DB 이력을 파악하여 상태와 사유, 파일 해시, 수정 시각을 반환합니다.
    """
    current_hash = ""
    current_mtime = 0.0

    # 1. 임시 파일 및 백업 파일 체크 (파일명이 '~'로 시작하는 파일 제외)
    if file_path.name.startswith("~"):
        return FileStatus.SKIP_TEMP, "임시 또는 백업 파일로 판단됨 (파일명이 '~'로 시작)", "", 0.0

    # 2. 파일 크기가 0바이트인 파일 필터링 (stat은 한 번만 호출해 TOCTOU 불일치 방지)
    try:
        st = file_path.stat()
        file_size = st.st_size
        current_mtime = st.st_mtime
        if file_size == 0:
            return FileStatus.SKIP_ZERO, "파일 크기가 0바이트 (손상되거나 내용이 없는 빈 파일)", "", current_mtime
    except Exception as e:
        # stat 실패는 0바이트가 아니라 접근 불가 상태로 분류
        return FileStatus.SKIP_LOCKED, f"파일 상태 정보 조회 실패: {e}", "", 0.0

    # 2-1. 파일 열기 + 매직 바이트 검증
    #      (독점 잠금 파일은 열기 자체가 실패하므로, 시그니처 판정보다 먼저 '잠김'으로 분류해야
    #       가짜/손상 파일로 오분류되지 않음 — 실측으로 확인된 순서 의존성)
    try:
        with open(file_path, 'rb') as f:
            head = f.read(32)
    except OSError:
        return FileStatus.SKIP_LOCKED, "원본 HWP 파일이 다른 프로세스에 의해 독점적으로 잠겨 있거나 읽을 수 없는 상태입니다.", "", current_mtime
    if not _is_valid_hwp_head(head):
        return FileStatus.SKIP_INVALID, "유효한 HWP 파일 포맷(OLE2/HWP3 시그니처)이 아닙니다. (가짜/손상 파일)", "", current_mtime

    dest_path = file_path.with_suffix('.hwpx')

    # 3. DB 이력 기반 검사 (DB가 우선 — 단, 변환 결과 파일이 실제로 존재할 때만 신뢰)
    if db_conn and dest_path.exists():
        record = get_history_record(db_conn, file_path)
        if record and record['status'] == 'SUCCESS':
            # 빠른 경로: 수정 시각이 기록과 동일하면 내용이 변하지 않은 것으로 간주 (전체 해시 계산 생략)
            if record['last_modified'] == current_mtime:
                return FileStatus.SKIP_ALREADY, "DB 이력: 이미 변환 완료되었으며 수정 시각 변경 없음", record['file_hash'], current_mtime
            # 수정 시각이 다르면 해시로 내용 변경 여부 확인
            current_hash = calculate_file_hash(file_path)
            if current_hash and current_hash == record['file_hash']:
                return FileStatus.SKIP_ALREADY, "DB 이력: 이미 변환 완료되었으며 내용(Hash) 변경 없음", current_hash, current_mtime

    # 4. 물리 파일 기반 검사 (DB가 없거나 해시가 다를 때 fallback)
    if dest_path.exists():
        try:
            hwpx_mtime = dest_path.stat().st_mtime

            # HWP 파일이 HWPX 파일보다 수정 시각이 이전이거나 같으면 변환 건너뜀
            if current_mtime <= hwpx_mtime:
                hwp_time_str = datetime.fromtimestamp(current_mtime).strftime('%Y-%m-%d %H:%M:%S')
                hwpx_time_str = datetime.fromtimestamp(hwpx_mtime).strftime('%Y-%m-%d %H:%M:%S')
                if not current_hash:
                    current_hash = calculate_file_hash(file_path)
                return FileStatus.SKIP_ALREADY, f"물리파일 비교: 이미 변환 완료되었으며 이후 HWP 변경 사항 없음 (HWP 수정: {hwp_time_str} <= HWPX 수정: {hwpx_time_str})", current_hash, current_mtime
        except Exception:
            pass

    if not current_hash:
        current_hash = calculate_file_hash(file_path)

    return FileStatus.OK, "", current_hash, current_mtime

def find_hwp_files(start_dir: Path, recursive: bool = True, exclude_dirs: set = None,
                   cancel_event=None) -> list[Path]:
    """
    지정한 폴더를 순회하며 HWP 파일을 검색합니다.
    """
    if exclude_dirs is None:
        exclude_dirs = DEFAULT_EXCLUDE_DIRS

    hwp_files = []

    # 1. 재귀 없이 현재 디렉토리만 직접 검색
    if not recursive:
        try:
            for item in start_dir.iterdir():
                if item.is_file() and item.suffix.lower() == '.hwp':
                    hwp_files.append(item)
        except PermissionError:
            logging.error(f"[권한 오류] 해당 폴더를 읽을 권한이 없습니다: {start_dir}")
        except Exception as e:
            logging.error(f"[오류] 폴더 탐색 실패: {start_dir} ({e})")
        return hwp_files

    # 2. 재귀적 탐색 (os.walk 사용)
    for root, dirs, files in os.walk(start_dir, topdown=True, onerror=lambda err: None):
        # 사용자 취소 요청 확인 (대용량 드라이브 스캔 중단 지원)
        if cancel_event and cancel_event.is_set():
            logging.info("[안내] 사용자 취소 요청으로 파일 검색을 중단합니다.")
            break

        # 2-1. 제외할 폴더 걸러내기 (대소문자 구분 없이)
        dirs[:] = [
            d for d in dirs
            if d.lower() not in exclude_dirs and not d.startswith('.')
        ]

        # 2-2. HWP 파일 발견
        for file in files:
            if file.lower().endswith('.hwp'):
                hwp_files.append(Path(root) / file)

    return hwp_files

import logging
import traceback
import time
from datetime import datetime
from pathlib import Path

from .config import (
    DEFAULT_RESTART_INTERVAL, MAX_CONSECUTIVE_FAILURES, MAX_RETRIES, RETRY_DELAY_SECONDS,
    FileStatus, FailureKind, FailureCategory, get_output_dir,
)
from .logging_report import setup_logging, write_report
from .history import init_db, upsert_history_record
from .hwp_process import (
    create_hwp_instance, restart_hwp_instance, cleanup_spawned_hwp, get_physical_drives,
)
from .inspection import should_convert, find_hwp_files
from .engine import _convert_with_timeout

def convert_single_file(src_path: Path, dest_path: Path = None, force: bool = False) -> bool:
    """
    단일 .hwp 파일을 .hwpx 파일로 변환합니다.
    """
    output_dir = get_output_dir()
    db_conn = init_db(output_dir)
    try:
        current_date = datetime.now().strftime('%Y-%m-%d')
        setup_logging(output_dir, f"conversion_{current_date}.log")

        status, skip_reason, file_hash, file_mtime = should_convert(src_path, db_conn)
        if status is not FileStatus.OK and not force:
            logging.info(f"[건너뜀] {src_path.name} 파일 변환 스킵 (사유: {skip_reason})")
            if status is FileStatus.SKIP_ALREADY:
                upsert_history_record(db_conn, src_path, file_hash, file_mtime, 'SUCCESS', skip_reason)
            else:
                upsert_history_record(db_conn, src_path, file_hash, file_mtime, 'FAILED', skip_reason)
            return False

        if not src_path.exists():
            logging.error(f"파일이 존재하지 않습니다: {src_path}")
            return False

        if src_path.suffix.lower() != '.hwp':
            logging.error(f"입력 파일이 .hwp 파일이 아닙니다: {src_path}")
            return False

        if dest_path is None:
            dest_path = src_path.with_suffix('.hwpx')

        logging.info(f"\n[변환 시작] {src_path.name} -> {dest_path.name}")

        hwp = None
        try:
            hwp = create_hwp_instance()

            success = False
            kind = FailureKind.NONE
            category = None
            reason = ""
            for attempt in range(MAX_RETRIES + 1):
                success, kind, category, reason = _convert_with_timeout(hwp, src_path, dest_path)
                if success:
                    break

                # 암호 잠금, 권한 부족 등 명백한 즉시 실패 원인이면 재시도 생략
                if kind is FailureKind.FATAL:
                    break

                if attempt < MAX_RETRIES:
                    logging.warning(f"   => [재시도 {attempt + 1}/{MAX_RETRIES}] {RETRY_DELAY_SECONDS}초 후 재시도합니다... (실패 사유: {reason})")
                    time.sleep(RETRY_DELAY_SECONDS)

                    # 타임아웃 등으로 인해 실패했다면 한글 프로세스를 클린업 후 재생성하여 시도
                    if kind is FailureKind.TIMEOUT:
                        logging.info("   => [재시도 준비] 타임아웃 발생으로 한글 프로세스 재시작...")
                        hwp = restart_hwp_instance(hwp)

            if success:
                logging.info(f"[완료] 성공적으로 변환되었습니다: {dest_path} (크기: {dest_path.stat().st_size} bytes)")
                upsert_history_record(db_conn, src_path, file_hash, file_mtime, 'SUCCESS', '')
                return True
            else:
                logging.error(f"[오류] 파일 변환에 실패했습니다. (원인: {reason})")
                upsert_history_record(db_conn, src_path, file_hash, file_mtime, 'FAILED', reason)
                return False
        except Exception as e:
            logging.error(f"[오류] 변환 중 예외가 발생했습니다: {src_path.name}")
            logging.error(traceback.format_exc())
            upsert_history_record(db_conn, src_path, file_hash, file_mtime, 'FAILED', f"변환 중 예외: {e}")
            return False
        finally:
            if hwp:
                hwp.Quit()
            cleanup_spawned_hwp()
    finally:
        if db_conn:
            db_conn.close()

def process_conversion_flow(hwp_files: list[Path], restart_interval: int, output_dir: Path, target_desc: str,
                            progress_callback=None, cancel_event=None):
    """
    수집된 HWP 파일 목록을 대상으로 분류 필터링 및 한글 프로그램 구동 일괄 변환을 처리합니다.
    """
    db_conn = init_db(output_dir)

    # 1단계: 변환 대상 파일 분류
    to_convert = []
    skipped_temp = []
    skipped_zero = []
    skipped_invalid = []
    skipped_already = []
    failed_files = []
    file_metadata = {}

    logging.info("\n[1단계: 변환 대상 파일 필터링 검사]")
    for file_path in hwp_files:
        # 필터링(해시 계산 포함)도 오래 걸릴 수 있으므로 취소 요청 확인
        if cancel_event and cancel_event.is_set():
            logging.info("\n[안내] 사용자가 필터링 단계에서 작업을 취소했습니다.")
            break

        status, skip_reason, file_hash, file_mtime = should_convert(file_path, db_conn)
        file_metadata[file_path] = (file_hash, file_mtime)

        if status is FileStatus.OK:
            to_convert.append(file_path)
        elif status is FileStatus.SKIP_TEMP:
            logging.info(f"[제외 - 임시] {file_path.name} => {skip_reason}")
            skipped_temp.append((file_path, skip_reason))
            upsert_history_record(db_conn, file_path, file_hash, file_mtime, 'FAILED', skip_reason)
        elif status is FileStatus.SKIP_ZERO:
            logging.info(f"[제외 - 0바이트] {file_path.name} => {skip_reason}")
            skipped_zero.append((file_path, skip_reason))
            upsert_history_record(db_conn, file_path, file_hash, file_mtime, 'FAILED', skip_reason)
        elif status is FileStatus.SKIP_INVALID:
            logging.info(f"[제외 - 손상/가짜] {file_path.name} => {skip_reason}")
            skipped_invalid.append((file_path, skip_reason))
            upsert_history_record(db_conn, file_path, file_hash, file_mtime, 'FAILED', skip_reason)
        elif status is FileStatus.SKIP_ALREADY:
            logging.info(f"[건너뜀] {file_path.name} => {skip_reason}")
            skipped_already.append((file_path, skip_reason))
            upsert_history_record(db_conn, file_path, file_hash, file_mtime, 'SUCCESS', 'Skipped (Already converted)')
        elif status is FileStatus.SKIP_LOCKED:
            logging.info(f"[실패 - 잠김] {file_path.name} => {skip_reason}")
            failed_files.append((file_path, skip_reason))
            upsert_history_record(db_conn, file_path, file_hash, file_mtime, 'FAILED', skip_reason)

    # 제외 사유별 카운터 (0건인 사유는 생략 — 2단계 실패 카운터와 동일한 형식)
    skip_parts = [f"{label} {len(lst)}" for label, lst in (
        ("이미 변환", skipped_already),
        ("임시/백업", skipped_temp),
        ("0바이트", skipped_zero),
        ("손상/가짜", skipped_invalid),
        ("잠김 실패", failed_files),
    ) if lst]
    skip_detail = f" ({', '.join(skip_parts)})" if skip_parts else ""
    skipped_count = len(skipped_temp) + len(skipped_zero) + len(skipped_invalid) + len(skipped_already)
    logging.info(f"--- 필터링 완료: 총 {len(hwp_files)}개 중 {len(to_convert)}개 변환 진행, {skipped_count}개 제외{skip_detail}")

    cancelled = bool(cancel_event and cancel_event.is_set())
    if cancelled or not to_convert:
        if cancelled:
            logging.info("작업이 취소되어 변환을 시작하지 않습니다.")
        else:
            logging.info("새로 변환을 실행할 대상 파일이 없습니다.")
        write_report(output_dir, skipped_temp, skipped_zero, skipped_invalid, failed_files, target_desc)
        if db_conn:
            db_conn.close()
        return

    # 2단계: 실제 변환 수행
    logging.info("\n[2단계: 문서 변환 수행]")
    hwp = None
    success_count = 0
    fail_count = len(failed_files)
    convert_fail_count = 0        # 2단계에서 재시도까지 모두 실패한 문서 수 (GUI 실패 카운터용)
    fail_breakdown: dict[str, int] = {}   # 실패 사유 분류별 건수 (예: {"배포용 문서": 2})
    consecutive_fail_count = 0
    processed_in_session = 0

    try:
        hwp = create_hwp_instance()

        for idx, file_path in enumerate(to_convert, start=1):
            # GUI 취소 확인
            if cancel_event and cancel_event.is_set():
                logging.info("\n[안내] 사용자가 변환 작업을 취소했습니다.")
                break

            dest_path = file_path.with_suffix('.hwpx')
            logging.debug(f"[{idx}/{len(to_convert)}] {file_path.name} 변환 중...")

            success = False
            kind = FailureKind.NONE
            category = None
            reason = ""
            try:
                # 지정된 주기(restart_interval)마다 한글 인스턴스를 재시작해 메모리 리셋
                if processed_in_session >= restart_interval:
                    logging.info(f"\n[안내] 메모리 최적화를 위해 백그라운드 한글 프로세스 재시작 중...")
                    hwp = restart_hwp_instance(hwp)
                    processed_in_session = 0

                processed_in_session += 1
                for attempt in range(MAX_RETRIES + 1):
                    success, kind, category, reason = _convert_with_timeout(hwp, file_path, dest_path)
                    if success:
                        break

                    # 암호 잠금, 권한 부족 등 명백한 즉시 실패 원인이면 재시도 생략
                    if kind is FailureKind.FATAL:
                        break

                    if attempt < MAX_RETRIES:
                        logging.warning(f"   => [재시도 {attempt + 1}/{MAX_RETRIES}] {RETRY_DELAY_SECONDS}초 후 재시도합니다... (실패 사유: {reason})")
                        time.sleep(RETRY_DELAY_SECONDS)
                        if kind is FailureKind.TIMEOUT:
                            logging.info("   => [재시도 준비] 타임아웃 발생으로 한글 프로세스 재시작...")
                            hwp = restart_hwp_instance(hwp)
                            processed_in_session = 0
            except Exception as e:
                # 파일 단위 방어: 문서 하나가 한글 프로세스를 크래시시켜도 전체 일괄 변환은 계속 진행
                logging.error(f"[오류] {file_path.name} 처리 중 예기치 못한 예외 발생 (한글 프로세스 이상 추정)")
                logging.error(traceback.format_exc())
                success = False
                kind = FailureKind.TIMEOUT   # 아래 실패 공통 처리에서 프로세스 재시작을 트리거
                category = category or FailureCategory.OTHER
                reason = f"처리 중 예외: {e}"

            if success:
                logging.debug(f"   => 성공: {dest_path.name} (크기: {dest_path.stat().st_size} bytes)")
                success_count += 1
                consecutive_fail_count = 0  # 성공 시 연속 실패 카운트 리셋
                f_hash, f_mtime = file_metadata[file_path]
                upsert_history_record(db_conn, file_path, f_hash, f_mtime, 'SUCCESS', '')
            else:
                failed_files.append((file_path, reason))
                logging.debug(f"   => 실패: {file_path.name} (원인: {reason})")
                fail_count += 1
                convert_fail_count += 1
                cat_label = (category or FailureCategory.OTHER).value
                fail_breakdown[cat_label] = fail_breakdown.get(cat_label, 0) + 1
                consecutive_fail_count += 1  # 실패 시 연속 실패 카운트 증가
                f_hash, f_mtime = file_metadata[file_path]
                upsert_history_record(db_conn, file_path, f_hash, f_mtime, 'FAILED', reason)

                # 타임아웃/프로세스 이상 시 한글 프로세스가 손상되었으므로 재시작
                if kind is FailureKind.TIMEOUT:
                    logging.info("[안내] 한글 프로세스 이상이 감지되어 재시작합니다...")
                    try:
                        hwp = restart_hwp_instance(hwp)
                        processed_in_session = 0
                    except Exception:
                        logging.error("[위험] 한글 프로세스를 재생성하지 못해 일괄 변환을 안전하게 중단합니다.")
                        logging.error(traceback.format_exc())
                        break

                # 서킷 브레이커 작동 검사
                if consecutive_fail_count >= MAX_CONSECUTIVE_FAILURES:
                    logging.error(f"\n[위험] 연속으로 {MAX_CONSECUTIVE_FAILURES}개 파일 변환에 실패하여 작업을 안전하게 강제 중단합니다. (서킷 브레이커 작동)")
                    break

            # 진행률 콜백 (GUI 연동)
            if progress_callback:
                skipped_total = len(skipped_temp) + len(skipped_zero) + len(skipped_invalid) + len(skipped_already)
                progress_callback(idx, len(to_convert), success_count, fail_count, skipped_total,
                                  convert_fail_count, dict(fail_breakdown))
    finally:
        if hwp:
            try:
                hwp.Quit()
            except Exception as e:
                logging.debug(f"hwp.Quit() 실패 (프로세스 강제 정리로 대체): {e}")
        cleanup_spawned_hwp()
        try:
            # 보고서 파일 생성 (변환 중 예외가 발생해도 항상 기록)
            write_report(output_dir, skipped_temp, skipped_zero, skipped_invalid, failed_files, target_desc)
        finally:
            if db_conn:
                db_conn.close()

    logging.info("\n" + "="*40)
    logging.info(f"일괄 변환 작업이 종료되었습니다.")
    logging.info(f"- 이미 변환되어 건너뜀 (보고서 제외): {len(skipped_already)}개")
    logging.info(f"- 필터링으로 건너뜀 (보고서 포함): {len(skipped_temp) + len(skipped_zero) + len(skipped_invalid)}개")
    logging.info(f"- 실제 변환 성공: {success_count}개")
    logging.info(f"- 실제 변환 실패: {fail_count}개")
    if fail_breakdown:
        detail = ", ".join(f"{name} {cnt}건" for name, cnt in fail_breakdown.items())
        logging.info(f"- 실패 사유별: {detail}")
    logging.info("="*40)

def convert_batch(directory: Path, recursive: bool = True, restart_interval: int = DEFAULT_RESTART_INTERVAL,
                  progress_callback=None, cancel_event=None) -> None:
    """
    지정한 디렉토리 내의 HWP 파일을 일괄 변환합니다.
    """
    output_dir = get_output_dir()
    current_date = datetime.now().strftime('%Y-%m-%d')
    log_file = setup_logging(output_dir, f"conversion_{current_date}.log")

    if not directory.is_dir():
        logging.error(f"디렉토리가 아닙니다: {directory}")
        return

    logging.info(f"\n[{directory}] 내에서 HWP 파일 검색을 시작합니다...")
    hwp_files = find_hwp_files(directory, recursive=recursive, cancel_event=cancel_event)

    if cancel_event and cancel_event.is_set():
        logging.info("[안내] 사용자 취소로 변환 작업을 시작하지 않습니다.")
        return

    if not hwp_files:
        logging.info(f"지정한 위치에 HWP 파일이 없습니다: {directory}")
        return

    logging.info(f"\n총 {len(hwp_files)}개의 HWP 파일을 발견했습니다. 검사 및 변환을 시작합니다.")
    logging.info(f"로그 파일 저장 경로: {log_file}")

    process_conversion_flow(hwp_files, restart_interval, output_dir, str(directory),
                            progress_callback=progress_callback, cancel_event=cancel_event)

def run_all_drives(restart_interval: int = DEFAULT_RESTART_INTERVAL,
                   progress_callback=None, cancel_event=None) -> None:
    """
    사용자 PC의 모든 로컬 물리 드라이브를 감지하여 전체 드라이브 내 HWP 파일을 검색하고 일괄 변환합니다.
    이 작업의 로그 및 예외 보고서는 바탕화면의 'hwpx 변환 결과' 폴더에 생성됩니다.
    """
    output_dir = get_output_dir()

    current_date = datetime.now().strftime('%Y-%m-%d')
    log_file = setup_logging(output_dir, f"conversion_{current_date}.log")

    physical_drives = get_physical_drives()
    if not physical_drives:
        logging.error("스캔 및 접근 가능한 로컬 물리 드라이브를 감지하지 못했습니다.")
        return

    logging.info(f"로그 파일 저장 경로: {log_file}")
    drive_names = [d[0] for d in physical_drives]
    logging.info(f"감지된 드라이브 목록: {', '.join(drive_names)}")
    logging.info("모든 로컬 드라이브를 대상으로 백그라운드 탐색을 시작합니다...")

    all_hwp_files = []
    for drive, _ in physical_drives:
        if cancel_event and cancel_event.is_set():
            break
        logging.info(f"\n[{drive}] 드라이브 스캔 중...")
        drive_path = Path(drive)
        hwp_files = find_hwp_files(drive_path, recursive=True, cancel_event=cancel_event)
        logging.info(f" => {len(hwp_files)}개의 HWP 파일 발견")
        all_hwp_files.extend(hwp_files)

    if cancel_event and cancel_event.is_set():
        logging.info("\n[안내] 사용자 취소로 전체 드라이브 스캔을 중단했습니다.")
        return

    if not all_hwp_files:
        logging.info("\n검색된 HWP 파일이 발견되지 않았습니다.")
        write_report(output_dir, [], [], [], [], "전체 드라이브 스캔")
        return

    logging.info(f"\n전체 드라이브 통합 분석 완료: 총 {len(all_hwp_files)}개의 HWP 파일 발견")
    process_conversion_flow(all_hwp_files, restart_interval, output_dir, "전체 드라이브 스캔",
                            progress_callback=progress_callback, cancel_event=cancel_event)

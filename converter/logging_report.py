import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime
from pathlib import Path

class _State:
    """모듈 내부 상태 관리 객체. bare global 변수 대신 사용합니다."""
    def __init__(self):
        self.logging_initialized: bool = False

_state = _State()

def setup_logging(output_dir: Path, filename: str, console: bool = True,
                  extra_handlers: list[logging.Handler] | None = None) -> Path:
    """
    지정한 디렉토리에 로그 시스템을 설정하고 로그 파일 경로를 반환합니다.
    파일 핸들러는 DEBUG 레벨로 개별 파일 성공/실패 상세까지 전량 기록하고,
    콘솔·추가 핸들러는 INFO 이상 요약만 출력합니다.
    이미 초기화된 경우 중복 설정을 방지하고 로그 파일 경로만 반환합니다.
    """
    log_file = output_dir / filename

    # 이미 로깅이 초기화된 경우 파일 경로만 반환 (중복 초기화 방지)
    if _state.logging_initialized:
        return log_file

    logger = logging.getLogger()
    logger.setLevel(logging.DEBUG)

    # 기존에 설정된 핸들러가 있다면 제거 (close()로 파일 디스크립터까지 해제)
    for handler in logger.handlers[:]:
        handler.close()
        logger.removeHandler(handler)

    # 1. 파일 로그 핸들러 설정 (utf-8 인코딩, 최대 5MB, 백업 3개) — 상세 로그 전량 기록
    file_handler = RotatingFileHandler(log_file, mode='a', maxBytes=5*1024*1024, backupCount=3, encoding='utf-8')
    file_handler.setLevel(logging.DEBUG)
    file_formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')
    file_handler.setFormatter(file_formatter)
    logger.addHandler(file_handler)

    # 2. 콘솔 로그 핸들러 설정 (GUI 모드에서는 console=False로 생략)
    if console:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.INFO)
        console_formatter = logging.Formatter('%(message)s')
        console_handler.setFormatter(console_formatter)
        logger.addHandler(console_handler)

    # 3. 호출자 지정 추가 핸들러 (GUI 로그 큐 핸들러 등)
    for handler in extra_handlers or []:
        logger.addHandler(handler)

    _state.logging_initialized = True
    return log_file

def reset_logging() -> None:
    """
    로깅 초기화 상태를 되돌려 setup_logging()의 재실행을 허용합니다.
    (GUI가 실행마다 새 핸들러 구성으로 로깅을 다시 설정할 때 사용)
    """
    _state.logging_initialized = False

def write_report(output_dir: Path, skipped_temp: list[tuple[Path, str]], skipped_zero: list[tuple[Path, str]],
                 skipped_invalid: list[tuple[Path, str]], failed_files: list[tuple[Path, str]], target_desc: str) -> None:
    """
    변환 작업 수행 중 필터링되거나 오류가 발생한 상세 정보 보고서(TXT)를 지정한 출력 폴더에 생성합니다.
    """
    report_file = output_dir / "conversion_report.txt"
    try:
        with open(report_file, 'w', encoding='utf-8') as f:
            f.write("============================================================\n")
            f.write("Hwp to Hwpx 변환 예외 및 오류 보고서\n")
            f.write(f"생성 일시: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"대상 경로: {target_desc}\n")
            f.write("============================================================\n\n")

            f.write(f"[1] 임시/백업 파일 제외 목록 (총 {len(skipped_temp)}개)\n")
            f.write("------------------------------------------------------------\n")
            if skipped_temp:
                for path, reason in skipped_temp:
                    f.write(f"- 파일명: {path.name}\n")
                    f.write(f"  경로: {path}\n")
                    f.write(f"  사유: {reason}\n\n")
            else:
                f.write("제외된 임시/백업 파일이 없습니다.\n\n")

            f.write(f"[2] 0바이트 파일 제외 목록 (총 {len(skipped_zero)}개)\n")
            f.write("------------------------------------------------------------\n")
            if skipped_zero:
                for path, reason in skipped_zero:
                    f.write(f"- 파일명: {path.name}\n")
                    f.write(f"  경로: {path}\n")
                    f.write(f"  사유: {reason}\n\n")
            else:
                f.write("제외된 0바이트 파일이 없습니다.\n\n")

            f.write(f"[3] 손상/유효하지 않은 HWP 파일 제외 목록 (총 {len(skipped_invalid)}개)\n")
            f.write("------------------------------------------------------------\n")
            if skipped_invalid:
                for path, reason in skipped_invalid:
                    f.write(f"- 파일명: {path.name}\n")
                    f.write(f"  경로: {path}\n")
                    f.write(f"  사유: {reason}\n\n")
            else:
                f.write("제외된 손상/유효하지 않은 HWP 파일이 없습니다.\n\n")

            f.write(f"[4] 변환 중 오류 및 실패 목록 (총 {len(failed_files)}개)\n")
            f.write("------------------------------------------------------------\n")
            if failed_files:
                for path, reason in failed_files:
                    f.write(f"- 파일명: {path.name}\n")
                    f.write(f"  경로: {path}\n")
                    f.write(f"  사유: {reason}\n\n")
            else:
                f.write("변환 실패 또는 오류 파일이 없습니다.\n\n")

            f.write("============================================================\n")
            f.write("※ '이미 최신 버전으로 변환됨' 사유로 건너뛴 정상 파일은 본 보고서에서 제외되었습니다.\n")
            f.write("※ 상세 디버깅 이력은 실행일자의 'conversion_YYYY-MM-DD.log' 파일을 확인하십시오.\n")
            f.write("============================================================\n")

        logging.info(f"\n[보고서 생성] 예외 및 오류 보고서가 생성되었습니다\n전체 경로: {report_file}")
    except Exception as e:
        logging.error(f"[오류] 보고서 파일 작성 실패: {e}")

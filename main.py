import sys
import traceback
import ctypes
from pathlib import Path

def _log_fatal_error():
    try:
        err_msg = traceback.format_exc()
        
        # 1. 윈도우 팝업(MessageBox)으로 에러 먼저 표시 (파일 저장 실패 시에도 무조건 뜨게 함)
        short_msg = f"실행 중 치명적 오류가 발생했습니다!\n\n{err_msg[:800]}"
        ctypes.windll.user32.MessageBoxW(0, short_msg, "프로그램 실행 오류", 0x10)
        
        # 2. 바탕화면에 로그 저장 시도
        try:
            desktop = Path.home() / "Desktop"
            with open(desktop / "HWPX_Converter_CrashLog.txt", "w", encoding="utf-8") as f:
                f.write("프로그램 실행 전 치명적인 오류 발생:\n\n")
                f.write(err_msg)
        except Exception:
            pass
    except Exception:
        pass

try:
    import gui
    from hwp_to_hwpx import register_cleanup_handlers
except Exception:
    _log_fatal_error()
    sys.exit(1)

if __name__ == "__main__":
    try:
        register_cleanup_handlers()
        app = gui.App()
        app.mainloop()
    except Exception:
        _log_fatal_error()
        sys.exit(1)

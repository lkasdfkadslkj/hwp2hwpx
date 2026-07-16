"""
HWP → HWPX 변환기 GUI
customtkinter 기반 그래픽 사용자 인터페이스.
hwp_to_hwpx.py의 변환 로직을 그대로 사용하며, GUI 래퍼만 제공합니다.
"""
import os
import threading
import logging
import queue
from pathlib import Path
from datetime import datetime
from tkinter import filedialog, messagebox, TclError

import customtkinter as ctk

# 핵심 변환 모듈 임포트
from converter import (
    convert_batch, run_all_drives, get_output_dir,
    setup_logging, reset_logging, DEFAULT_EXCLUDE_DIRS, register_cleanup_handlers,
    get_hwp_pids, apply_default_format_hwpx
)


# 2단계 변환 중 로그 영역에 표시할 점자 스피너 프레임
SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


# ─── 로깅 핸들러 (로그 → GUI 큐) ─────────────────────────────────────────────

class _GUILogFilter(logging.Filter):
    """
    GUI 로그 영역에 표시할 메시지만 통과시키는 필터.
    개별 파일 성공/건너뜀/내부 상세 로그는 숨기고,
    실패·경고·단계 안내·요약만 표시합니다.
    상세 로그는 로그 파일에 전량 기록됩니다.
    """
    def filter(self, record):
        msg = record.getMessage()

        # 재시도 안내는 GUI에 표시하지 않음 — '실패 문서 n건' 카운터 라인으로 대체
        # (재시도 상세 사유는 파일 로그에 그대로 기록됨)
        if "[재시도" in msg:
            return False

        # WARNING/ERROR 이상은 항상 표시 (실패, 서킷브레이커 등)
        if record.levelno >= logging.WARNING:
            return True

        stripped = msg.lstrip()

        # 개별 파일 변환 상세 메시지 숨기기
        if stripped.startswith('[') and '변환 중...' in msg:
            return False                           # [1/1024] xxx.hwp 변환 중...
        if '=> 성공' in msg:
            return False                           # => 성공: xxx.hwpx (크기: ...)
        if '현재 열린 문서' in msg:
            return False                           # 현재 열린 문서 경로 (hwp.Path)
        if stripped.startswith(('[건너뜀]', '[제외')):
            return False                           # [건너뜀], [제외 - 임시], [제외 - 0바이트]
        if 'PID:' in msg:
            return False                           # 프로세스 PID 내부 상세

        # 나머지 INFO 메시지는 표시 (단계 안내, 요약, 보고서 등)
        return True


class _QueueHandler(logging.Handler):
    """로그 메시지를 큐에 넣어 GUI 스레드에서 안전하게 소비할 수 있게 합니다."""
    def __init__(self, log_queue: queue.Queue):
        super().__init__()
        self.log_queue = log_queue

    def emit(self, record):
        try:
            self.log_queue.put_nowait(self.format(record))
        except Exception:
            pass


# ─── 메인 앱 ──────────────────────────────────────────────────────────────────

class App(ctk.CTk):
    def __init__(self):
        super().__init__()

        # ── 윈도우 기본 설정 ──
        self.title("HWP → HWPX 변환기")
        self.geometry("780x640")
        self.minsize(650, 550)
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        # ── 내부 상태 ──
        self.cancel_event = threading.Event()
        self.log_queue: queue.Queue = queue.Queue()
        self.is_converting = False
        self.is_applying_settings = False   # 기본 확장자(HWPX) 설정 적용 스레드 동작 여부
        self._status_line = None    # 스피너/실패 카운터 블록의 시작 라인 번호 (None이면 비활성)
        self._spinner_frame = 0
        self._fail_count = 0
        self._fail_breakdown = {}   # 실패 사유 분류별 건수 (예: {"배포용 문서": 2})

        # ── UI 구성 ──
        self._build_ui()

        # ── 창 닫기(X) 처리: 변환 중이면 확인 후 종료 ──
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # ── 로그 큐 폴링 시작 ──
        self._poll_log_queue()

    # ═════════════════════════════════════════════════════════════════════════
    #  UI 빌드
    # ═════════════════════════════════════════════════════════════════════════

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(5, weight=1)          # 로그 영역이 늘어남

        # ── 타이틀 ──
        title = ctk.CTkLabel(self, text="HWP → HWPX 변환기",
                             font=ctk.CTkFont(size=24, weight="bold"))
        title.grid(row=0, column=0, padx=20, pady=(20, 5))

        # ── 모드 선택 프레임 ──
        mode_frame = ctk.CTkFrame(self)
        mode_frame.grid(row=1, column=0, padx=20, pady=5, sticky="ew")
        mode_frame.grid_columnconfigure(3, weight=1)

        self.mode_var = ctk.StringVar(value="all_drives")

        ctk.CTkLabel(mode_frame, text="변환 모드:",
                     font=ctk.CTkFont(size=14)
                     ).grid(row=0, column=0, padx=(15, 10), pady=10)

        ctk.CTkRadioButton(mode_frame, text="전체 드라이브",
                           variable=self.mode_var, value="all_drives",
                           command=self._on_mode_change
                           ).grid(row=0, column=1, padx=5, pady=10)

        ctk.CTkRadioButton(mode_frame, text="폴더 선택",
                           variable=self.mode_var, value="folder",
                           command=self._on_mode_change
                           ).grid(row=0, column=2, padx=5, pady=10)

        self.hwpx_default_button = ctk.CTkButton(
            mode_frame, text="기본 확장자를 hwpx로 설정", width=175, height=28,
            fg_color="transparent", border_width=1,
            text_color=("gray10", "gray90"),
            command=self._set_hwpx_default)
        self.hwpx_default_button.grid(row=0, column=3, padx=(10, 0), pady=10, sticky="e")

        ctk.CTkButton(mode_frame, text="ℹ  실행 전 안내", width=130, height=28,
                      fg_color="transparent", border_width=1,
                      text_color=("gray10", "gray90"),
                      command=self._show_info_popup
                      ).grid(row=0, column=4, padx=(10, 15), pady=10)

        # ── 경로 선택 프레임 ──
        self.path_frame = ctk.CTkFrame(self)
        self.path_frame.grid(row=2, column=0, padx=20, pady=5, sticky="ew")
        self.path_frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(self.path_frame, text="대상 경로:",
                     font=ctk.CTkFont(size=14)
                     ).grid(row=0, column=0, padx=(15, 10), pady=10)

        self.path_entry = ctk.CTkEntry(self.path_frame,
                                       placeholder_text="변환할 폴더를 선택하세요...")
        self.path_entry.grid(row=0, column=1, padx=5, pady=10, sticky="ew")

        ctk.CTkButton(self.path_frame, text="찾기", width=70,
                      command=self._browse_folder
                      ).grid(row=0, column=2, padx=(5, 15), pady=10)

        self.recursive_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(self.path_frame, text="하위 폴더 포함",
                        variable=self.recursive_var
                        ).grid(row=1, column=1, padx=5, pady=(0, 10), sticky="w")

        # ── 시작/중지 버튼 ──
        self.start_button = ctk.CTkButton(
            self, text="▶  변환 시작", height=45,
            font=ctk.CTkFont(size=16, weight="bold"),
            command=self._toggle_conversion)
        self.start_button.grid(row=3, column=0, padx=20, pady=10, sticky="ew")

        # ── 프로그래스 영역 ──
        progress_frame = ctk.CTkFrame(self)
        progress_frame.grid(row=4, column=0, padx=20, pady=5, sticky="ew")
        progress_frame.grid_columnconfigure(0, weight=1)

        self.progress_bar = ctk.CTkProgressBar(progress_frame)
        self.progress_bar.grid(row=0, column=0, padx=15, pady=(10, 5), sticky="ew")
        self.progress_bar.set(0)

        self.progress_label = ctk.CTkLabel(progress_frame, text="대기 중",
                                           font=ctk.CTkFont(size=12))
        self.progress_label.grid(row=1, column=0, padx=15, pady=(0, 5))

        self.stats_label = ctk.CTkLabel(
            progress_frame,
            text="성공: 0  │  실패: 0  │  건너뜀: 0",
            font=ctk.CTkFont(size=13))
        self.stats_label.grid(row=2, column=0, padx=15, pady=(0, 5))

        self.timer_label = ctk.CTkLabel(progress_frame, text="소요 시간: 00:00:00",
                                        font=ctk.CTkFont(size=12), text_color="gray60")
        self.timer_label.grid(row=3, column=0, padx=15, pady=(0, 10))

        # ── 결과 바로가기 버튼 (변환 완료 후에만 표시) ──
        self.result_buttons_frame = ctk.CTkFrame(progress_frame, fg_color="transparent")
        self.result_buttons_frame.grid(row=4, column=0, pady=(0, 10))
        ctk.CTkButton(self.result_buttons_frame, text="📂  결과 폴더 열기",
                      width=150, height=28, command=self._open_result_folder
                      ).pack(side="left", padx=5)
        ctk.CTkButton(self.result_buttons_frame, text="📄  보고서 열기",
                      width=150, height=28, command=self._open_report
                      ).pack(side="left", padx=5)
        self.result_buttons_frame.grid_remove()

        # ── 로그 텍스트박스 ──
        self.log_textbox = ctk.CTkTextbox(
            self, font=ctk.CTkFont(family="Consolas", size=12),
            state="disabled", wrap="word")
        self.log_textbox.grid(row=5, column=0, padx=20, pady=(5, 20), sticky="nsew")
        
        # 기본 모드 UI 상태 동기화
        self._on_mode_change()

    # ═════════════════════════════════════════════════════════════════════════
    #  이벤트 핸들러
    # ═════════════════════════════════════════════════════════════════════════

    def _on_mode_change(self):
        """변환 모드 전환 시 경로 선택 프레임 표시/숨김."""
        if self.mode_var.get() == "all_drives":
            self.path_frame.grid_remove()
        else:
            self.path_frame.grid()

    def _browse_folder(self):
        folder = filedialog.askdirectory(title="변환할 폴더 선택")
        if folder:
            self.path_entry.delete(0, "end")
            self.path_entry.insert(0, folder)

    def _show_info_popup(self):
        """실행 전 안내 팝업 (블랙리스트 폴더 목록)."""
        popup = ctk.CTkToplevel(self)
        popup.title("실행 전 안내")
        popup.geometry("520x440")
        popup.transient(self)
        popup.grab_set()
        popup.after(50, lambda: popup.focus())

        # 부모 창 중앙에 배치
        popup.after(10, lambda: popup.geometry(
            f"+{self.winfo_x() + self.winfo_width() // 2 - 260}+"
            f"{self.winfo_y() + self.winfo_height() // 2 - 220}"))

        ctk.CTkLabel(popup, text="📋  실행 전 안내",
                     font=ctk.CTkFont(size=18, weight="bold")
                     ).pack(padx=20, pady=(20, 10))

        # 안내 내용 구성
        lines = [
            "탐색 속도 향상을 위해 다음 폴더들은 스캔 대상에서",
            "자동으로 제외됩니다:\n",
        ]
        for name in sorted(DEFAULT_EXCLUDE_DIRS):
            lines.append(f"  •  {name}")
        lines.append("")
        lines.append("위 폴더들은 시스템, 라이브러리, 임시 파일 등이 위치하는")
        lines.append("디렉토리로, HWP 문서가 포함되어 있을 가능성이 매우 낮습니다.")

        textbox = ctk.CTkTextbox(popup, font=ctk.CTkFont(size=13), wrap="word")
        textbox.pack(padx=20, pady=10, fill="both", expand=True)
        textbox.insert("1.0", "\n".join(lines))
        textbox.configure(state="disabled")

        ctk.CTkButton(popup, text="확인", width=100,
                      command=popup.destroy
                      ).pack(padx=20, pady=(5, 20))

    # ═════════════════════════════════════════════════════════════════════════
    #  기본 저장 형식(HWPX) 설정
    # ═════════════════════════════════════════════════════════════════════════

    def _set_hwpx_default(self):
        """한글의 기본 저장 형식을 HWPX로 설정합니다 (변환 작업 중에는 사용 불가)."""
        if self.is_converting:
            self._show_error("변환 작업 중에는 설정을 변경할 수 없습니다.\n변환이 끝난 후 다시 시도해주세요.")
            return

        # 한글 실행 중 설정을 바꾸면 열려 있던 창이 종료될 때 기존 설정으로 덮어쓰므로 차단
        if get_hwp_pids():
            self._show_error("한글 프로그램이 실행 중입니다.\n열려 있는 한글을 모두 종료한 후\n다시 시도해주세요.")
            return

        # 설정 파일이 없는 PC에서는 한글을 1회 실행-종료하므로 백그라운드 스레드에서 수행
        # (적용 중 변환 시작을 막기 위해 시작 버튼도 함께 비활성화)
        self.is_applying_settings = True
        self.hwpx_default_button.configure(state="disabled", text="설정 적용 중...")
        self.start_button.configure(state="disabled")
        threading.Thread(target=self._run_set_hwpx_default, daemon=True).start()

    def _run_set_hwpx_default(self):
        """백그라운드 스레드에서 기본 저장 형식 설정을 수행합니다."""
        try:
            result = apply_default_format_hwpx()
        except Exception:
            result = False
        try:
            self.after(0, self._on_set_hwpx_default_done, result)
        except (TclError, RuntimeError):
            pass  # 창이 닫히는 중이면 결과 표시 생략 (mainloop 종료 후 after 호출 불가)

    def _on_set_hwpx_default_done(self, result: bool):
        """설정 적용 완료 후 UI 상태를 원복하고 결과를 알립니다."""
        self.is_applying_settings = False
        try:
            self.hwpx_default_button.configure(state="normal", text="기본 확장자를 hwpx로 설정")
            self.start_button.configure(state="normal")
        except TclError:
            return  # 창이 닫히는 중이면 결과 표시 생략
        if result:
            # 적용 도중 사용자가 한글을 새로 실행했다면, 그 한글이 종료될 때
            # 이전 설정으로 덮어쓸 수 있으므로 성공 대신 경고로 안내
            if get_hwp_pids():
                self._show_error("설정은 적용되었지만, 적용 중에 실행된\n"
                                 "한글이 있습니다. 그 한글을 닫으면 설정이\n"
                                 "되돌아갈 수 있으니 종료 후 다시 적용해주세요.")
            else:
                self._show_error("한글의 기본 저장 형식이\nHWPX로 설정되었습니다.")
        else:
            self._show_error("기본 확장자 설정에 실패했습니다.\n한글 설치 여부를 확인해주세요.")

    # ═════════════════════════════════════════════════════════════════════════
    #  변환 실행/중지
    # ═════════════════════════════════════════════════════════════════════════

    def _toggle_conversion(self):
        # 빠른 더블클릭으로 인한 중복 실행 방지: 진입 즉시 버튼 비활성화
        self.start_button.configure(state="disabled")
        if self.is_converting:
            # 중지 요청 — 버튼은 _on_conversion_done()에서 다시 활성화됨
            self._stop_conversion()
        else:
            self._start_conversion()
            # 시작(또는 검증 실패) 후에는 중지 버튼으로 쓸 수 있도록 재활성화
            self.start_button.configure(state="normal")

    def _start_conversion(self):
        # 입력 검증
        if self.mode_var.get() == "folder":
            path = self.path_entry.get().strip()
            if not path:
                self._show_error("대상 경로를 선택해주세요.")
                return
            if not Path(path).is_dir():
                self._show_error("유효한 폴더 경로가 아닙니다.")
                return

        # 상태 초기화
        self.is_converting = True
        # 이전 변환 스레드가 아직 종료 중일 수 있으므로 clear() 대신 새 Event를 생성
        # (같은 객체를 clear()하면 이전 스레드에 보낸 취소 신호까지 해제됨)
        self.cancel_event = threading.Event()
        self.start_button.configure(text="■  변환 중지",
                                    fg_color="#c0392b", hover_color="#e74c3c")
        # 변환 중에는 기본 저장 형식 설정 변경 금지 (한글 종료 시 설정이 덮어써짐)
        self.hwpx_default_button.configure(state="disabled")
        self.log_textbox.configure(state="normal")
        self.log_textbox.delete("1.0", "end")
        self.log_textbox.configure(state="disabled")
        self._status_line = None
        self._spinner_frame = 0
        self._fail_count = 0
        self._fail_breakdown = {}
        self.result_buttons_frame.grid_remove()
        self.progress_bar.set(0)
        self.progress_label.configure(text="파일 검색 및 필터링 중...")
        self.stats_label.configure(text="성공: 0  │  실패: 0  │  건너뜀: 0")
        self.timer_label.configure(text="소요 시간: 00:00:00")

        import time
        self.start_time = time.time()
        self.total_files = 0
        self.current_idx = 0
        self.file_start_time = time.time()
        
        self._update_timer()

        # 백그라운드 스레드 시작
        thread = threading.Thread(target=self._run_conversion, daemon=True)
        thread.start()

    def _stop_conversion(self):
        self.cancel_event.set()
        self.start_button.configure(text="중지 중...", state="disabled")

    def _run_conversion(self):
        """백그라운드 스레드에서 실행되는 변환 작업."""
        try:
            self._setup_conversion_logging()

            mode = self.mode_var.get()
            if mode == "folder":
                path = Path(self.path_entry.get().strip())
                convert_batch(path, recursive=self.recursive_var.get(),
                              progress_callback=self._on_progress,
                              cancel_event=self.cancel_event)
            else:
                run_all_drives(progress_callback=self._on_progress,
                               cancel_event=self.cancel_event)
        except Exception as e:
            logging.error(f"[오류] 변환 중 치명적 오류: {e}")
        finally:
            self.after(0, self._on_conversion_done)

    # ═════════════════════════════════════════════════════════════════════════
    #  로깅 & 진행률
    # ═════════════════════════════════════════════════════════════════════════

    def _setup_conversion_logging(self):
        """변환 작업용 로깅을 설정합니다 (파일 + GUI 큐 핸들러)."""
        output_dir = get_output_dir()

        # 로깅 상태 리셋 → 실행마다 새 큐 핸들러를 부착할 수 있도록 setup_logging 재실행 허용
        reset_logging()

        # GUI 큐 핸들러 (INFO 이상 + 필터 적용, 상세 로그는 파일에만 기록)
        queue_handler = _QueueHandler(self.log_queue)
        queue_handler.setLevel(logging.INFO)
        queue_handler.setFormatter(logging.Formatter("%(message)s"))
        queue_handler.addFilter(_GUILogFilter())

        # 파일 핸들러(DEBUG, 5MB 회전) 구성은 setup_logging에 일원화 (GUI 모드는 콘솔 없음)
        setup_logging(output_dir, f"conversion_{datetime.now().strftime('%Y-%m-%d')}.log",
                      console=False, extra_handlers=[queue_handler])

    def _poll_log_queue(self):
        """100ms 주기로 로그 큐를 읽어 텍스트박스에 표시합니다."""
        try:
            inserted = False
            while True:
                try:
                    msg = self.log_queue.get_nowait()
                except queue.Empty:
                    break
                if not inserted:
                    # 읽기 전용 텍스트박스를 삽입 동안만 편집 가능 상태로 전환
                    self.log_textbox.configure(state="normal")
                    inserted = True
                self._append_log_line(msg)
                # 2단계 시작 메시지가 나타나면 스피너 + 실패 카운터 블록 생성
                if self._status_line is None and "[2단계" in msg:
                    self._create_status_block()
            if inserted:
                self.log_textbox.configure(state="disabled")
            self.after(100, self._poll_log_queue)
        except TclError:
            pass  # 창이 닫히는 중이면 폴링 루프 종료

    def _append_log_line(self, msg: str):
        """로그 한 줄을 추가합니다. 상태 블록이 활성화되어 있으면 블록 위에 삽입합니다."""
        if self._status_line is not None:
            self.log_textbox.insert(f"{self._status_line}.0", msg + "\n")
            self._status_line += msg.count("\n") + 1
        else:
            self.log_textbox.insert("end", msg + "\n")
        self.log_textbox.see("end")

    def _fail_line_text(self) -> str:
        """실패 카운터 문구를 만듭니다. 예: '실패 문서 3건 (배포용 문서 2, 암호 문서 1)'"""
        text = f"실패 문서 {self._fail_count}건"
        if self._fail_breakdown:
            detail = ", ".join(f"{name} {cnt}" for name, cnt in self._fail_breakdown.items())
            text += f" ({detail})"
        return text

    def _create_status_block(self):
        """로그 맨 아래에 '스피너 + 실패 카운터' 상태 라인(한 줄)을 생성합니다 (2단계 시작 시)."""
        self._spinner_frame = 0
        self._fail_count = 0
        self._fail_breakdown = {}
        self._status_line = int(self.log_textbox.index("end-1c").split(".")[0])
        self.log_textbox.insert("end", f"--- {SPINNER_FRAMES[0]} {self._fail_line_text()}\n")
        self.log_textbox.see("end")
        self._animate_spinner()

    def _redraw_status_line(self):
        """상태 라인 전체('⠙ 실패 문서 n건 (...)')를 같은 자리에서 다시 그립니다."""
        line = self._status_line
        self.log_textbox.configure(state="normal")
        self.log_textbox.delete(f"{line}.0", f"{line}.end")
        self.log_textbox.insert(
            f"{line}.0",
            f"--- {SPINNER_FRAMES[self._spinner_frame]} {self._fail_line_text()}")
        self.log_textbox.configure(state="disabled")

    def _animate_spinner(self):
        """점자 스피너를 같은 자리에서 회전시킵니다 (120ms 간격)."""
        if self._status_line is None or not self.is_converting:
            return
        try:
            self._spinner_frame = (self._spinner_frame + 1) % len(SPINNER_FRAMES)
            self._redraw_status_line()
            self.after(120, self._animate_spinner)
        except TclError:
            pass  # 창이 닫히는 중이면 애니메이션 종료

    def _update_fail_line(self, convert_fail: int, fail_breakdown: dict = None):
        """실패 카운터를 새 줄 추가 없이 상태 라인에서 갱신합니다."""
        if self._status_line is None or convert_fail == self._fail_count:
            return
        self._fail_count = convert_fail
        self._fail_breakdown = fail_breakdown or {}
        try:
            self._redraw_status_line()
        except TclError:
            pass

    def _on_progress(self, current: int, total: int, success: int, fail: int, skipped: int,
                     convert_fail: int = 0, fail_breakdown: dict = None):
        """process_conversion_flow에서 호출되는 진행률 콜백 (백그라운드 스레드)."""
        self.after(0, self._update_progress, current, total, success, fail, skipped,
                   convert_fail, fail_breakdown)

    def _update_progress(self, current: int, total: int, success: int, fail: int, skipped: int,
                         convert_fail: int = 0, fail_breakdown: dict = None):
        """메인 스레드에서 UI를 갱신합니다."""
        import time
        self.total_files = total
        self.current_idx = current
        self.file_start_time = time.time()  # 개별 파일 변환 시작 시간 리셋

        self._update_fail_line(convert_fail, fail_breakdown)
        self.stats_label.configure(text=f"성공: {success}  │  실패: {fail}  │  건너뜀: {skipped}")
        if total > 0:
            pct = int((current / total) * 100)
            self.progress_label.configure(text=f"변환 진행 중... {pct}% ({current}/{total})")
            self.progress_bar.set(current / total)

    def _update_timer(self):
        if not getattr(self, 'is_converting', False):
            return

        import time
        import math

        try:
            # 전체 소요 시간 업데이트
            elapsed = int(time.time() - self.start_time)
            m, s = divmod(elapsed, 60)
            h, m = divmod(m, 60)
            self.timer_label.configure(text=f"소요 시간: {h:02d}:{m:02d}:{s:02d}")

            # 프로그래스 바 스무딩 (현재 파일의 변환 진행률을 가상으로 채움)
            if self.total_files > 0 and self.current_idx < self.total_files:
                base = self.current_idx / self.total_files
                target = (self.current_idx + 1) / self.total_files
                file_elapsed = time.time() - self.file_start_time

                # 7초를 기준으로 0% -> 63% -> 95% 등으로 천천히 증가
                chunk_progress = 1.0 - math.exp(-file_elapsed / 7.0)

                # 다음 목표치의 최대 95%까지만 가짜로 채움 (진짜 완료되면 100% 됨)
                current_p = base + (target - base) * chunk_progress * 0.95
                self.progress_bar.set(current_p)

            self.after(100, self._update_timer)
        except TclError:
            pass  # 창이 닫히는 중이면 타이머 루프 종료

    def _on_conversion_done(self):
        """변환 완료/중지 시 UI 상태를 원복합니다."""
        self.is_converting = False

        # 상태 라인에서 스피너 문자만 제거하고 실패 카운터는 기록으로 남김
        if self._status_line is not None:
            try:
                line = self._status_line
                self.log_textbox.configure(state="normal")
                self.log_textbox.delete(f"{line}.0", f"{line}.end")
                self.log_textbox.insert(f"{line}.0", f"--- {self._fail_line_text()}")
                self.log_textbox.configure(state="disabled")
            except TclError:
                pass
            self._status_line = None
        self.start_button.configure(
            text="▶  변환 시작",
            fg_color=("#3a7ebf", "#1f538d"),
            hover_color=("#325882", "#14375e"),
            state="normal")
        self.hwpx_default_button.configure(state="normal")

        if self.cancel_event.is_set():
            self.progress_label.configure(text="사용자에 의해 중지됨")
        else:
            current = self.progress_label.cget("text")
            if "필터링" in current or current == "대기 중":
                self.progress_label.configure(text="변환 대상 파일 없음")
            else:
                self.progress_label.configure(text="✅  변환 완료")
            # 스무딩으로 95%에 머문 프로그래스 바를 완료 상태로 채움
            self.progress_bar.set(1.0)

        # 결과 폴더/보고서 바로가기 버튼 표시
        self.result_buttons_frame.grid()

    def _on_close(self):
        """창 닫기(X) 요청 처리. 변환 중이면 사용자 확인 후 중지하고 종료합니다."""
        if self.is_converting:
            if not messagebox.askyesno(
                    "종료 확인",
                    "변환이 진행 중입니다.\n변환을 중지하고 프로그램을 종료하시겠습니까?",
                    parent=self):
                return
            self.cancel_event.set()
        # 기본 확장자 설정 적용 중에 종료하면 백그라운드 한글 프로세스가 남을 수 있으므로 확인
        if self.is_applying_settings:
            if not messagebox.askyesno(
                    "종료 확인",
                    "기본 확장자 설정을 적용하는 중입니다.\n"
                    "지금 종료하면 백그라운드 한글 프로세스가 남을 수 있습니다.\n"
                    "그래도 지금 종료하시겠습니까?",
                    parent=self):
                return
        self.destroy()

    # ═════════════════════════════════════════════════════════════════════════
    #  유틸리티
    # ═════════════════════════════════════════════════════════════════════════

    def _open_result_folder(self):
        """바탕화면의 'hwpx 변환 결과' 폴더를 탐색기로 엽니다."""
        try:
            os.startfile(get_output_dir())
        except Exception as e:
            self._show_error(f"폴더를 열 수 없습니다: {e}")

    def _open_report(self):
        """예외 및 오류 보고서(TXT)를 기본 편집기로 엽니다."""
        report = get_output_dir() / "conversion_report.txt"
        if not report.exists():
            self._show_error("보고서 파일이 아직 생성되지 않았습니다.")
            return
        try:
            os.startfile(report)
        except Exception as e:
            self._show_error(f"보고서를 열 수 없습니다: {e}")

    def _show_error(self, message: str):
        """간단한 오류 팝업을 표시합니다."""
        popup = ctk.CTkToplevel(self)
        popup.title("알림")
        popup.geometry("360x150")
        popup.transient(self)
        popup.grab_set()
        popup.after(50, lambda: popup.focus())

        popup.after(10, lambda: popup.geometry(
            f"+{self.winfo_x() + self.winfo_width() // 2 - 180}+"
            f"{self.winfo_y() + self.winfo_height() // 2 - 75}"))

        ctk.CTkLabel(popup, text=message,
                     font=ctk.CTkFont(size=14)
                     ).pack(padx=20, pady=(30, 15))

        ctk.CTkButton(popup, text="확인", width=80,
                      command=popup.destroy
                      ).pack(pady=(0, 20))


# ─── 진입점 ───────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    register_cleanup_handlers()
    app = App()
    app.mainloop()

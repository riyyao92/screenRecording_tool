import os
import sys
import time
import ctypes
import shutil
import wave
import tempfile
import threading
import subprocess
import warnings
from ctypes import wintypes
from datetime import datetime

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import numpy as np
import cv2
import mss
import mss.tools

warnings.filterwarnings("ignore", module="soundcard")

try:
    import soundcard as sc
    SC_OK = True
except Exception:
    sc = None
    SC_OK = False

try:
    import imageio_ffmpeg
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG = None

IS_WIN = sys.platform == "win32"

# 高DPI下获取真实像素坐标，必须在创建窗口前设置
if IS_WIN:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

RESOLUTIONS = {
    "720p (1280×720)": (1280, 720),
    "1080p (1920×1080)": (1920, 1080),
}
FPS_OPTIONS = [15, 24, 30, 60]
SOURCE_OPTIONS = ["整个屏幕", "指定窗口", "框选区域"]


# ---------------- Windows 窗口相关（ctypes，无需额外依赖） ----------------
if IS_WIN:
    user32 = ctypes.windll.user32
    dwmapi = ctypes.windll.dwmapi
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def get_window_rect(hwnd):
    """返回窗口可见边框的矩形（去掉Win10的隐形阴影边框）"""
    rect = wintypes.RECT()
    DWMWA_EXTENDED_FRAME_BOUNDS = 9
    hr = dwmapi.DwmGetWindowAttribute(
        wintypes.HWND(hwnd), DWMWA_EXTENDED_FRAME_BOUNDS,
        ctypes.byref(rect), ctypes.sizeof(rect))
    if hr != 0:
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w < 100 or h < 100:
        return None
    return {"left": rect.left, "top": rect.top, "width": w, "height": h}


def list_windows(exclude_title=""):
    result = []
    if not IS_WIN:
        return result

    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length == 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
        if title and title != exclude_title and get_window_rect(hwnd):
            result.append((title, hwnd))
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    return result


def window_region_getter(hwnd):
    """每帧重新获取窗口位置，窗口移动/缩放时录制区域自动跟随"""
    def getter():
        if not user32.IsWindow(hwnd) or user32.IsIconic(hwnd):
            return None
        return get_window_rect(hwnd)
    return getter


# ---------------- 工具函数 ----------------
def default_dir():
    d = os.path.join(os.path.expanduser("~"), "Documents", "ScreenTool")
    os.makedirs(d, exist_ok=True)
    return d


def timestamp():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def letterbox(frame, W, H):
    """等比缩放到 W×H，不足部分填黑边"""
    h, w = frame.shape[:2]
    scale = min(W / w, H / h)
    nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
    interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
    resized = cv2.resize(frame, (nw, nh), interpolation=interp)
    canvas = np.zeros((H, W, 3), dtype=np.uint8)
    ox, oy = (W - nw) // 2, (H - nh) // 2
    canvas[oy:oy + nh, ox:ox + nw] = resized
    return canvas


# ---------------- 视频录制 ----------------
class VideoRecorder:
    """后台线程：按 get_region() 获取区域 -> 抓屏 -> 缩放 -> 写入临时视频（无声）"""

    def __init__(self, get_region, res_key, fps, out_path):
        self.get_region = get_region
        self.W, self.H = RESOLUTIONS[res_key]
        self.fps = fps
        self.out_path = out_path
        self.running = False
        self.thread = None
        self.error = None

    def start(self):
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join()

    def _run(self):
        try:
            writer = cv2.VideoWriter(self.out_path, cv2.VideoWriter_fourcc(*"mp4v"),
                                     self.fps, (self.W, self.H))
            interval = 1.0 / self.fps
            last = None
            with mss.mss() as sct:           # mss 必须在录制线程内创建
                while self.running:
                    t0 = time.time()
                    region = self.get_region()
                    if region:
                        last = region
                    if last is not None:
                        try:
                            img = np.asarray(sct.grab(last))
                            frame = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
                            writer.write(letterbox(frame, self.W, self.H))
                        except Exception:
                            pass
                    spent = time.time() - t0
                    if spent < interval:
                        time.sleep(interval - spent)
            writer.release()
        except Exception as e:
            self.error = str(e)


# ---------------- 音频录制 ----------------
class AudioRecorder:
    """录制系统声音（WASAPI Loopback）和/或麦克风，最后混音保存为 WAV"""
    RATE = 48000
    BLOCK = 4800  # 0.1 秒

    def __init__(self, use_system, use_mic):
        self.use_system = use_system
        self.use_mic = use_mic
        self.buffers = {}
        self.threads = []
        self.errors = []
        self.running = False

    def start(self):
        self.running = True
        if self.use_system:
            self._spawn("system", self._get_loopback)
        if self.use_mic:
            self._spawn("mic", self._get_mic)

    def stop(self):
        self.running = False
        for t in self.threads:
            t.join(timeout=3)

    def _spawn(self, key, getter):
        self.buffers[key] = []
        t = threading.Thread(target=self._loop, args=(key, getter), daemon=True)
        t.start()
        self.threads.append(t)

    @staticmethod
    def _get_loopback():
        spk = sc.default_speaker()
        return sc.get_microphone(id=str(spk.name), include_loopback=True)

    @staticmethod
    def _get_mic():
        return sc.default_microphone()

    @staticmethod
    def _to_stereo(data):
        data = np.asarray(data, dtype=np.float32)
        if data.ndim == 1:
            data = data[:, None]
        if data.shape[1] == 1:
            data = np.repeat(data, 2, axis=1)
        elif data.shape[1] > 2:
            data = data[:, :2]
        return data

    def _loop(self, key, getter):
        try:
            dev = getter()
            with dev.recorder(samplerate=self.RATE) as rec:
                while self.running:
                    data = rec.record(numframes=self.BLOCK)
                    self.buffers[key].append(self._to_stereo(data))
        except Exception as e:
            self.errors.append(f"{key}: {e}")

    def save_wav(self, path):
        arrays = [np.concatenate(b) for b in self.buffers.values() if b]
        if not arrays:
            return False
        n = max(len(a) for a in arrays)
        mix = np.zeros((n, 2), dtype=np.float32)
        for a in arrays:
            mix[:len(a)] += a
        pcm = (np.clip(mix, -1.0, 1.0) * 32767).astype(np.int16)
        with wave.open(path, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(self.RATE)
            wf.writeframes(pcm.tobytes())
        return True


# ---------------- 合并音视频 ----------------
def mux(video_tmp, audio_tmp, out_path):
    if FFMPEG is None:
        raise RuntimeError("未找到 ffmpeg，请确认已安装 imageio-ffmpeg")
    cmd = [FFMPEG, "-y", "-loglevel", "error", "-i", video_tmp]
    if audio_tmp:
        cmd += ["-i", audio_tmp, "-map", "0:v:0", "-map", "1:a:0",
                "-c:a", "aac", "-b:a", "192k", "-shortest"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path]
    flags = subprocess.CREATE_NO_WINDOW if IS_WIN else 0
    r = subprocess.run(cmd, capture_output=True, text=True, creationflags=flags)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-500:] or "ffmpeg 合成失败")


# ---------------- 界面 ----------------
class App:
    def __init__(self, root):
        self.root = root
        root.title("截图 & 录屏工具")
        root.resizable(False, False)

        with mss.mss() as sct:
            self.virtual = sct.monitors[0]     # 所有显示器合并的虚拟屏幕
            self.monitors = sct.monitors[1:]

        self.out_dir = tk.StringVar(value=default_dir())
        self.res_var = tk.StringVar(value=list(RESOLUTIONS)[1])
        self.fps_var = tk.IntVar(value=30)
        self.sys_audio = tk.BooleanVar(value=True)
        self.mic_audio = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="就绪")
        self.time_var = tk.StringVar(value="00:00:00")

        self.win_hwnds = []
        self.region = None
        self.vrec = None
        self.arec = None
        self.rec_start = None
        self.tmp_dir = None

        self._build_ui()
        self._update_source_ui()
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_ui(self):
        pad = {"padx": 8, "pady": 4}
        f = ttk.Frame(self.root, padding=12)
        f.grid()

        # 录制来源
        ttk.Label(f, text="录制来源:").grid(row=0, column=0, sticky="e", **pad)
        self.src_box = ttk.Combobox(f, values=SOURCE_OPTIONS, state="readonly", width=28)
        self.src_box.current(0)
        self.src_box.grid(row=0, column=1, columnspan=2, sticky="w", **pad)
        self.src_box.bind("<<ComboboxSelected>>", lambda e: self._update_source_ui())

        # 显示器
        ttk.Label(f, text="显示器:").grid(row=1, column=0, sticky="e", **pad)
        names = [f"屏幕{i+1}  {m['width']}×{m['height']}" for i, m in enumerate(self.monitors)]
        self.mon_box = ttk.Combobox(f, values=names, state="readonly", width=28)
        self.mon_box.current(0)
        self.mon_box.grid(row=1, column=1, columnspan=2, sticky="w", **pad)

        # 指定窗口
        ttk.Label(f, text="窗口:").grid(row=2, column=0, sticky="e", **pad)
        self.win_box = ttk.Combobox(f, state="readonly", width=28)
        self.win_box.grid(row=2, column=1, sticky="w", **pad)
        self.refresh_btn = ttk.Button(f, text="刷新", width=6, command=self.refresh_windows)
        self.refresh_btn.grid(row=2, column=2, sticky="w", **pad)

        # 框选区域
        ttk.Label(f, text="区域:").grid(row=3, column=0, sticky="e", **pad)
        rf = ttk.Frame(f)
        rf.grid(row=3, column=1, columnspan=2, sticky="w", **pad)
        self.region_btn = ttk.Button(rf, text="框选区域…", command=self.select_region)
        self.region_btn.pack(side="left")
        self.region_lbl = ttk.Label(rf, text="未选择", foreground="#555")
        self.region_lbl.pack(side="left", padx=8)

        ttk.Separator(f).grid(row=4, column=0, columnspan=3, sticky="ew", pady=8)

        # 清晰度 / 帧率
        ttk.Label(f, text="导出清晰度:").grid(row=5, column=0, sticky="e", **pad)
        ttk.Combobox(f, textvariable=self.res_var, values=list(RESOLUTIONS),
                     state="readonly", width=28).grid(row=5, column=1, columnspan=2, sticky="w", **pad)

        ttk.Label(f, text="帧率(FPS):").grid(row=6, column=0, sticky="e", **pad)
        ttk.Combobox(f, textvariable=self.fps_var, values=FPS_OPTIONS,
                     state="readonly", width=8).grid(row=6, column=1, sticky="w", **pad)

        # 声音
        ttk.Label(f, text="声音:").grid(row=7, column=0, sticky="e", **pad)
        af = ttk.Frame(f)
        af.grid(row=7, column=1, columnspan=2, sticky="w", **pad)
        ttk.Checkbutton(af, text="系统声音", variable=self.sys_audio).pack(side="left")
        ttk.Checkbutton(af, text="麦克风", variable=self.mic_audio).pack(side="left", padx=12)

        # 保存目录
        ttk.Label(f, text="保存目录:").grid(row=8, column=0, sticky="e", **pad)
        ttk.Entry(f, textvariable=self.out_dir, width=30).grid(row=8, column=1, sticky="w", **pad)
        ttk.Button(f, text="选择…", command=self.choose_dir).grid(row=8, column=2, sticky="w", **pad)

        ttk.Separator(f).grid(row=9, column=0, columnspan=3, sticky="ew", pady=8)

        self.btn_shot = ttk.Button(f, text="📷 截图", command=self.screenshot, width=14)
        self.btn_shot.grid(row=10, column=0, columnspan=3, pady=4)

        self.btn_rec = ttk.Button(f, text="⏺ 开始录制", command=self.toggle_record, width=14)
        self.btn_rec.grid(row=11, column=0, columnspan=3, pady=4)

        ttk.Label(f, textvariable=self.time_var, font=("Consolas", 16)).grid(
            row=12, column=0, columnspan=3, pady=4)
        ttk.Label(f, textvariable=self.status_var, foreground="#555", wraplength=420).grid(
            row=13, column=0, columnspan=3, pady=(4, 0))

    # ---------- 来源控件状态 ----------
    def _update_source_ui(self):
        src = self.src_box.current()
        self.mon_box.config(state="readonly" if src == 0 else "disabled")
        self.win_box.config(state="readonly" if src == 1 else "disabled")
        self.refresh_btn.config(state="normal" if src == 1 else "disabled")
        self.region_btn.config(state="normal" if src == 2 else "disabled")
        if src == 1 and not self.win_hwnds:
            self.refresh_windows()

    def refresh_windows(self):
        items = list_windows(exclude_title=self.root.title())
        self.win_hwnds = [h for _, h in items]
        self.win_box["values"] = [t for t, _ in items]
        if items:
            self.win_box.current(0)
        else:
            self.win_box.set("")

    # ---------- 框选区域 ----------
    def select_region(self):
        self.root.withdraw()
        self.root.after(300, self._open_overlay)

    def _open_overlay(self):
        v = self.virtual
        top = tk.Toplevel(self.root)
        top.overrideredirect(True)
        top.geometry(f"{v['width']}x{v['height']}+{v['left']}+{v['top']}")
        top.attributes("-topmost", True)
        top.attributes("-alpha", 0.3)
        top.configure(bg="black", cursor="crosshair")

        canvas = tk.Canvas(top, bg="black", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        canvas.create_text(v["width"] // 2, 40, fill="white", font=("Microsoft YaHei", 16),
                           text="拖动鼠标框选录制区域，按 Esc 取消")

        st = {"x0": 0, "y0": 0, "sx": 0, "sy": 0, "rect": None}

        def close(keep_region=None):
            top.destroy()
            if keep_region:
                self.region = keep_region
                self.region_lbl.config(
                    text=f"{keep_region['width']}×{keep_region['height']}  "
                         f"@ ({keep_region['left']}, {keep_region['top']})")
            self.root.deiconify()

        def on_press(e):
            st["x0"], st["y0"] = e.x_root, e.y_root
            st["sx"], st["sy"] = e.x, e.y
            st["rect"] = canvas.create_rectangle(e.x, e.y, e.x, e.y, outline="red", width=2)

        def on_drag(e):
            if st["rect"]:
                canvas.coords(st["rect"], st["sx"], st["sy"], e.x, e.y)

        def on_release(e):
            x1, y1 = min(st["x0"], e.x_root), min(st["y0"], e.y_root)
            x2, y2 = max(st["x0"], e.x_root), max(st["y0"], e.y_root)
            w, h = x2 - x1, y2 - y1
            if w >= 100 and h >= 100:
                close({"left": x1, "top": y1, "width": w, "height": h})
            else:
                messagebox.showinfo("提示", "区域太小，请重新框选（至少 100×100）", parent=top)
                canvas.delete("all")
                st["rect"] = None
                canvas.create_text(v["width"] // 2, 40, fill="white", font=("Microsoft YaHei", 16),
                                   text="拖动鼠标框选录制区域，按 Esc 取消")

        canvas.bind("<ButtonPress-1>", on_press)
        canvas.bind("<B1-Motion>", on_drag)
        canvas.bind("<ButtonRelease-1>", on_release)
        top.bind("<Escape>", lambda e: close(None))
        top.focus_force()

    # ---------- 通用 ----------
    def choose_dir(self):
        d = filedialog.askdirectory(initialdir=self.out_dir.get())
        if d:
            self.out_dir.set(d)

    def _check_dir(self):
        d = self.out_dir.get()
        try:
            os.makedirs(d, exist_ok=True)
            return d
        except Exception:
            messagebox.showerror("错误", f"无法创建保存目录：\n{d}")
            return None

    def _resolve_target(self):
        """根据当前录制来源，返回一个 getter（每次调用返回 mss 区域字典或 None）"""
        src = self.src_box.current()
        if src == 0:
            mon = self.monitors[self.mon_box.current()]
            return lambda: mon
        if src == 1:
            i = self.win_box.current()
            if i < 0 or i >= len(self.win_hwnds):
                messagebox.showwarning("提示", "请先在列表中选择一个窗口（可点击“刷新”）")
                return None
            return window_region_getter(self.win_hwnds[i])
        if not self.region:
            messagebox.showwarning("提示", "请先点击“框选区域”选择录制范围")
            return None
        reg = self.region
        return lambda: reg

    # ---------- 截图 ----------
    def screenshot(self):
        getter = self._resolve_target()
        if getter is None or not self._check_dir():
            return
        self.root.withdraw()
        self.root.after(400, lambda: self._do_screenshot(getter))

    def _do_screenshot(self, getter):
        try:
            region = getter()
            if region is None:
                raise RuntimeError("窗口不可见或已最小化")
            path = os.path.join(self.out_dir.get(), f"截图_{timestamp()}.png")
            with mss.mss() as sct:
                shot = sct.grab(region)
                mss.tools.to_png(shot.rgb, shot.size, output=path)
            self.status_var.set(f"截图已保存：{path}")
        except Exception as e:
            self.status_var.set(f"截图失败：{e}")
        finally:
            self.root.deiconify()

    # ---------- 录屏 ----------
    def toggle_record(self):
        if self.vrec is None:
            self.start_record()
        else:
            self.stop_record()

    def start_record(self):
        getter = self._resolve_target()
        if getter is None or not self._check_dir():
            return

        want_audio = self.sys_audio.get() or self.mic_audio.get()
        if want_audio and not SC_OK:
            messagebox.showerror("错误", "未安装 soundcard 库，无法录制声音")
            return

        self.tmp_dir = tempfile.mkdtemp(prefix="screentool_")
        tmp_video = os.path.join(self.tmp_dir, "video.mp4")
        self.tmp_audio = os.path.join(self.tmp_dir, "audio.wav")
        self.out_path = os.path.join(self.out_dir.get(), f"录屏_{timestamp()}.mp4")

        self.arec = AudioRecorder(self.sys_audio.get(), self.mic_audio.get()) if want_audio else None
        if self.arec:
            self.arec.start()
        self.vrec = VideoRecorder(getter, self.res_var.get(), self.fps_var.get(), tmp_video)
        self.vrec.start()

        self.rec_start = time.time()
        self.btn_rec.config(text="⏹ 停止录制")
        self.btn_shot.config(state="disabled")
        for w in (self.src_box, self.mon_box, self.win_box, self.refresh_btn, self.region_btn):
            w.config(state="disabled")
        self.status_var.set(f"录制中… 输出 {self.res_var.get()}")
        self._tick()

    def stop_record(self):
        vrec, arec = self.vrec, self.arec
        self.vrec = None
        self.arec = None

        vrec.stop()
        has_audio = False
        if arec:
            arec.stop()
            has_audio = arec.save_wav(self.tmp_audio)

        self.btn_rec.config(text="⏺ 开始录制")
        self.btn_shot.config(state="normal")
        self.time_var.set("00:00:00")
        self._update_source_ui()

        warnings_list = []
        if vrec.error:
            warnings_list.append(f"视频: {vrec.error}")
        if arec and arec.errors:
            warnings_list.extend(arec.errors)

        video_tmp = os.path.join(self.tmp_dir, "video.mp4")
        if not os.path.exists(video_tmp):
            self.status_var.set("录制失败：没有生成视频画面")
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            return

        self.root.config(cursor="watch")
        self.status_var.set("正在合成视频与声音，请稍候…")
        self.root.update()
        try:
            mux(video_tmp, self.tmp_audio if has_audio else None, self.out_path)
            msg = f"录制已保存：{self.out_path}"
            if warnings_list:
                msg += "\n注意：" + "；".join(warnings_list)
            self.status_var.set(msg)
        except Exception as e:
            self.status_var.set(f"合成失败：{e}")
        finally:
            self.root.config(cursor="")
            shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _tick(self):
        if self.vrec is None:
            return
        sec = int(time.time() - self.rec_start)
        self.time_var.set(f"{sec // 3600:02d}:{sec // 60 % 60:02d}:{sec % 60:02d}")
        self.root.after(500, self._tick)

    def on_close(self):
        if self.vrec is not None:
            self.stop_record()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()

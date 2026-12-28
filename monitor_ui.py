# -*- coding: utf-8 -*-
"""
EVE 官员怪监控 UI
- 手动选择截图文件夹、维护监控名单(支持任意NPC名,可先填普通怪验证识别)
- 提醒方式: 弹窗 / 提示音 / 发送到QQ服务端
- 强提醒: NPC 在视野期间每 3 秒提醒一次,直到消失
"""
import ctypes
import difflib
import json
import queue
import re
import sys
import threading
import time
import urllib.request
import winsound
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, scrolledtext, messagebox

# 打包成 exe 时,配置写到 exe 所在目录而不是临时解压目录
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
UI_CONFIG = BASE_DIR / "ui_config.json"

STRONG_INTERVAL = 3.0        # 强提醒间隔(秒)
PRESENCE_TIMEOUT = 12.0      # 超过该时间未再识别到 -> 判定NPC已消失
SETTLE_DELAY = 0.5           # 等截图写完
FUZZY_THRESHOLD = 0.72
MIN_PREFIX = 3
CROP = {"left": 0.55, "top": 0.08, "right": 1.0, "bottom": 0.62}  # 总览区域
EXTENSIONS = {".jpg", ".jpeg", ".png"}
MIN_OCR_INTERVAL = 2.0       # 每个角色最小OCR间隔(秒),截图再密也不会超过这个频率
OCR_THREADS = 2              # 每个识别线程的onnxruntime最大核数(默认吃满全部核)
POLL_INTERVAL = 5.0          # 轮询兜底间隔(秒): watchdog事件丢失时仍能发现新截图

# 限制 onnxruntime 线程数: rapidocr_onnxruntime 内部创建 SessionOptions 时
# 不设置线程数(默认吃满所有核),通过补丁注入上限
_ort_patched_threads = None


def patch_ort_threads(threads: int):
    """注入/更新 onnxruntime 线程上限(可运行时修改)"""
    global _ort_patched_threads
    if _ort_patched_threads == threads:
        return
    from onnxruntime import SessionOptions as _SO
    from rapidocr_onnxruntime import utils as _ro_utils

    class LimitedSessionOptions(_SO):
        def __init__(self):
            super().__init__()
            self.intra_op_num_threads = threads
            self.inter_op_num_threads = 1

    _ro_utils.SessionOptions = LimitedSessionOptions
    _ort_patched_threads = threads

DEFAULTS = {
    "watch_dir": r"D:\evescreenshots",
    "single_thread": False,  # True=单线程轮转, False=每角色一个识别线程
    "ocr_interval": 2.0,     # OCR节流间隔(秒): 多线程按角色限速,单线程为全局间隔; 0=不限速
    "ocr_threads": 2,        # 每个OCR实例最大核数
    "crop": None,  # 框选的扫描区域 {"left","top","right","bottom"} 比例, None=默认总览区
    "targets": ["布瑞恩·杰尔朵拉", "图万·奥斯", "塞特勒·斯察兰", "科尔马克·瓦加"],
    "alert_popup": True,
    "alert_sound": True,
    "alert_server": False,
    "qq_mode": "server",   # server=服务器模式, direct=直连模式(本地直发官方QQ接口)
    "qq_appid": "",
    "qq_secret": "",
    "server_ip": "127.0.0.1",
    "server_port": "8800",
    "group_openid": "",
}

_norm_pattern = re.compile(r"[一-鿿0-9A-Za-z]")


def normalize(text: str) -> str:
    return "".join(_norm_pattern.findall(text))


def make_matcher(targets):
    norm_targets = {t: normalize(t) for t in targets}

    def match(ocr_lines):
        hits = set()
        for _, text, _ in ocr_lines:
            norm = normalize(text)
            if len(norm) < MIN_PREFIX:
                continue
            for target, tnorm in norm_targets.items():
                if target in hits or not tnorm:
                    continue
                if tnorm in norm or (len(norm) >= MIN_PREFIX and tnorm.startswith(norm)):
                    hits.add(target)
                elif len(norm) >= MIN_PREFIX and \
                        difflib.SequenceMatcher(None, norm, tnorm).ratio() >= FUZZY_THRESHOLD:
                    hits.add(target)
        return hits

    return match


class MonitorEngine:
    """后台监控: 看目录 -> 按角色多线程 OCR(最新优先,积压丢弃) -> 强提醒循环"""

    def __init__(self, cfg, log_cb, qq_client=None):
        self.cfg = cfg
        self.log = log_cb
        self.qq_client = qq_client  # 直连模式的 QQ 客户端(App 持有)
        self.ocr_interval = float(cfg.get("ocr_interval", MIN_OCR_INTERVAL))  # 0=单线程不限速
        self.ocr_threads = max(1, int(cfg.get("ocr_threads", OCR_THREADS)))
        self.running = False
        self.character = "未知角色"  # 最近活动的角色
        self.char_status = {}        # 角色名 -> "idle"/"busy"(OCR扫描中)
        self.status_lock = threading.Lock()
        self.workers = {}            # 角色名 -> worker/槽位
        self.workers_lock = threading.Lock()
        self.shared_cond = threading.Condition()   # 单线程模式唤醒用
        self.shared_state = {"ocr": None, "last_ocr": 0.0}  # 单线程共享OCR实例
        self.last_seen = {}          # (角色, target) -> 最后一次识别到的时间
        self.last_alert = {}         # (角色, target) -> 最后一次提醒时间
        self.popup_shown = set()     # (角色, target)
        self.observer = None
        self.match = make_matcher(cfg["targets"])

    # ---------- 角色识别线程管理 ----------

    def _char_of(self, path: Path) -> str:
        """角色名 = 截图所在一级子文件夹名;直接在根目录则用根目录文件夹名"""
        try:
            rel = path.relative_to(self.cfg["watch_dir"])
        except ValueError:
            return "未知角色"
        return rel.parts[0] if len(rel.parts) > 1 else Path(self.cfg["watch_dir"]).name

    def _get_worker(self, char: str) -> dict:
        """多线程模式: 每个角色一个槽位+独立识别线程"""
        with self.workers_lock:
            w = self.workers.get(char)
            if w is None:
                w = {"path": None, "cond": threading.Condition(), "ocr": None,
                     "last_ocr": 0.0, "char": char, "last_submitted": None}
                self.workers[char] = w
                threading.Thread(target=self._worker_loop, args=(w,),
                                 daemon=True).start()
                self.log(f"角色 [{char}] 识别线程已启动")
            return w

    def _get_slot(self, char: str) -> dict:
        """单线程模式: 每个角色一个槽位(只留最新一张),共享一个识别线程"""
        with self.workers_lock:
            w = self.workers.get(char)
            if w is None:
                w = {"path": None, "char": char, "last_submitted": None}
                self.workers[char] = w
            return w

    def _submit(self, path: Path):
        """只保留最新一张: 未识别的旧截图直接丢弃;同一路径不重复提交"""
        char = self._char_of(path)
        with self.status_lock:          # 有截图更新的角色登记到状态面板
            self.char_status.setdefault(char, "idle")
        if self.cfg.get("single_thread"):
            w = self._get_slot(char)
            with self.workers_lock:
                if w["last_submitted"] == path:
                    return
                w["last_submitted"] = path
                w["path"] = path          # 覆盖槽位 = 同角色旧帧丢弃
            with self.shared_cond:
                self.shared_cond.notify()
        else:
            w = self._get_worker(char)
            with w["cond"]:
                if w["last_submitted"] == path:
                    return
                w["last_submitted"] = path
                w["path"] = path
                w["cond"].notify()

    # ---------- 轮询兜底(watchdog事件可能丢失) ----------

    def _poll_loop(self):
        """每 POLL_INTERVAL 秒扫描每个角色文件夹的最新文件并提交;
        启动第一轮只记录基线(已有旧截图不提交),之后只提交新增截图"""
        import os
        seen = {}  # 文件夹key -> 已见最新mtime
        first = True
        while self.running:
            try:
                root = Path(self.cfg["watch_dir"])
                for entry in os.scandir(root):
                    if entry.is_dir():
                        newest, newest_mt = None, 0.0
                        try:
                            for f in os.scandir(entry.path):
                                if f.is_file() and \
                                        Path(f.name).suffix.lower() in EXTENSIONS:
                                    mt = f.stat().st_mtime
                                    if mt > newest_mt:
                                        newest, newest_mt = Path(f.path), mt
                        except OSError:
                            continue
                        if newest is None:
                            continue
                        key, path, mt = entry.name, newest, newest_mt
                    elif entry.is_file() and \
                            Path(entry.name).suffix.lower() in EXTENSIONS:
                        key = root.name
                        path, mt = Path(entry.path), entry.stat().st_mtime
                    else:
                        continue
                    if mt > seen.get(key, 0.0):
                        if not first:      # 第一轮只建基线,不提交旧截图
                            self._submit(path)
                        seen[key] = mt
            except Exception:
                pass
            first = False
            for _ in range(int(POLL_INTERVAL * 2)):
                if not self.running:
                    break
                time.sleep(0.5)

    # ---------- 识别线程 ----------

    def _worker_loop(self, w: dict):
        """多线程模式: 每个角色一个循环"""
        while True:
            with w["cond"]:
                while w["path"] is None:
                    if not self.running:
                        return
                    w["cond"].wait(timeout=1)
                path, w["path"] = w["path"], None
            # OCR节流: 距上次识别不足设定间隔秒数,直接丢弃这一帧
            if time.time() - w["last_ocr"] < self.ocr_interval:
                continue
            try:
                self._process(w["char"], w, path)
            except Exception as e:
                self.log(f"[{w['char']}] 处理出错: {e}")

    def _shared_loop(self):
        """单线程模式: 扫完一个角色的最新图,再轮转下一个角色;
        处理期间到达的新帧会留在各自槽位,轮到该角色时取的是最新一张"""
        while self.running:
            target = None
            with self.workers_lock:
                for key, w in self.workers.items():
                    if w.get("path") is not None:
                        path, w["path"] = w["path"], None
                        # 处理过的角色排到队尾,实现轮转
                        self.workers[key] = self.workers.pop(key)
                        target = (key, path)
                        break
            if target is None:
                with self.shared_cond:
                    self.shared_cond.wait(timeout=0.5)
                continue
            # 单线程节流(可选): 等待剩余间隔,不丢帧; ocr_interval=0 时扫完立刻下一个
            if self.ocr_interval > 0:
                wait = self.shared_state["last_ocr"] + self.ocr_interval - time.time()
                if wait > 0:
                    time.sleep(min(wait, self.ocr_interval))
            key, path = target
            try:
                self._process(key, self.shared_state, path)
            except Exception as e:
                self.log(f"[{key}] 处理出错: {e}")

    def _wait_ready(self, path, retries=5):
        last = -1
        for _ in range(retries):
            try:
                size = path.stat().st_size
                if size > 0 and size == last:
                    with open(path, "rb"):
                        return True
                last = size
            except OSError:
                pass
            time.sleep(SETTLE_DELAY)
        return False

    def _process(self, char: str, w: dict, path: Path):
        """包装: 扫描期间角色状态置为 busy,结束恢复 idle"""
        with self.status_lock:
            self.char_status[char] = "busy"
        try:
            self._scan(char, w, path)
        finally:
            with self.status_lock:
                self.char_status[char] = "idle"

    def _scan(self, char: str, w: dict, path: Path):
        from PIL import Image
        import numpy as np

        self.character = char   # 每处理一张截图都更新角色名
        if not self._wait_ready(path):
            return
        if w["ocr"] is None:      # 每个角色线程独立加载 OCR(懒加载)
            t0 = time.time()
            patch_ort_threads(self.ocr_threads)   # 限制 onnxruntime 线程数
            from rapidocr_onnxruntime import RapidOCR
            w["ocr"] = RapidOCR()
            self.log(f"[{char}] OCR 模型就绪 ({time.time() - t0:.1f}s,限{self.ocr_threads}核)")
        w["last_ocr"] = time.time()

        crop = self.cfg.get("crop") or CROP   # 自定义框选区域优先
        with Image.open(path) as im:
            w_, h_ = im.size
            region = im.crop((int(w_ * crop["left"]), int(h_ * crop["top"]),
                              int(w_ * crop["right"]), int(h_ * crop["bottom"])))
            result, _ = w["ocr"](np.asarray(region.convert("RGB")))
        if not result:
            return
        hits = self.match(result)
        if not hits:
            return
        now = time.time()
        for t in hits:
            key = (char, t)
            first = key not in self.last_seen or \
                now - self.last_seen[key] > PRESENCE_TIMEOUT
            self.last_seen[key] = now
            if first:
                self.log(f"[{char}] 发现目标: {t}  ({path.name})")
                self._popup(char, t, path)

    # ---------- 强提醒 ----------

    def _alert_loop(self):
        """目标在视野期间每 STRONG_INTERVAL 秒提醒一次"""
        while self.running:
            now = time.time()
            for key, seen_at in list(self.last_seen.items()):
                char, target = key
                if now - seen_at > PRESENCE_TIMEOUT:
                    del self.last_seen[key]
                    self.popup_shown.discard(key)
                    self.log(f"[{char}] 目标已消失: {target}")
                    continue
                if now - self.last_alert.get(key, 0) >= STRONG_INTERVAL:
                    self.last_alert[key] = now
                    self._fire(char, target)
            time.sleep(0.5)

    def _fire(self, char, target):
        if self.cfg["alert_sound"]:
            try:
                winsound.Beep(1200, 400)
            except Exception:
                pass
        if self.cfg["alert_server"]:
            self._send_server(char, target)

    def _send_server(self, char, target):
        if self.cfg.get("qq_mode") == "direct":
            # 直连模式: 本地直接调官方QQ接口
            if self.qq_client is None:
                self.log(f"[{char}] 直连模式未配置QQ客户端")
                return
            ok, detail = self.qq_client.send(char, target, self.cfg["group_openid"])
            self.log(f"[{char}] 已发送QQ提醒: {target}" if ok
                     else f"[{char}] QQ发送失败: {detail}")
            return
        # 服务器模式: HTTP POST 到独立服务端
        url = f"http://{self.cfg['server_ip']}:{self.cfg['server_port']}/alert"
        payload = json.dumps({
            "character": char,
            "npc": target,
            "group_openid": self.cfg["group_openid"],
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                ok = json.loads(resp.read().decode("utf-8")).get("ok")
                self.log(f"[{char}] 已发送QQ提醒: {target}" if ok
                         else f"[{char}] QQ发送失败: {target}")
        except Exception as e:
            self.log(f"[{char}] 服务器不可达: {e}")

    def _popup(self, char, target, path):
        key = (char, target)
        if not self.cfg["alert_popup"] or key in self.popup_shown:
            return
        self.popup_shown.add(key)

        def show():
            ctypes.windll.user32.MessageBoxW(
                0, f"角色: {char}\n\n总览中发现目标:\n\n{target}\n\n截图: {path.name}",
                "EVE 官员怪提醒", 0x00001000 | 0x00000030 | 0x00010000)

        threading.Thread(target=show, daemon=True).start()

    # ---------- 启停 ----------

    def start(self):
        from watchdog.observers import Observer
        from watchdog.events import FileSystemEventHandler

        self.running = True
        engine = self

        class Handler(FileSystemEventHandler):
            def on_created(self, event):
                if not event.is_directory and \
                        Path(event.src_path).suffix.lower() in EXTENSIONS:
                    engine._submit(Path(event.src_path))

        self.observer = Observer()
        self.observer.schedule(Handler(), self.cfg["watch_dir"], recursive=True)
        self.observer.start()
        threading.Thread(target=self._poll_loop, daemon=True).start()  # 轮询兜底
        if self.cfg.get("single_thread"):
            threading.Thread(target=self._shared_loop, daemon=True).start()
            mode = "单线程轮转"
        else:
            mode = "按角色多线程"
        threading.Thread(target=self._alert_loop, daemon=True).start()
        self.log(f"监控中: {self.cfg['watch_dir']} ({mode},最新优先)")

    def stop(self):
        self.running = False
        if self.observer:
            self.observer.stop()
            self.observer.join(timeout=3)
        with self.shared_cond:          # 唤醒单线程循环
            self.shared_cond.notify_all()
        with self.workers_lock:
            workers = list(self.workers.values())
        for w in workers:               # 唤醒多线程模式下的识别线程
            cond = w.get("cond")
            if cond:
                with cond:
                    cond.notify_all()
        self.last_seen.clear()
        self.popup_shown.clear()
        with self.status_lock:          # 停止后全部恢复空闲态
            for c in self.char_status:
                self.char_status[c] = "idle"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("EVE 官员怪监控")
        self.resizable(False, False)
        self.cfg = self._load_config()
        self.engine = None
        self.qq_client = None      # 直连模式的 QQ 客户端(懒加载)
        self.log_queue = queue.Queue()
        self._build_ui()
        self.after(200, self._drain_logs)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _load_config(self):
        if UI_CONFIG.exists():
            try:
                return {**DEFAULTS, **json.loads(UI_CONFIG.read_text(encoding="utf-8"))}
            except Exception:
                pass
        return dict(DEFAULTS)

    def _save_config(self):
        UI_CONFIG.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2),
                             encoding="utf-8")

    def _build_ui(self):
        pad = {"padx": 6, "pady": 3}

        # 截图文件夹
        fr_dir = ttk.LabelFrame(self, text="截图文件夹")
        fr_dir.grid(row=0, column=0, columnspan=3, sticky="ew", **pad)
        self.var_dir = tk.StringVar(value=self.cfg["watch_dir"])
        ttk.Entry(fr_dir, textvariable=self.var_dir, width=52).pack(side="left", padx=4, pady=4)
        ttk.Button(fr_dir, text="浏览...", command=self._browse).pack(side="left", padx=4)
        ttk.Button(fr_dir, text="框选扫描区域", command=self._select_region).pack(side="left", padx=4)
        self.var_crop = tk.StringVar()
        self._update_crop_label()
        ttk.Label(fr_dir, textvariable=self.var_crop, foreground="#0066aa").pack(side="left", padx=4)

        # 角色状态(自动获取, 绿色=正在扫描)
        fr_char = ttk.LabelFrame(self, text="角色状态(有截图更新即列出, 绿色=正在扫描)")
        fr_char.grid(row=1, column=0, columnspan=3, sticky="ew", **pad)
        self.char_frame = ttk.Frame(fr_char)
        self.char_frame.pack(side="left", fill="x", padx=6, pady=4)
        self.char_labels = {}
        self.var_char_hint = tk.StringVar(value="等待截图...")
        self.char_hint = ttk.Label(self.char_frame, textvariable=self.var_char_hint,
                                   foreground="gray")
        self.char_hint.pack(side="left")

        # 监控名单
        fr_list = ttk.LabelFrame(self, text="监控名单(可填普通NPC名验证识别)")
        fr_list.grid(row=2, column=0, columnspan=3, sticky="ew", **pad)
        self.listbox = tk.Listbox(fr_list, height=6, width=50)
        for t in self.cfg["targets"]:
            self.listbox.insert("end", t)
        self.listbox.grid(row=0, column=0, rowspan=2, padx=4, pady=4)
        self.var_new = tk.StringVar()
        ttk.Entry(fr_list, textvariable=self.var_new, width=24).grid(row=0, column=1, padx=4)
        ttk.Button(fr_list, text="添加", command=self._add_target).grid(row=0, column=2, padx=4)
        ttk.Button(fr_list, text="删除选中", command=self._del_target).grid(row=1, column=2, padx=4, sticky="n")

        # 提醒方式
        fr_alert = ttk.LabelFrame(self, text="提醒方式(强提醒: NPC消失前每3秒一次)")
        fr_alert.grid(row=3, column=0, columnspan=3, sticky="ew", **pad)
        self.var_popup = tk.BooleanVar(value=self.cfg["alert_popup"])
        self.var_sound = tk.BooleanVar(value=self.cfg["alert_sound"])
        self.var_server = tk.BooleanVar(value=self.cfg["alert_server"])
        ttk.Checkbutton(fr_alert, text="弹窗(出现时一次)", variable=self.var_popup).pack(side="left", padx=8, pady=4)
        ttk.Checkbutton(fr_alert, text="提示音", variable=self.var_sound).pack(side="left", padx=8)
        ttk.Checkbutton(fr_alert, text="QQ群提醒", variable=self.var_server).pack(side="left", padx=8)
        ttk.Separator(fr_alert, orient="vertical").pack(side="left", fill="y", padx=6, pady=2)
        ttk.Label(fr_alert, text="识别模式:").pack(side="left")
        self.var_single = tk.BooleanVar(value=self.cfg["single_thread"])
        ttk.Radiobutton(fr_alert, text="多线程", variable=self.var_single,
                        value=False).pack(side="left")
        ttk.Radiobutton(fr_alert, text="单线程", variable=self.var_single,
                        value=True).pack(side="left", padx=(0, 8))

        # 性能设置
        fr_perf = ttk.LabelFrame(self, text="性能设置")
        fr_perf.grid(row=4, column=0, columnspan=3, sticky="ew", **pad)
        ttk.Label(fr_perf, text="OCR节流间隔(秒):").pack(side="left", padx=(6, 2), pady=4)
        self.var_interval = tk.StringVar(value=str(self.cfg["ocr_interval"]))
        ttk.Entry(fr_perf, textvariable=self.var_interval, width=6).pack(side="left")
        ttk.Label(fr_perf, text="OCR线程数:").pack(side="left", padx=(14, 2))
        self.var_threads = tk.StringVar(value=str(self.cfg["ocr_threads"]))
        ttk.Entry(fr_perf, textvariable=self.var_threads, width=4).pack(side="left")
        ttk.Label(fr_perf, text="(多线程=每角色核数上限)", foreground="gray").pack(side="left", padx=6)

        # QQ 通知(双模式)
        fr_qq = ttk.LabelFrame(self, text="QQ 通知")
        fr_qq.grid(row=5, column=0, columnspan=3, sticky="ew", **pad)
        self.var_qqmode = tk.StringVar(value=self.cfg["qq_mode"])
        ttk.Radiobutton(fr_qq, text="服务器模式", value="server",
                        variable=self.var_qqmode, command=self._switch_qqmode
                        ).grid(row=0, column=0, sticky="w", padx=6)
        ttk.Radiobutton(fr_qq, text="直连模式(官方接口,免服务器)", value="direct",
                        variable=self.var_qqmode, command=self._switch_qqmode
                        ).grid(row=0, column=1, columnspan=3, sticky="w")

        # --- 服务器模式 ---
        self.fr_server = ttk.Frame(fr_qq)
        self.fr_server.grid(row=1, column=0, columnspan=4, sticky="ew")
        ttk.Label(self.fr_server, text="服务器IP:").grid(row=0, column=0, padx=4, pady=4)
        self.var_ip = tk.StringVar(value=self.cfg["server_ip"])
        ttk.Entry(self.fr_server, textvariable=self.var_ip, width=15).grid(row=0, column=1)
        ttk.Label(self.fr_server, text="端口:").grid(row=0, column=2)
        self.var_port = tk.StringVar(value=self.cfg["server_port"])
        ttk.Entry(self.fr_server, textvariable=self.var_port, width=6).grid(row=0, column=3)
        ttk.Label(self.fr_server, text="群组ID(group_openid):").grid(row=1, column=0, padx=4, pady=4)
        self.var_gid = tk.StringVar(value=self.cfg["group_openid"])
        ttk.Entry(self.fr_server, textvariable=self.var_gid, width=34).grid(row=1, column=1, columnspan=2, sticky="w")
        ttk.Button(self.fr_server, text="测试连接", command=self._test_server).grid(row=1, column=3, padx=4)

        # --- 直连模式 ---
        self.fr_direct = ttk.Frame(fr_qq)
        self.fr_direct.grid(row=2, column=0, columnspan=4, sticky="ew")
        ttk.Label(self.fr_direct, text="AppID:").grid(row=0, column=0, padx=4, pady=4)
        self.var_appid = tk.StringVar(value=self.cfg["qq_appid"])
        ttk.Entry(self.fr_direct, textvariable=self.var_appid, width=14).grid(row=0, column=1)
        ttk.Label(self.fr_direct, text="AppSecret:").grid(row=0, column=2)
        self.var_secret = tk.StringVar(value=self.cfg["qq_secret"])
        ttk.Entry(self.fr_direct, textvariable=self.var_secret, width=26, show="*").grid(row=0, column=3)
        ttk.Label(self.fr_direct, text="群组ID(group_openid):").grid(row=1, column=0, padx=4, pady=4)
        ttk.Entry(self.fr_direct, textvariable=self.var_gid, width=34).grid(row=1, column=1, columnspan=2, sticky="w")
        ttk.Button(self.fr_direct, text="测试连接", command=self._test_direct).grid(row=1, column=3, padx=4)
        self._switch_qqmode()

        # 控制
        fr_btn = ttk.Frame(self)
        fr_btn.grid(row=6, column=0, columnspan=3, **pad)
        self.btn_start = ttk.Button(fr_btn, text="开始监控", command=self._start)
        self.btn_start.pack(side="left", padx=8)
        self.btn_stop = ttk.Button(fr_btn, text="停止", command=self._stop, state="disabled")
        self.btn_stop.pack(side="left", padx=8)
        self.var_status = tk.StringVar(value="未启动")
        ttk.Label(fr_btn, textvariable=self.var_status, foreground="gray").pack(side="left", padx=12)

        # 日志
        self.log_text = scrolledtext.ScrolledText(self, width=68, height=12, state="disabled")
        self.log_text.grid(row=7, column=0, columnspan=3, padx=6, pady=(0, 6))

    # ---------- UI 动作 ----------
    def _browse(self):
        d = filedialog.askdirectory(initialdir=self.var_dir.get() or "D:\\")
        if d:
            self.var_dir.set(d)

    # ---------- 扫描区域框选 ----------
    def _update_crop_label(self):
        crop = self.cfg.get("crop")
        if crop:
            self.var_crop.set(f"自定义区域 ({crop['left']:.0%},{crop['top']:.0%})-"
                              f"({crop['right']:.0%},{crop['bottom']:.0%})")
        else:
            self.var_crop.set("默认区域(右侧总览)")

    @staticmethod
    def _rect_to_ratio(x1, y1, x2, y2, scale, orig_w, orig_h):
        """画布坐标 -> 原图比例坐标"""
        l, r = sorted((x1 / scale / orig_w, x2 / scale / orig_w))
        t, b = sorted((y1 / scale / orig_h, y2 / scale / orig_h))
        clamp = lambda v: max(0.0, min(1.0, v))
        return {"left": clamp(l), "top": clamp(t), "right": clamp(r), "bottom": clamp(b)}

    def _select_region(self):
        from PIL import Image, ImageTk

        watch = Path(self.var_dir.get().strip())
        if not watch.exists():
            messagebox.showerror("错误", "截图文件夹不存在")
            return
        files = [p for p in watch.rglob("*") if p.suffix.lower() in EXTENSIONS]
        if not files:
            messagebox.showerror("错误", "文件夹里还没有截图")
            return
        latest = max(files, key=lambda p: p.stat().st_mtime)

        top = tk.Toplevel(self)
        top.title(f"框选扫描区域 - {latest.name}")
        im = Image.open(latest).convert("RGB")
        ow, oh = im.size
        scale = min(1400 / ow, 780 / oh, 1.0)
        disp = im.resize((int(ow * scale), int(oh * scale)))
        photo = ImageTk.PhotoImage(disp)  # 必须保持引用

        ttk.Label(top, text=f"最新截图: {latest.name} ({ow}x{oh})  "
                            "按住鼠标左键拖出要扫描的区域", foreground="#aa4400"
                  ).pack(pady=4)
        canvas = tk.Canvas(top, width=disp.width, height=disp.height,
                           cursor="crosshair", highlightthickness=0)
        canvas.pack()
        canvas.create_image(0, 0, anchor="nw", image=photo)
        top._photo = photo  # 防止被GC

        state = {"start": None, "rect": None}

        def on_press(e):
            state["start"] = (e.x, e.y)
            if state["rect"]:
                canvas.delete(state["rect"])
                state["rect"] = None

        def on_drag(e):
            if not state["start"]:
                return
            if state["rect"]:
                canvas.delete(state["rect"])
            sx, sy = state["start"]
            state["rect"] = canvas.create_rectangle(
                sx, sy, e.x, e.y, outline="#00ff66", width=2)

        def on_release(e):
            if not state["start"]:
                return
            sx, sy = state["start"]
            state["start"] = None
            if abs(e.x - sx) < 10 or abs(e.y - sy) < 10:
                return  # 太小的框视为误触
            crop = self._rect_to_ratio(sx, sy, e.x, e.y, scale, ow, oh)
            if messagebox.askyesno(
                    "确认区域",
                    f"扫描区域: ({crop['left']:.1%},{crop['top']:.1%}) - "
                    f"({crop['right']:.1%},{crop['bottom']:.1%})\n\n"
                    f"后续所有OCR只在此区域内识别,确认?", parent=top):
                self.cfg["crop"] = crop
                self._save_config()
                if self.engine:      # 监控运行中即时生效
                    self.engine.cfg["crop"] = crop
                self._update_crop_label()
                self._log(f"扫描区域已更新: {crop}")
                top.destroy()

        canvas.bind("<ButtonPress-1>", on_press)
        canvas.bind("<B1-Motion>", on_drag)
        canvas.bind("<ButtonRelease-1>", on_release)
        top.transient(self)
        top.grab_set()

    def _add_target(self):
        name = self.var_new.get().strip()
        if name and name not in self.listbox.get(0, "end"):
            self.listbox.insert("end", name)
            self.var_new.set("")

    def _del_target(self):
        for i in reversed(self.listbox.curselection()):
            self.listbox.delete(i)

    @staticmethod
    def _num(text, default, minimum):
        """解析数字输入,非法值回退默认"""
        try:
            return max(minimum, float(text.strip()))
        except (ValueError, AttributeError):
            return default

    def _collect_config(self):
        self.cfg.update({
            "watch_dir": self.var_dir.get().strip(),
            "targets": list(self.listbox.get(0, "end")),
            "alert_popup": self.var_popup.get(),
            "alert_sound": self.var_sound.get(),
            "alert_server": self.var_server.get(),
            "single_thread": self.var_single.get(),
            "ocr_interval": self._num(self.var_interval.get(), 2.0, 0.0),
            "ocr_threads": int(self._num(self.var_threads.get(), 2, 1.0)),
            "qq_mode": self.var_qqmode.get(),
            "qq_appid": self.var_appid.get().strip(),
            "qq_secret": self.var_secret.get().strip(),
            "server_ip": self.var_ip.get().strip(),
            "server_port": self.var_port.get().strip(),
            "group_openid": self.var_gid.get().strip(),
        })
        self._save_config()

    def _start(self):
        self._collect_config()
        if not self.cfg["watch_dir"] or not Path(self.cfg["watch_dir"]).exists():
            messagebox.showerror("错误", "截图文件夹不存在")
            return
        if not self.cfg["targets"]:
            messagebox.showerror("错误", "监控名单为空")
            return
        if self.cfg["alert_server"] and not self.cfg["group_openid"]:
            if not messagebox.askyesno("提示", "未填写群组ID,QQ提醒会失败。\n仍要继续吗?"):
                return
        qq_client = None
        if self.cfg["alert_server"] and self.cfg["qq_mode"] == "direct":
            if not self.cfg["qq_appid"] or not self.cfg["qq_secret"]:
                messagebox.showerror("错误", "直连模式需要填写 AppID 和 AppSecret")
                return
            qq_client = self._ensure_qq_client()
        try:
            self.engine = MonitorEngine(dict(self.cfg), self._log, qq_client=qq_client)
            self.engine.start()
        except Exception as e:
            messagebox.showerror("启动失败", str(e))
            return
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.var_status.set("监控中")

    def _stop(self):
        if self.engine:
            self.engine.stop()
            self.engine = None
        for lbl in self.char_labels.values():   # 停止后名字恢复黑色
            lbl.config(foreground="#000000")
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.var_status.set("已停止")
        self._log("已停止监控")

    # ---------- QQ 双模式 ----------
    def _switch_qqmode(self):
        if self.var_qqmode.get() == "direct":
            self.fr_server.grid_remove()
            self.fr_direct.grid()
        else:
            self.fr_direct.grid_remove()
            self.fr_server.grid()

    def _ensure_qq_client(self):
        """创建/复用直连客户端;凭证变化时重建"""
        appid = self.var_appid.get().strip()
        secret = self.var_secret.get().strip()
        if self.qq_client and (self.qq_client.appid != appid or
                               self.qq_client.secret != secret):
            self.qq_client.stop()
            self.qq_client = None
        if self.qq_client is None:
            from qq_direct import QQDirectClient
            self.qq_client = QQDirectClient(appid, secret, self._log)
        self.qq_client.start()
        return self.qq_client

    def _test_direct(self):
        if not self.var_appid.get().strip() or not self.var_secret.get().strip():
            messagebox.showerror("错误", "请填写 AppID 和 AppSecret")
            return
        client = self._ensure_qq_client()

        def check():
            for _ in range(30):          # 最多等15秒连网关
                if client.connected.is_set():
                    break
                time.sleep(0.5)
            ok = client.connected.is_set()
            self.after(0, lambda: messagebox.showinfo(
                "测试结果", "QQ 网关已连接,机器人上线正常" if ok
                else "15秒内未连上 QQ 网关,请检查 AppID/AppSecret 是否正确"))

        threading.Thread(target=check, daemon=True).start()

    # ---------- 提醒测试 ----------
    def _test_server(self):
        url = f"http://{self.var_ip.get().strip()}:{self.var_port.get().strip()}/health"
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                msg = "服务器在线,QQ网关: " + ("已连接" if data.get("qq_connected") else "未连接")
                messagebox.showinfo("测试结果", msg)
        except Exception as e:
            messagebox.showerror("测试结果", f"连接失败: {e}")

    def _on_close(self):
        self._stop()
        self._collect_config()
        if self.qq_client:
            self.qq_client.stop()
        self.destroy()

    # ---------- 线程安全日志 ----------
    def _log(self, msg):
        self.log_queue.put(f"[{datetime.now():%H:%M:%S}] {msg}")

    def _refresh_chars(self):
        """每200ms刷新角色状态标签: 黑色=空闲, 绿色=正在扫描"""
        if not self.engine:
            return
        with self.engine.status_lock:
            status = dict(self.engine.char_status)
        if status and self.char_hint.winfo_ismapped():
            self.char_hint.pack_forget()
        for char, st in status.items():
            lbl = self.char_labels.get(char)
            if lbl is None:
                lbl = tk.Label(self.char_frame, text=char,
                               font=("微软雅黑", 10, "bold"))
                lbl.pack(side="left", padx=10)
                self.char_labels[char] = lbl
            lbl.config(foreground="#00aa00" if st == "busy" else "#000000")

    def _drain_logs(self):
        self._refresh_chars()
        while True:
            try:
                line = self.log_queue.get_nowait()
            except queue.Empty:
                break
            self.log_text.config(state="normal")
            self.log_text.insert("end", line + "\n")
            self.log_text.see("end")
            self.log_text.config(state="disabled")
        self.after(200, self._drain_logs)


if __name__ == "__main__":
    App().mainloop()

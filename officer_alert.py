# -*- coding: utf-8 -*-
"""
EVE 官员怪截图监控提醒工具
监听截图目录 -> RapidOCR 识别总览区域 -> 匹配目标 NPC 名单 -> 弹窗+提示音
"""
import ctypes
import difflib
import json
import os
import queue
import re
import sys
import threading
import time
import winsound
from datetime import datetime
from pathlib import Path

from PIL import Image
from rapidocr_onnxruntime import RapidOCR
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


CFG = load_config()

WATCH_DIR = Path(CFG["watch_dir"])
EXTENSIONS = {e.lower() for e in CFG["file_extensions"]}
CROP = CFG["crop_region_ratio"]
TARGETS = CFG["targets"]
FUZZY_THRESHOLD = CFG["match"]["fuzzy_threshold"]
MIN_PREFIX = CFG["match"]["min_prefix_chars"]
COOLDOWN = CFG["alert"]["cooldown_seconds"]
SETTLE_DELAY = CFG.get("settle_delay_seconds", 0.5)
LOG_FILE = BASE_DIR / CFG.get("log_file", "alerts.log")

# 名字归一化:去掉所有标点/空格/中间点,只保留汉字、字母、数字
_norm_pattern = re.compile(r"[一-鿿0-9A-Za-z]")


def normalize(text: str) -> str:
    return "".join(_norm_pattern.findall(text))


NORM_TARGETS = {t: normalize(t) for t in TARGETS}

file_queue: "queue.Queue[Path]" = queue.Queue()
processed: set = set()
last_alert: dict = {}  # target -> timestamp
lock = threading.Lock()


def log(msg: str):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def show_popup(text: str):
    """系统级置顶弹窗(独立线程,不阻塞识别)"""
    try:
        if CFG["alert"].get("play_sound", True):
            winsound.Beep(CFG["alert"].get("sound_frequency", 1200),
                          CFG["alert"].get("sound_duration_ms", 800))
    except Exception:
        pass
    ctypes.windll.user32.MessageBoxW(
        0, text, CFG["alert"].get("popup_title", "EVE 提醒"),
        0x00001000 | 0x00000030 | 0x00010000  # MB_SYSTEMMODAL | ICONWARNING | SETFOREGROUND
    )


def alert(matched_targets, ocr_text: str, img_path: Path):
    now = time.time()
    fired = []
    with lock:
        for t in matched_targets:
            if now - last_alert.get(t, 0) >= COOLDOWN:
                last_alert[t] = now
                fired.append(t)
    if not fired:
        return
    names = "、".join(fired)
    log(f"!!! 命中目标: {names} | 截图: {img_path}")
    threading.Thread(
        target=show_popup,
        args=(f"总览中发现目标:\n\n{names}\n\n截图: {img_path.name}",),
        daemon=True,
    ).start()


def match_targets(ocr_lines):
    """对 OCR 文本行做归一化+模糊匹配,返回命中的目标名单"""
    hits = set()
    for _, text, _ in ocr_lines:
        norm = normalize(text)
        if len(norm) < MIN_PREFIX:
            continue
        for target, tnorm in NORM_TARGETS.items():
            if target in hits:
                continue
            # 1. 完整包含(识别文本包含目标名,或目标名包含识别文本——处理列宽截断)
            if tnorm in norm:
                hits.add(target)
                continue
            if len(norm) >= MIN_PREFIX and tnorm.startswith(norm):
                hits.add(target)
                continue
            # 2. 模糊匹配(容忍 OCR 错字)
            if len(norm) >= MIN_PREFIX and \
                    difflib.SequenceMatcher(None, norm, tnorm).ratio() >= FUZZY_THRESHOLD:
                hits.add(target)
    return hits


def wait_file_ready(path: Path, retries: int = 5) -> bool:
    """等待截图写入完成(文件可独占打开且大小稳定)"""
    last_size = -1
    for _ in range(retries):
        try:
            size = path.stat().st_size
            if size > 0 and size == last_size:
                with open(path, "rb"):
                    return True
            last_size = size
        except OSError:
            pass
        time.sleep(SETTLE_DELAY)
    return False


def ocr_worker(ocr: RapidOCR):
    while True:
        path = file_queue.get()
        try:
            if not wait_file_ready(path):
                log(f"跳过(文件未就绪): {path}")
                continue
            with Image.open(path) as im:
                w, h = im.size
                region = im.crop((int(w * CROP["left"]), int(h * CROP["top"]),
                                  int(w * CROP["right"]), int(h * CROP["bottom"])))
                import numpy as np
                result, _ = ocr(np.asarray(region.convert("RGB")))
            if not result:
                continue
            hits = match_targets(result)
            if hits:
                alert(hits, "", path)
        except Exception as e:
            log(f"处理出错 {path}: {e}")
        finally:
            file_queue.task_done()


class ScreenshotHandler(FileSystemEventHandler):
    def on_created(self, event):
        if event.is_directory:
            return
        path = Path(event.src_path)
        if path.suffix.lower() not in EXTENSIONS:
            return
        if str(path) in processed:
            return
        processed.add(str(path))
        file_queue.put(path)

    # 某些截图工具用"先写临时文件再改名"的方式
    def on_moved(self, event):
        if not event.is_directory:
            self.on_created(type("E", (), {"src_path": event.dest_path,
                                           "is_directory": False}))


def main():
    if not WATCH_DIR.exists():
        print(f"监控目录不存在: {WATCH_DIR}")
        sys.exit(1)

    log("=" * 50)
    log(f"启动监控: {WATCH_DIR}")
    log(f"目标名单({len(TARGETS)}): {'、'.join(TARGETS)}")
    log(f"裁剪区域: {CROP}")
    log("加载 OCR 模型...")

    t0 = time.time()
    ocr = RapidOCR()
    log(f"OCR 模型就绪 ({time.time() - t0:.1f}s)")

    worker = threading.Thread(target=ocr_worker, args=(ocr,), daemon=True)
    worker.start()

    observer = Observer()
    observer.schedule(ScreenshotHandler(), str(WATCH_DIR), recursive=True)
    observer.start()
    log("开始监听新截图... (Ctrl+C 退出)")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
        log("已退出")
    observer.join()


if __name__ == "__main__":
    main()

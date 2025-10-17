
import argparse
import datetime as dt
import logging
import os
import queue
import shutil
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
from pathlib import Path
import subprocess
import yaml

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler, FileCreatedEvent, FileMovedEvent

def load_config(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cfg.setdefault("event_name", "Event")
    cfg.setdefault("output_dir", "output_videos")
    cfg.setdefault("rename_template", "{event}_{date}_{basename}.mp4")
    cfg.setdefault("watch_dir", "input_videos")
    cfg.setdefault("recursive", True)
    cfg.setdefault("include_extensions", [".mov", ".mxf", ".avi", ".mp4", ".m4v", ".mkv", ".wmv", ".mts"])
    cfg.setdefault("ffmpeg_path", "ffmpeg")
    cfg.setdefault("video_codec", "libx264")
    cfg.setdefault("preset", "fast")
    cfg.setdefault("crf", 23)
    cfg.setdefault("audio_codec", "aac")
    cfg.setdefault("audio_bitrate", "192k")
    cfg.setdefault("copy_audio_when_possible", False)
    cfg.setdefault("stabilization_seconds", 4)
    cfg.setdefault("stabilization_poll_interval", 1)
    cfg.setdefault("max_retries", 2)
    cfg.setdefault("retry_backoff_seconds", 5)
    cfg.setdefault("workers", 2)
    cfg.setdefault("log_dir", "logs")
    cfg.setdefault("log_level", "INFO")
    return cfg

def setup_logging(log_dir: Path, level_str: str):
    log_dir.mkdir(parents=True, exist_ok=True)
    level = getattr(logging, level_str.upper(), logging.INFO)
    fmt = logging.Formatter("[%(asctime)s] %(levelname)s %(threadName)s - %(message)s")
    ch = logging.StreamHandler(sys.stdout); ch.setFormatter(fmt); ch.setLevel(level)
    fh = RotatingFileHandler(log_dir / "transcoder.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt); fh.setLevel(level)
    logging.basicConfig(level=level, handlers=[ch, fh])

def is_supported_file(path: Path, exts):
    return path.suffix.lower() in {e.lower() for e in exts}

def human_ts(now=None):
    now = now or dt.datetime.now()
    return now.strftime("%Y-%m-%d"), now.strftime("%H-%M-%S")

def build_output_name(template: str, event_name: str, src_path: Path, counter: int = None) -> str:
    date_str, time_str = human_ts()
    name = template.format(
        event=event_name,
        date=date_str,
        time=time_str,
        basename=src_path.stem,
        ext=src_path.suffix.lstrip("."),
        counter=("" if counter is None else f"{counter:02d}")
    )
    return name

def stable_file(path: Path, stable_for: int, poll_interval: float) -> bool:
    deadline = time.time() + stable_for
    last_size = -1
    while True:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return False
        if size != last_size:
            last_size = size
            deadline = time.time() + stable_for
        if time.time() >= deadline:
            return True
        time.sleep(poll_interval)

def ensure_unique_path(dest_dir: Path, filename: str) -> Path:
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    counter = 2
    while True:
        alt = dest_dir / f"{stem}_{counter:02d}{suffix}"
        if not alt.exists():
            return alt
        counter += 1

class TranscodeWorker:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.ffmpeg = cfg["ffmpeg_path"]
        self.output_dir = Path(cfg["output_dir"]).resolve(); self.output_dir.mkdir(parents=True, exist_ok=True)
        self.rename_template = cfg["rename_template"]
        self.event_name = cfg["event_name"]
        self.max_retries = int(cfg["max_retries"])
        self.retry_backoff = float(cfg["retry_backoff_seconds"])
        self.copy_audio_when_possible = bool(cfg["copy_audio_when_possible"])
        self.vcodec = cfg["video_codec"]
        self.preset = cfg["preset"]
        self.crf = str(cfg["crf"])
        self.acodec = cfg["audio_codec"]
        self.abitrate = cfg["audio_bitrate"]
        self._inflight = set()
        self._lock = threading.Lock()

    def submit(self, src: Path):
        src = src.resolve()
        with self._lock:
            if src in self._inflight:
                logging.debug(f"Already in queue: {src}")
                return False
            self._inflight.add(src)
        return True

    def _clear_inflight(self, src: Path):
        with self._lock:
            self._inflight.discard(src)

    def run_once(self, src: Path) -> bool:
        try:
            out_name = build_output_name(self.rename_template, self.event_name, src)
            out_path = ensure_unique_path(self.output_dir, out_name)
            tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")

            audio_args = ["-c:a", self.acodec, "-b:a", self.abitrate]
            if self.copy_audio_when_possible:
                audio_args = ["-c:a", "copy"]

            cmd = [
                self.ffmpeg, "-y", "-hide_banner",
                "-i", str(src),
                "-c:v", self.vcodec,
                "-preset", self.preset,
                "-crf", self.crf,
                *audio_args,
                str(tmp_path)
            ]

            logging.info(f"FFmpeg start: {src} -> {out_path}")
            logging.debug(f"CMD: {' '.join(cmd)}")
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if proc.returncode != 0 and self.copy_audio_when_possible:
                logging.warning("Audio copy failed, retrying with AAC re-encode...")
                cmd2 = [
                    self.ffmpeg, "-y", "-hide_banner",
                    "-i", str(src),
                    "-c:v", self.vcodec,
                    "-preset", self.preset,
                    "-crf", self.crf,
                    "-c:a", self.acodec, "-b:a", self.abitrate,
                    str(tmp_path)
                ]
                proc = subprocess.run(cmd2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

            if proc.returncode != 0:
                logging.error(f"FFmpeg failed ({proc.returncode}) for {src}\nSTDERR:\n{proc.stderr.strip()}")
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                return False

            tmp_path.replace(out_path)
            logging.info(f"Transcoded OK: {src.name} -> {out_path.name}")
            return True

        except Exception as e:
            logging.exception(f"Exception transcoding {src}: {e}")
            return False
        finally:
            self._clear_inflight(src)

    def run_with_retries(self, src: Path) -> bool:
        attempt = 0
        while attempt <= self.max_retries:
            ok = self.run_once(src)
            if ok:
                return True
            attempt += 1
            if attempt <= self.max_retries:
                logging.warning(f"Retrying {src.name} in {self.retry_backoff}s (attempt {attempt}/{self.max_retries})")
                time.sleep(self.retry_backoff)
        return False

class NewFileHandler(FileSystemEventHandler):
    def __init__(self, cfg: dict, work_q: queue.Queue):
        super().__init__()
        self.cfg = cfg
        self.work_q = work_q
        self.include_exts = {e.lower() for e in cfg["include_extensions"]}
        self.stable_for = int(cfg["stabilization_seconds"])
        self.poll = float(cfg["stabilization_poll_interval"])

    def _maybe_enqueue(self, p: Path):
        if p.is_dir():
            return
        if p.suffix.lower() not in self.include_exts:
            return
        logging.info(f"Detected new media: {p}")
        self.work_q.put(p)

    def on_created(self, event):
        if isinstance(event, FileCreatedEvent):
            self._maybe_enqueue(Path(event.src_path))

    def on_moved(self, event):
        if isinstance(event, FileMovedEvent):
            self._maybe_enqueue(Path(event.dest_path))

def worker_loop(name: str, cfg: dict, work_q: queue.Queue, stop_event: threading.Event):
    transcoder = TranscodeWorker(cfg)
    while not stop_event.is_set():
        try:
            src_path: Path = work_q.get(timeout=0.5)
        except queue.Empty:
            continue
        if not transcoder.submit(src_path):
            work_q.task_done()
            continue
        logging.info(f"[{name}] Waiting for stabilization: {src_path}")
        if not stable_file(src_path, cfg["stabilization_seconds"], cfg["stabilization_poll_interval"]):
            logging.warning(f"[{name}] File disappeared or never stabilized: {src_path}")
            work_q.task_done()
            continue
        ok = transcoder.run_with_retries(src_path)
        if not ok:
            logging.error(f"[{name}] Failed after retries: {src_path}")
        work_q.task_done()

def main():
    parser = argparse.ArgumentParser(description="Watch a directory and transcode new video files.")
    parser.add_argument("-c", "--config", type=str, default="config.yaml", help="Path to YAML config.")
    parser.add_argument("--once", action="store_true", help="Process current files once and exit (no watch).")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"Config not found: {cfg_path}. Create it (see config.example.yaml).", file=sys.stderr)
        sys.exit(1)

    cfg = load_config(cfg_path)
    setup_logging(Path(cfg["log_dir"]), cfg["log_level"])

    watch_dir = Path(cfg["watch_dir"]).resolve()
    out_dir = Path(cfg["output_dir"]).resolve()
    watch_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    include_exts = {e.lower() for e in cfg["include_extensions"]}

    if args.once:
        logging.info("Running in one-shot mode.")
        q = queue.Queue()
        stop_evt = threading.Event()
        with ThreadPoolExecutor(max_workers=cfg["workers"], thread_name_prefix="worker") as pool:
            for i in range(cfg["workers"]):
                pool.submit(worker_loop, f"worker-{i+1}", cfg, q, stop_evt)
            for p in watch_dir.rglob("*") if cfg["recursive"] else watch_dir.glob("*"):
                if p.is_file() and p.suffix.lower() in include_exts:
                    q.put(p)
            q.join()
        logging.info("One-shot processing complete.")
        return

    work_q = queue.Queue()
    stop_event = threading.Event()
    handler = NewFileHandler(cfg, work_q)
    observer = Observer()
    observer.schedule(handler, str(watch_dir), recursive=cfg["recursive"])

    threads = []
    for i in range(cfg["workers"]):
        t = threading.Thread(target=worker_loop, args=(f"worker-{i+1}", cfg, work_q, stop_event), daemon=True)
        t.start()
        threads.append(t)

    def shutdown(signum, frame):
        logging.info(f"Signal {signum} received, shutting down...")
        stop_event.set()
        observer.stop()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    logging.info(f"Watching: {watch_dir} (recursive={cfg['recursive']})")
    observer.start()
    try:
        while observer.is_alive():
            observer.join(1)
    finally:
        stop_event.set()
        observer.stop()
        observer.join()
        while not work_q.empty():
            try:
                work_q.get_nowait()
                work_q.task_done()
            except queue.Empty:
                break
        logging.info("Shutdown complete.")

if __name__ == "__main__":
    main()


import argparse
import os
import shutil
import sys
import time
from pathlib import Path

def copy_slow(src, dst_dir, chunk_bytes=256*1024, sleep=0.5):
    src = Path(src)
    dst_dir = Path(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / src.name

    # Write in chunks to simulate a copying camera/card ingest
    with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
        while True:
            chunk = fsrc.read(chunk_bytes)
            if not chunk:
                break
            fdst.write(chunk)
            fdst.flush()
            os.fsync(fdst.fileno())
            time.sleep(sleep)
    print(f"Simulated ingest complete: {dst}")

def main():
    ap = argparse.ArgumentParser(description="Simulate slow ingest by chunk-copying a file into a directory.")
    ap.add_argument("dest_dir", help="Destination (watch) directory")
    ap.add_argument("source_file", help="Source file to copy slowly")
    ap.add_argument("--chunk-bytes", type=int, default=256*1024, help="Chunk size in bytes (default 262144)")
    ap.add_argument("--sleep", type=float, default=0.5, help="Sleep between chunks in seconds (default 0.5)")
    args = ap.parse_args()
    copy_slow(args.source_file, args.dest_dir, args.chunk_bytes, args.sleep)

if __name__ == "__main__":
    main()

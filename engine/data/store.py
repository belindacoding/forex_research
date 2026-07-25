"""curated 存储层与 manifest（PROJECT_SPEC.md §7.5 的 data_manifest_hash 来源）。

确定性要求：同样的输入必须产生逐字节相同的 parquet 与相同的 manifest_hash。
因此 manifest 不含任何时间戳字段；parquet 用固定压缩参数写出。
"""

from __future__ import annotations

import json
from pathlib import Path

import polars as pl
from blake3 import blake3

from engine.data.paths import DATA_DIR, MANIFEST_PATH

_PARQUET_KWARGS = {"compression": "zstd", "compression_level": 9, "statistics": True}


def write_parquet_deterministic(df: pl.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(path, **_PARQUET_KWARGS)


def file_hash(path: Path) -> str:
    h = blake3()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def load_manifest(path: Path = MANIFEST_PATH) -> dict:
    if path.exists():
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {"version": 1, "files": {}, "manifest_hash": None}


def update_manifest(files: dict[str, Path], path: Path = MANIFEST_PATH, base_dir: Path = DATA_DIR) -> str:
    """登记/更新一组 curated 文件的哈希，返回新的 manifest_hash。

    manifest_hash = blake3(键排序后的 files 映射的规范 JSON)。
    不含时间戳——同样的数据必然得到同样的 hash。
    """
    manifest = load_manifest(path)
    for key, fpath in files.items():
        rel = str(Path(fpath).resolve().relative_to(base_dir.resolve()))
        manifest["files"][rel] = {"blake3": file_hash(fpath), "size": fpath.stat().st_size}
    canonical = json.dumps(manifest["files"], sort_keys=True, separators=(",", ":"))
    manifest["manifest_hash"] = blake3(canonical.encode()).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, sort_keys=True, indent=1, ensure_ascii=False)
        f.write("\n")
    return manifest["manifest_hash"]

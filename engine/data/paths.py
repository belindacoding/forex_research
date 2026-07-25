"""数据目录约定（PROJECT_SPEC.md §5）。"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
CURATED_DIR = DATA_DIR / "curated"
MANIFEST_PATH = DATA_DIR / "manifest.json"


def raw_bi5_path(raw_dir: Path, symbol: str, y: int, m: int, d: int, h: int) -> Path:
    """raw 存储用 1-based 月份目录（URL 的 0-based 转换只发生在下载器内部）。"""
    return raw_dir / "dukascopy" / symbol / f"{y:04d}" / f"{m:02d}" / f"{d:02d}" / f"{h:02d}h_ticks.bi5"


def curated_tick_path(curated_dir: Path, symbol: str, y: int, m: int) -> Path:
    return curated_dir / "ticks" / symbol / f"{y:04d}" / f"{m:02d}.parquet"

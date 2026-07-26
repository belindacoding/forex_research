"""Run Artifact 与复现协议（PROJECT_SPEC.md §7.5，铁律 3/4 的引擎侧强制）。

- run_id = blake3(canonical_config ∥ data_manifest_hash ∥ git_sha ∥ env_hash)[:16]
  同样的输入必然得到同样的 run_id。
- 入口强制（M3 验收硬条款）：
  * dirty working tree → 拒绝运行（RunRejected）
  * trial 未在 ledger 以相同 config_hash 登记 → 拒绝运行
  * 重复提交同一 run_id → 拒绝并指向已有产物
- 写入协议：先写 runs/.tmp/<run_id>/，全部产物落盘后原子 rename 进 runs/。
  失败的 run 不产生 runs/ 条目。
- replay --verify：在临时目录重跑，逐文件比较内容哈希（meta.json 除外——
  其 ts/trial 字段依定义随次变化；meta 的可复现字段单独比对）。

runs/ 由引擎进程独占写入（§2 runtime 角色）；测试一律用 tmp 目录。
"""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

from blake3 import blake3

from engine.backtest.fills import FILL_MODEL_VERSION
from engine.ledger import TrialLedger

RUN_PROTOCOL_VERSION = "run-1.0.0"

# meta.json 中允许随次变化的字段（replay 比对时剔除）
_META_VOLATILE = ("ts", "trial_id")


class RunRejected(Exception):
    pass


# ---------- 规范化与哈希 ----------

def canonical_json_bytes(obj) -> bytes:
    """键排序、紧凑分隔、禁 NaN/Inf 的规范化 JSON。float 用 Python repr
    （最短往返表示），同值必同串——无浮点歧义。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode()


def config_hash(config: dict) -> str:
    return blake3(canonical_json_bytes(config)).hexdigest()


def file_blake3(path: Path) -> str:
    h = blake3()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------- 环境与 git ----------

def git_state(repo_root: Path) -> str:
    """返回 HEAD sha；dirty working tree → RunRejected（铁律：不可复现的
    代码状态不得产生结论）。"""
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root,
                         capture_output=True, text=True, check=True).stdout.strip()
    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=repo_root,
                           capture_output=True, text=True, check=True).stdout.strip()
    if dirty:
        raise RunRejected(
            f"dirty working tree（{len(dirty.splitlines())} 个未提交变更）——"
            "先 commit 再运行（PROJECT_SPEC §11 禁令 8）")
    return sha


def env_manifest(repo_root: Path) -> dict:
    uv_lock = repo_root / "uv.lock"
    try:
        from importlib.metadata import version
        tzdata_ver = version("tzdata")
    except Exception:
        tzdata_ver = "system"          # macOS 用系统 tz database
    try:
        from importlib.metadata import version as _v
        numba_ver = _v("numba")
    except Exception:
        numba_ver = None
    return {
        "python": sys.version.split()[0],
        "os": f"{platform.system()}-{platform.release()}-{platform.machine()}",
        "uv_lock_blake3": file_blake3(uv_lock) if uv_lock.exists() else None,
        "tzdata": tzdata_ver,
        "numba": numba_ver,
        "fill_model_version": FILL_MODEL_VERSION,
        "run_protocol_version": RUN_PROTOCOL_VERSION,
    }


def make_run_id(cfg_hash: str, data_manifest_hash: str,
                git_sha: str, env_hash: str) -> str:
    return blake3(f"{cfg_hash}|{data_manifest_hash}|{git_sha}|{env_hash}"
                  .encode()).hexdigest()[:16]


# ---------- Run 上下文 ----------

@dataclass
class RunContext:
    run_id: str
    runs_dir: Path
    meta: dict
    tmp_dir: Path = field(init=False)
    _committed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self.tmp_dir = self.runs_dir / ".tmp" / self.run_id

    @property
    def final_dir(self) -> Path:
        return self.runs_dir / self.run_id

    def __enter__(self) -> "RunContext":
        if self.final_dir.exists():
            raise RunRejected(
                f"run_id {self.run_id} 已存在：{self.final_dir}——"
                "同输入必同产物，复现验证请走 replay --verify")
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        self.tmp_dir.mkdir(parents=True)
        return self

    def path(self, name: str) -> Path:
        """产物文件路径（trades.parquet 等由调用方写入 tmp_dir）。"""
        return self.tmp_dir / name

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is not None:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)   # 失败不留产物
            return
        (self.tmp_dir / "meta.json").write_bytes(
            canonical_json_bytes(self.meta) + b"\n")
        self.final_dir.parent.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.replace(self.final_dir)                  # 原子 rename
        self._committed = True


def start_run(*, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
              trial_id: str, hypothesis_id: str, stage: str,
              config: dict, data_manifest_hash: str,
              seeds: dict | None = None) -> RunContext:
    """入口强制 + run_id 派生。调用方在 with 块内写产物，正常退出即原子落盘。"""
    cfg_hash = config_hash(config)

    if not ledger.is_registered(trial_id, cfg_hash):
        raise RunRejected(
            f"trial {trial_id!r}（config_hash={cfg_hash[:12]}…）未在 ledger 登记——"
            "每一次试验都必须先登记（铁律 4）")

    sha = git_state(repo_root)                     # dirty → RunRejected
    env = env_manifest(repo_root)
    env_hash = blake3(canonical_json_bytes(env)).hexdigest()
    run_id = make_run_id(cfg_hash, data_manifest_hash, sha, env_hash)

    meta = {
        "run_id": run_id,
        "trial_id": trial_id,
        "hypothesis_id": hypothesis_id,
        "stage": stage,
        "git_sha": sha,
        "data_manifest_hash": data_manifest_hash,
        "config_hash": cfg_hash,
        "env_manifest": env,
        "env_hash": env_hash,
        "seeds": seeds or {},
        "fill_model_version": FILL_MODEL_VERSION,
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    ctx = RunContext(run_id=run_id, runs_dir=runs_dir, meta=meta)
    # config 快照与 meta 一起进产物
    ctx.__enter__()
    (ctx.tmp_dir / "config.json").write_bytes(canonical_json_bytes(config) + b"\n")
    return ctx


# ---------- replay --verify ----------

def replay_verify(runs_dir: Path, run_id: str,
                  rerun: Callable[[Path], None]) -> dict:
    """在临时目录重跑并逐文件比较内容哈希（§7.5 复现验证的正规通道，
    不受"拒绝重复 run_id"限制）。

    rerun(tmp: Path)：调用方在 tmp 下重建全部产物文件（不含 meta.json）。
    返回 {"identical": bool, "files": {name: {"original","replay","match"}}}。
    """
    original = runs_dir / run_id
    if not original.exists():
        raise RunRejected(f"run {run_id} 不存在")
    report: dict = {"run_id": run_id, "files": {}, "identical": True}
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        rerun(tmp)
        names = sorted({p.name for p in original.iterdir() if p.is_file()}
                       | {p.name for p in tmp.iterdir() if p.is_file()})
        for name in names:
            if name == "meta.json":
                continue
            o, r = original / name, tmp / name
            oh = file_blake3(o) if o.exists() else None
            rh = file_blake3(r) if r.exists() else None
            match = oh is not None and oh == rh
            report["files"][name] = {"original": oh, "replay": rh, "match": match}
            if not match:
                report["identical"] = False
    return report

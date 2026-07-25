#!/usr/bin/env python3
"""MT5 headless 编排（M2.5）：tester 运行 + 环境确定性裁决。

用法:
    uv run python tools/mt5_runner.py determinism --runs 5 \
        --from-date 2025.06.03 --to-date 2025.06.04

determinism 子命令是 M2.5 的验收测试：同一 .ex5 + 同一 tick 数据连跑
N 次，比较结构化决策/成交序列（crucible_decisions.csv / crucible_trades.csv，
整数量化域）的 sha256——逐字节一致则 Wine 环境获得 parity 资格；
任何一次不一致按 PROJECT_SPEC §10 M2.5 退回 Windows 方案。

meta 记录：terminal build、ex5 哈希、wine 版本、每次运行的输出哈希。
产物写到 Wine prefix 的 crucible/determinism/ 下，不入库。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

PREFIX = Path.home() / "Library/Application Support/net.metaquotes.wine.metatrader5"
DRIVE_C = PREFIX / "drive_c"
MT5 = DRIVE_C / "Program Files/MetaTrader 5"
CRUCIBLE = DRIVE_C / "crucible"
WINE_SH = Path(__file__).resolve().parent / "mt5" / "wine64.sh"

# FILE_COMMON 的落点（wine 用户名不定，用 glob 定位）
COMMON_GLOB = "users/*/AppData/Roaming/MetaQuotes/Terminal/Common/Files"

OUT_FILES = ("crucible_decisions.csv", "crucible_trades.csv")


def _common_files_dirs() -> list[Path]:
    dirs = list(DRIVE_C.glob(COMMON_GLOB))
    # portable 模式下 Common 也可能在安装目录旁
    alt = MT5.parent / "Common" / "Files"
    if alt.is_dir():
        dirs.append(alt)
    return dirs


def _clean_outputs() -> None:
    for d in _common_files_dirs():
        for name in OUT_FILES:
            (d / name).unlink(missing_ok=True)


def _collect_outputs() -> dict[str, Path]:
    found: dict[str, Path] = {}
    for d in _common_files_dirs():
        for name in OUT_FILES:
            p = d / name
            if p.exists():
                found[name] = p
    return found


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _terminal_build() -> str | None:
    logs = sorted((MT5 / "logs").glob("2*.log"))
    if not logs:
        return None
    text = logs[-1].read_bytes().decode("utf-16-le", errors="ignore")
    m = re.findall(r"MetaTrader 5 x64 build (\d+)", text)
    return m[-1] if m else None


def _run_tester(ini_name: str, timeout: int = 600) -> None:
    subprocess.run(
        ["bash", str(WINE_SH), "terminal64.exe", "/portable",
         f"/config:C:\\crucible\\{ini_name}"],
        check=False, timeout=timeout,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _write_tester_ini(name: str, expert: str, from_date: str, to_date: str) -> None:
    (CRUCIBLE / name).write_text(
        "; 由 tools/mt5_runner.py 生成\n"
        "[Tester]\n"
        f"Expert=Crucible\\{expert}\n"
        "Symbol=XAUUSD.CRU\n"
        "Period=M1\n"
        "Model=4\n"
        f"FromDate={from_date}\n"
        f"ToDate={to_date}\n"
        "Deposit=100000\n"
        "Leverage=100\n"
        "ShutdownTerminal=1\n")


def cmd_determinism(args: argparse.Namespace) -> int:
    ex5 = MT5 / "MQL5/Experts/Crucible" / f"{args.expert}.ex5"
    if not ex5.exists():
        print(f"✗ {ex5} 不存在——先编译部署（见 docs/mt5-runbook.md）", file=sys.stderr)
        return 2

    _write_tester_ini("tester_ref.ini", args.expert, args.from_date, args.to_date)
    out_dir = CRUCIBLE / "determinism"
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True)

    meta = {
        "expert": args.expert,
        "ex5_sha256": _sha(ex5),
        "from": args.from_date, "to": args.to_date,
        "runs": [],
    }
    hash_sets: list[tuple[str, ...]] = []
    for i in range(args.runs):
        _clean_outputs()
        _run_tester("tester_ref.ini")
        found = _collect_outputs()
        missing = [n for n in OUT_FILES if n not in found]
        if missing:
            print(f"✗ 第 {i+1} 次运行缺输出 {missing}——EA 未产出结构化序列",
                  file=sys.stderr)
            return 3
        run_dir = out_dir / f"run{i+1}"
        run_dir.mkdir()
        hashes = {}
        for name, p in found.items():
            shutil.copy2(p, run_dir / name)
            hashes[name] = _sha(p)
        build = _terminal_build()
        meta["runs"].append({"n": i + 1, "build": build, **hashes})
        hash_sets.append(tuple(hashes[n] for n in OUT_FILES))
        print(f"run {i+1}/{args.runs}: build={build} "
              + " ".join(f"{n}={hashes[n][:12]}" for n in OUT_FILES))

    builds = {r["build"] for r in meta["runs"]}
    identical = len(set(hash_sets)) == 1
    meta["identical"] = identical
    meta["single_build"] = len(builds) == 1
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=1))

    if not meta["single_build"]:
        print(f"✗ 运行期间 build 变化 {builds}——LiveUpdate 干扰，结论无效，重跑")
        return 4
    n_rows = sum(1 for _ in (out_dir / "run1" / OUT_FILES[1]).open())
    print(f"\n{'✓ 确定性通过' if identical else '✗ 确定性失败'}："
          f"{args.runs} 次运行 {'全部' if identical else '存在不'}一致"
          f"（build {builds.pop()}，trades 行数 {n_rows}，meta: {out_dir/'meta.json'}）")
    if not identical:
        print("  按 PROJECT_SPEC §10 M2.5：Wine 环境不合格，退回 Windows VM/专用机")
    return 0 if identical else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("determinism", help="M2.5 环境确定性裁决（N 次重复运行）")
    d.add_argument("--runs", type=int, default=5)
    d.add_argument("--expert", default="CrucibleRef")
    d.add_argument("--from-date", default="2025.06.03")
    d.add_argument("--to-date", default="2025.06.04")
    d.set_defaults(fn=cmd_determinism)
    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())

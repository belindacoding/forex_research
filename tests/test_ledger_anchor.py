"""M5：ledger 外部锚（m5-backlog 3）——CI 侧锚对账工具的拒绝路径。"""

import json
import subprocess
import sys
from pathlib import Path

from engine.ledger import TrialLedger
from helpers_m5 import seed_typed_verdict

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools" / "ledger_anchor.py"


def _run(*args):
    return subprocess.run([sys.executable, str(TOOL), *args],
                          capture_output=True, text=True)


def _seed(path: Path, n=3) -> TrialLedger:
    led = TrialLedger(path)
    for i in range(n):
        led.append({"trial_id": f"T-{i}", "hypothesis_id": "H-001",
                    "stage": "S3", "config_hash": f"c{i}",
                    "status": "registered"})
    return led


def test_first_anchor_then_append_only_ok(tmp_path):
    lpath = tmp_path / "trials.jsonl"
    led = _seed(lpath)
    anchor = tmp_path / "anchor.json"
    r1 = _run("--ledger", str(lpath), "--anchor", str(anchor), "--bootstrap")
    assert r1.returncode == 0 and "首次建锚" in r1.stdout
    a = json.loads(anchor.read_text())
    assert a["n_entries"] == 3
    # 追加后再对账：通过并推进锚
    led.append({"trial_id": "T-9", "hypothesis_id": "H-001", "stage": "S3",
                "config_hash": "c9", "status": "registered"})
    r2 = _run("--ledger", str(lpath), "--anchor", str(anchor))
    assert r2.returncode == 0 and "对账通过" in r2.stdout
    assert json.loads(anchor.read_text())["n_entries"] == 4


def test_truncation_and_rewrite_detected(tmp_path):
    lpath = tmp_path / "trials.jsonl"
    led = _seed(lpath, n=4)
    anchor = tmp_path / "anchor.json"
    assert _run("--ledger", str(lpath), "--anchor", str(anchor),
                "--bootstrap").returncode == 0

    # 整套伪造：截短两行并重建自洽链 + head——本地校验过得了，锚过不了
    entries = led.entries()[:2]
    from blake3 import blake3
    lpath.unlink(), led.head_path.unlink()
    led2 = TrialLedger(lpath)
    for e in entries:
        e = {k: v for k, v in e.items() if k != "prev_hash"}
        led2.append(e)
    r = _run("--ledger", str(lpath), "--anchor", str(anchor))
    assert r.returncode == 1
    assert "截断" in r.stdout or "回滚" in r.stdout

    # 重写历史（等长但内容不同的自洽链）同样被锚检出
    lpath.unlink(), led2.head_path.unlink()
    led3 = TrialLedger(lpath)
    for i in range(4):
        led3.append({"trial_id": f"F-{i}", "hypothesis_id": "H-002",
                     "stage": "S3", "config_hash": f"f{i}",
                     "status": "registered"})
    r2 = _run("--ledger", str(lpath), "--anchor", str(anchor))
    assert r2.returncode == 1 and "改写" in r2.stdout
    assert blake3(b"x").hexdigest()  # blake3 已导入（防未用告警）


def test_verify_only_catches_broken_chain(tmp_path):
    lpath = tmp_path / "trials.jsonl"
    _seed(lpath)
    lines = lpath.read_text().splitlines()
    doctored = json.loads(lines[1])
    doctored["status"] = "completed"
    lines[1] = json.dumps(doctored, ensure_ascii=False, sort_keys=True)
    lpath.write_text("\n".join(lines) + "\n")
    r = _run("--ledger", str(lpath), "--verify-only")
    assert r.returncode == 1 and "校验失败" in r.stdout


def test_verify_only_empty_ledger_ok(tmp_path):
    r = _run("--ledger", str(tmp_path / "none.jsonl"), "--verify-only")
    assert r.returncode == 0


def test_illegal_transition_row_caught_in_ci_verify(tmp_path):
    """绕过 record_transition 直接 append 的跳级 transition 行——锁内
    检查管不到，CI 面兜底必须报警（M5）。"""
    lpath = tmp_path / "trials.jsonl"
    led = TrialLedger(lpath)
    led.append({"trial_id": "pipeline:H-007", "hypothesis_id": "H-007",
                "stage": "s4", "config_hash": "-", "status": "transition"})
    r = _run("--ledger", str(lpath), "--verify-only")
    assert r.returncode == 1 and "非法状态迁移" in r.stdout


def test_duplicate_holdout_rows_caught_in_ci_verify(tmp_path):
    lpath = tmp_path / "trials.jsonl"
    led = TrialLedger(lpath)
    led.record_transition("H-007", "s1", "-", prereg_hash="pre")
    for stage, status in (("S2", "s2"), ("S3", "s3"), ("S4", "s4")):
        led.append({"trial_id": f"T-{stage}", "hypothesis_id": "H-007",
                    "stage": stage, "config_hash": "-",
                    "status": "completed", "run_id": f"r-{stage}"})
        seed_typed_verdict(
            led, "H-007", stage, status,
            source_trial_id=f"T-{stage}", source_run_id=f"r-{stage}")
        led.record_transition("H-007", status, "-", prereg_hash="pre")
    for _ in range(2):
        led.append({"trial_id": "holdout:H-007", "hypothesis_id": "H-007",
                    "stage": "S5", "config_hash": "-",
                    "status": "holdout_unlocked"})
    r = _run("--ledger", str(lpath), "--verify-only")
    assert r.returncode == 1 and "重复 holdout 解锁" in r.stdout


def test_prereg_hash_rewrite_caught_in_ci_verify(tmp_path):
    lpath = tmp_path / "trials.jsonl"
    led = TrialLedger(lpath)
    led.record_transition("H-007", "s1", "-", prereg_hash="frozen")
    led.append({"trial_id": "T-S2", "hypothesis_id": "H-007",
                "stage": "S2", "config_hash": "-",
                "status": "completed", "run_id": "r-S2"})
    # 绕过 record_transition 直接伪造一个换过预注册内容的合法目标状态。
    led.append({"trial_id": "pipeline:H-007", "hypothesis_id": "H-007",
                "stage": "s2", "config_hash": "-", "status": "transition",
                "prereg_hash": "rewritten"})
    r = _run("--ledger", str(lpath), "--verify-only")
    assert r.returncode == 1 and "prereg_hash" in r.stdout


def test_completed_run_without_typed_verdict_caught_in_ci_verify(tmp_path):
    lpath = tmp_path / "trials.jsonl"
    led = TrialLedger(lpath)
    led.record_transition("H-007", "s1", "-", prereg_hash="frozen")
    led.append({"trial_id": "T-S2", "hypothesis_id": "H-007",
                "stage": "S2", "config_hash": "-",
                "status": "completed", "run_id": "r-S2"})
    # 绕过 record_transition 伪造“有 run 就晋级”；CI 必须识别缺 verdict。
    led.append({"trial_id": "pipeline:H-007", "hypothesis_id": "H-007",
                "stage": "s2", "config_hash": "-", "status": "transition",
                "prereg_hash": "frozen"})
    r = _run("--ledger", str(lpath), "--verify-only")
    assert r.returncode == 1 and "typed verdict" in r.stdout


def test_missing_anchor_requires_explicit_bootstrap(tmp_path):
    lpath = tmp_path / "trials.jsonl"
    _seed(lpath)
    anchor = tmp_path / "anchor.json"
    r = _run("--ledger", str(lpath), "--anchor", str(anchor))
    assert r.returncode == 1
    assert "bootstrap" in r.stdout
    assert not anchor.exists()

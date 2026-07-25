"""M3 Trial Ledger 测试：哈希链、篡改暴露、O_APPEND 语义（PROJECT_SPEC.md §7.6）。"""

import json

import pytest

from engine.ledger import LedgerError, TrialLedger


def _entry(i: int, status: str = "registered", hyp: str = "H-001") -> dict:
    return {"trial_id": f"t{i:03d}", "hypothesis_id": hyp, "stage": "S3",
            "config_hash": f"c{i:03d}", "status": status}


def test_append_and_verify_chain(tmp_path):
    led = TrialLedger(tmp_path / "trials.jsonl")
    for i in range(5):
        led.append(_entry(i))
    assert led.verify_chain() == 5
    assert led.is_registered("t003") and not led.is_registered("t999")


def test_tamper_breaks_chain(tmp_path):
    path = tmp_path / "trials.jsonl"
    led = TrialLedger(path)
    for i in range(4):
        led.append(_entry(i))
    lines = path.read_text().splitlines()
    doctored = json.loads(lines[1])
    doctored["status"] = "completed"               # 篡改中间一行
    lines[1] = json.dumps(doctored, ensure_ascii=False, sort_keys=True)
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(LedgerError, match="哈希链断裂"):
        led.verify_chain()


def test_deletion_breaks_chain(tmp_path):
    path = tmp_path / "trials.jsonl"
    led = TrialLedger(path)
    for i in range(4):
        led.append(_entry(i))
    lines = path.read_text().splitlines()
    del lines[2]                                    # "只登记成功的试验"式删除
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(LedgerError):
        led.verify_chain()


def test_family_count_includes_failed_and_abandoned(tmp_path):
    led = TrialLedger(tmp_path / "trials.jsonl")
    led.append(_entry(0, "registered"))
    led.append(_entry(1, "registered"))
    led.append({**_entry(1), "status": "failed"})   # 状态迁移行不重复计数
    led.append(_entry(2, "registered", hyp="H-002"))
    assert led.count_family("H-001") == 2
    assert led.count_family("H-002") == 1


def test_missing_required_field_rejected(tmp_path):
    led = TrialLedger(tmp_path / "trials.jsonl")
    with pytest.raises(LedgerError, match="缺字段"):
        led.append({"trial_id": "x", "status": "registered"})

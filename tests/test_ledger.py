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
    assert led.is_registered("t003", "c003")
    assert not led.is_registered("t999", "c999")


def test_registration_binds_config_and_status(tmp_path):
    """登记门禁：failed 状态行不算登记；config_hash 不匹配不算登记
    （Codex 审查 2026-07-25：旧实现任何状态、任何 config 都放行）。"""
    led = TrialLedger(tmp_path / "trials.jsonl")
    led.append(_entry(1))
    led.append({**_entry(2), "status": "failed"})   # 只有 failed 行，无登记行
    assert led.is_registered("t001", "c001")
    assert not led.is_registered("t001", "c-other")  # 换 config 必须重新登记
    assert not led.is_registered("t002", "c002")     # failed ≠ registered


def test_truncation_detected_by_head(tmp_path):
    """删除或改写最后一行：行间哈希链仍自洽，必须靠受保护 head 暴露
    （Codex 审查 2026-07-25）。"""
    path = tmp_path / "trials.jsonl"
    led = TrialLedger(path)
    for i in range(4):
        led.append(_entry(i))
    lines = path.read_text().splitlines()
    # 攻击 1：删掉最近一条（隐藏最近的失败试验）
    path.write_text("\n".join(lines[:-1]) + "\n")
    with pytest.raises(LedgerError, match="head"):
        led.verify_chain()
    # 攻击 2：改写最后一行（prev_hash 不变，链仍自洽）
    doctored = json.loads(lines[-1])
    doctored["status"] = "completed"
    lines[-1] = json.dumps(doctored, ensure_ascii=False, sort_keys=True)
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(LedgerError, match="head"):
        led.verify_chain()
    # 攻击 3：整个文件删除但 head 残留
    path.unlink()
    with pytest.raises(LedgerError, match="删除"):
        led.verify_chain()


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


def test_truncate_then_append_rewash_detected(tmp_path):
    """截断后再 append 会基于新链尾生成合法 head——append 必须先对账
    旧 head，拒绝在被篡改的文件上继续写（Codex 二审 2026-07-25）。"""
    path = tmp_path / "trials.jsonl"
    led = TrialLedger(path)
    for i in range(4):
        led.append(_entry(i))
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:-1]) + "\n")     # 删掉最后一行
    with pytest.raises(LedgerError, match="head 不一致"):
        led.append(_entry(9))                          # 洗白尝试被拒
    with pytest.raises(LedgerError):
        led.verify_chain()                             # 链仍然是坏的


def test_truncate_to_empty_detected(tmp_path):
    path = tmp_path / "trials.jsonl"
    led = TrialLedger(path)
    led.append(_entry(0))
    path.write_text("")                                # 截成空文件
    with pytest.raises(LedgerError, match="截断"):
        led.verify_chain()


def test_lifecycle_latest_row_semantics(tmp_path):
    """登记被 running/completed/failed 消耗后不得直接复用（latest-row）。"""
    led = TrialLedger(tmp_path / "trials.jsonl")
    led.append(_entry(1))
    assert led.is_registered("t001", "c001", hypothesis_id="H-001", stage="S3")
    assert not led.is_registered("t001", "c001", hypothesis_id="H-002")  # 绑定 hypothesis
    assert not led.is_registered("t001", "c001", stage="S8")             # 绑定 stage
    led.append({**_entry(1), "status": "running"})
    assert not led.is_registered("t001", "c001")       # 已消耗
    led.append(_entry(1))                              # 重新登记
    assert led.is_registered("t001", "c001")

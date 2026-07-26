"""FTMO ruleset schema / 校验器 / verified_on 时效告警（M4 验收）。"""

from __future__ import annotations

import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from engine.ftmo.ruleset import (Ruleset, age_warnings, load_ruleset,
                                 pct_amount_micro, ruleset_hash)

REPO = Path(__file__).resolve().parents[1]
CANONICAL = REPO / "rulesets" / "ftmo_challenge_2026_two_step_standard.yaml"


@pytest.fixture()
def rs() -> Ruleset:
    return load_ruleset(CANONICAL)


def _raw() -> dict:
    return yaml.safe_load(CANONICAL.read_text(encoding="utf-8"))


# ---------- 正例：仓库内的正式 ruleset ----------

def test_canonical_yaml_loads(rs):
    assert rs.ruleset_id == "ftmo_challenge_2026_two_step_standard"
    assert rs.verified_on == date(2026, 7, 25)
    assert len(rs.source_url) == 3
    assert [p.name for p in rs.phases] == ["phase1", "phase2"]
    p1, p2 = rs.phases
    assert p1.profit_target_pct == 10 and p2.profit_target_pct == 5
    for p in (p1, p2):
        assert p.min_trading_days == 4
        assert p.max_daily_loss.limit_pct == 5
        assert p.max_daily_loss.anchor == "balance_at_reset"
        assert p.max_daily_loss.counter == "equity"
        assert p.max_daily_loss.limit_basis == "initial_balance"
        assert p.max_daily_loss.reset == "00:00 Europe/Prague"
        assert p.max_total_loss.limit_pct == 10
        assert p.max_total_loss.drawdown_type == "static"
    assert rs.restrictions == {}


def test_phase_lookup(rs):
    assert rs.phase("phase2").profit_target_pct == 5
    with pytest.raises(KeyError):
        rs.phase("funded")


def test_ruleset_hash_stable_and_content_bound(rs):
    h1, h2 = ruleset_hash(rs), ruleset_hash(load_ruleset(CANONICAL))
    assert h1 == h2 and len(h1) == 64
    raw = _raw()
    raw["phases"][0]["profit_target_pct"] = 8
    assert ruleset_hash(Ruleset.model_validate(raw)) != h1


# ---------- fail-closed：未实现口径 / 非法值一律拒绝 ----------

def _reject(mutate):
    raw = _raw()
    mutate(raw)
    with pytest.raises(ValidationError):
        Ruleset.model_validate(raw)


def test_reject_trailing_drawdown():
    _reject(lambda r: r["phases"][0]["max_total_loss"].__setitem__(
        "drawdown_type", "trailing"))


def test_reject_unknown_anchor():
    _reject(lambda r: r["phases"][0]["max_daily_loss"].__setitem__(
        "anchor", "equity_at_reset"))


def test_reject_balance_counter():
    _reject(lambda r: r["phases"][0]["max_daily_loss"].__setitem__(
        "counter", "balance"))


def test_reject_nonempty_restrictions():
    _reject(lambda r: r.__setitem__("restrictions", {"news_window": True}))


def test_reject_reset_without_tz():
    _reject(lambda r: r["phases"][0]["max_daily_loss"].__setitem__(
        "reset", "00:00"))


def test_reject_unknown_tz():
    _reject(lambda r: r["phases"][0]["max_daily_loss"].__setitem__(
        "reset", "00:00 Europe/Atlantis"))


def test_reject_non_midnight_reset():
    _reject(lambda r: r["phases"][0]["max_daily_loss"].__setitem__(
        "reset", "17:00 America/New_York"))


def test_reject_nonfinite_and_out_of_range_pct():
    for bad in (float("nan"), float("inf"), 0, -5, 101):
        _reject(lambda r, b=bad: r["phases"][0]["max_daily_loss"].__setitem__(
            "limit_pct", b))


def test_reject_duplicate_phase_names():
    def mutate(r):
        r["phases"][1]["name"] = "phase1"
    _reject(mutate)


def test_reject_extra_field_and_empty_lists():
    _reject(lambda r: r.__setitem__("payout_split", 80))
    _reject(lambda r: r.__setitem__("source_url", []))
    _reject(lambda r: r.__setitem__("phases", []))


def test_reject_boolean_and_string_numerics():
    """extra=forbid 挡不住 lax 类型转换：true→1.0 / "10"→10.0 会因 YAML
    手误静默放宽规则（M4 二审 2026-07-26）。strict 模式必须全部拒绝。"""
    _reject(lambda r: r["phases"][0].__setitem__("profit_target_pct", True))
    _reject(lambda r: r["phases"][0].__setitem__("min_trading_days", True))
    _reject(lambda r: r["phases"][0].__setitem__("profit_target_pct", "10"))
    _reject(lambda r: r["phases"][0].__setitem__("min_trading_days", 4.0))
    _reject(lambda r: r["phases"][0]["max_daily_loss"].__setitem__(
        "limit_pct", True))
    # YAML 无引号的 00:00 被解析为六十进制 int 0——strict str 拒绝
    _reject(lambda r: r["phases"][0]["max_daily_loss"].__setitem__("reset", 0))


def test_containers_are_immutable(rs):
    assert isinstance(rs.phases, tuple)
    assert isinstance(rs.source_url, tuple)


def test_restrictions_truly_immutable(rs):
    """三审复现：restrictions 曾是可变 dict，加载后可注入 news_window
    绕过校验。容器层必须封死。"""
    with pytest.raises(TypeError):
        rs.restrictions["news_window"] = True
    assert dict(rs.restrictions) == {}
    assert rs.model_dump(mode="json")["restrictions"] == {}   # 序列化不受影响


def test_verified_on_rejects_unix_timestamp_and_datetime():
    """三审复现：strict=False 的 date 曾把 Unix 整数 1784937600 解析成
    2026-07-25——时效检查的输入不允许这种歧义。"""
    _reject(lambda r: r.__setitem__("verified_on", 1784937600))
    _reject(lambda r: r.__setitem__("verified_on", True))
    _reject(lambda r: r.__setitem__("verified_on", 20260725.0))
    from datetime import datetime as _dt
    _reject(lambda r: r.__setitem__("verified_on", _dt(2026, 7, 25, 12, 0)))


def test_source_url_rejects_sets_and_non_http():
    _reject(lambda r: r.__setitem__("source_url", {"https://a.example/x"}))  # set
    _reject(lambda r: r.__setitem__("source_url", "https://a.example/x"))    # 标量
    _reject(lambda r: r.__setitem__("source_url", ["ftp://a.example/x"]))
    _reject(lambda r: r.__setitem__("source_url", ["https://a.example/x", ""]))
    _reject(lambda r: r.__setitem__("source_url", [42]))


def test_duplicate_yaml_keys_rejected(tmp_path):
    """四审复现：yaml.safe_load 对重复键 last-wins——limit_pct 写两次
    静默加载为后值，pydantic 看不到被覆盖的风险规则。嵌套 block 与
    flow mapping 都必须拒绝。"""
    text = CANONICAL.read_text(encoding="utf-8")
    block = tmp_path / "block.yaml"
    block.write_text(text.replace(
        "      limit_pct: 5                 # 用户确认 2026-07-25",
        "      limit_pct: 5\n      limit_pct: 50", 1), encoding="utf-8")
    with pytest.raises(ValueError, match="重复键"):
        load_ruleset(block)
    flow = tmp_path / "flow.yaml"
    flow.write_text(text.replace(
        "max_total_loss: {limit_pct: 10, basis: initial_balance, drawdown_type: static}",
        "max_total_loss: {limit_pct: 10, limit_pct: 50, basis: initial_balance, "
        "drawdown_type: static}", 1), encoding="utf-8")
    with pytest.raises(ValueError, match="重复键"):
        load_ruleset(flow)


def test_load_rejects_non_mapping(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text("- just\n- a list\n")
    with pytest.raises(ValueError):
        load_ruleset(p)


# ---------- 百分比 → micro 整数金额（精确、悲观取整） ----------

def test_pct_amount_micro_exact():
    initial = 100_000 * 1_000_000            # $100k in micro
    assert pct_amount_micro(initial, 5, rounding="floor") == 5_000_000_000
    assert pct_amount_micro(initial, 10, rounding="floor") == 10_000_000_000
    assert pct_amount_micro(initial, 5.0, rounding="floor") == 5_000_000_000


def test_pct_amount_micro_rounding_direction():
    # 0.1% of 999_999 micro = 999.999 → floor 999（限额更严），ceil 1000（目标更严）
    assert pct_amount_micro(999_999, 0.1, rounding="floor") == 999
    assert pct_amount_micro(999_999, 0.1, rounding="ceil") == 1000
    with pytest.raises(ValueError):
        pct_amount_micro(1, 5, rounding="nearest")


# ---------- verified_on 时效（M4 验收：>90 天 CI 告警有测试） ----------

def test_age_warnings_boundaries(rs):
    v = rs.verified_on
    assert age_warnings(rs, today=v) == []
    assert age_warnings(rs, today=v + timedelta(days=90)) == []
    w = age_warnings(rs, today=v + timedelta(days=91))
    assert len(w) == 1 and "91 天" in w[0]
    fut = age_warnings(rs, today=v - timedelta(days=1))
    assert len(fut) == 1 and "在未来" in fut[0]


def _run_tool(rulesets_dir: Path, *flags: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "tools/check_rulesets.py", str(rulesets_dir), *flags],
        cwd=REPO, capture_output=True, text=True)


def _write_ruleset(dir_: Path, verified_on: str) -> None:
    raw = _raw()
    raw["verified_on"] = verified_on
    dir_.mkdir(exist_ok=True)
    (dir_ / "rs.yaml").write_text(yaml.dump(raw), encoding="utf-8")


def test_check_rulesets_cli(tmp_path):
    today = date.today()

    fresh = tmp_path / "fresh"
    _write_ruleset(fresh, today.isoformat())
    r = _run_tool(fresh)
    assert r.returncode == 0 and "⚠" not in r.stdout

    stale = tmp_path / "stale"
    _write_ruleset(stale, (today - timedelta(days=120)).isoformat())
    r = _run_tool(stale)
    # 本地日期与工具的 UTC 日期可能差一天，不锁精确天数
    assert r.returncode == 0 and "已过 12" in r.stdout       # 告警但不失败
    assert _run_tool(stale, "--strict").returncode == 1     # CI 硬门可选

    future = tmp_path / "future"
    _write_ruleset(future, (today + timedelta(days=3)).isoformat())
    assert _run_tool(future).returncode == 1                # 未来日期 = 数据有误

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "rs.yaml").write_text("ruleset_id: x\n")      # 缺必填字段
    assert _run_tool(broken).returncode == 1

    empty = tmp_path / "empty"
    empty.mkdir()
    assert _run_tool(empty).returncode == 1                 # 无 YAML 也算失败


def test_check_rulesets_github_annotations(tmp_path):
    """CI 用 --github 输出 annotation：超期 → ::warning，schema 错误 /
    未来日期 → ::error 且 job 失败（M4 二审：告警必须真出现在 CI 上）。"""
    today = date.today()
    stale = tmp_path / "stale"
    _write_ruleset(stale, (today - timedelta(days=200)).isoformat())
    r = _run_tool(stale, "--github")
    assert r.returncode == 0 and "::warning file=" in r.stdout

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "rs.yaml").write_text("ruleset_id: x\n")
    r = _run_tool(broken, "--github")
    assert r.returncode == 1 and "::error file=" in r.stdout
    assert "\n" not in max(
        (ln for ln in r.stdout.splitlines() if ln.startswith("::error")),
        key=len)   # annotation 单行


def test_repo_rulesets_dir_passes_check():
    assert _run_tool(REPO / "rulesets").returncode == 0


def test_ci_and_governance_wiring():
    """二审/三审阻断项回归：freshness 检查必须调用真实脚本、装依赖、
    不吞错，且并入 check job（两个 job 共享 setup-uv 缓存有并发保存
    竞态）；rulesets/ 必须进 CODEOWNERS、pre-push 与 CI protected-paths
    正则、§2 角色矩阵（只改 pre-commit 不构成保护）。"""
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "check_rulesets.py rulesets/ --github" in ci
    assert "check_ruleset_freshness" not in ci
    assert "ruleset-freshness" not in ci             # 已并入 check job
    assert "|| echo" not in ci
    assert ci.count("astral-sh/setup-uv") == 1       # 单 job 用 uv：无缓存竞态
    # 四审：annotation 步骤必须先于 make check——否则 make check 里的
    # 无 --github 检查先失败，::error annotation 永远不执行
    assert (ci.index("check_rulesets.py rulesets/ --github")
            < ci.index("- run: make check"))
    assert not ci.endswith("\n\n") and ci.endswith("\n")   # git diff --check 干净
    assert "|rulesets/" in ci        # protected-paths 正则
    assert "/rulesets/" in (REPO / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    prepush = (REPO / ".githooks" / "pre-push").read_text(encoding="utf-8")
    assert "|rulesets/" in prepush
    # 四审：pre-push 保护清单与 CI protected-paths 对齐（顶层治理文件）
    for token in ("Makefile", "pyproject\\.toml", "uv\\.lock",
                  "CLAUDE\\.md", "PROJECT_SPEC\\.md"):
        assert token in prepush
    # 三审：新分支必须与 merge-base/空树比对，不得 diff 工作树
    assert "merge-base" in prepush
    assert "4b825dc642cb6eb9a060e54bf8d69288fbee4904" in prepush
    assert '"rulesets/"' in (REPO / ".githooks" / "pre-commit").read_text(encoding="utf-8")
    spec = (REPO / "PROJECT_SPEC.md").read_text(encoding="utf-8")
    assert "`rulesets/`、`mql5/include/Crucible/`" in spec   # §2 行
    assert "├── rulesets/" in spec                            # 仓库树


def test_pre_push_new_branch_diffs_against_base(tmp_path):
    """三审复现：remote sha 全零（新远端分支）时 RANGE 曾是单参数
    local_sha——即『working tree vs commit』，干净树下恒空，受保护
    路径警告从不触发。修复后经 merge-base/空树基准列出推送内容。"""
    repo = tmp_path / "r"
    repo.mkdir()

    def g(*a):
        return subprocess.run(["git", *a], cwd=repo, capture_output=True,
                              text=True, check=True)

    g("init", "-q")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    (repo / "engine").mkdir()
    (repo / "engine" / "x.py").write_text("x = 1\n")
    g("add", ".")
    g("commit", "-qm", "c")
    sha = g("rev-parse", "HEAD").stdout.strip()
    r = subprocess.run(
        ["bash", str(REPO / ".githooks" / "pre-push")], cwd=repo,
        capture_output=True, text=True,
        input=f"refs/heads/main {sha} refs/heads/main {'0' * 40}\n")
    assert r.returncode == 0
    assert "engine/x.py" in r.stderr                 # 警告列出受保护路径

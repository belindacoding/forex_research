"""Hypothesis 文件格式：三类 schema 的模板与校验器（PROJECT_SPEC.md §7.7）。

文件 = YAML frontmatter + Markdown 正文。校验器按 frontmatter 的 `kind`
检查必填字段与必填章节；`market_edge` 必须填「谁在亏钱」——填不出来
就不进入 S1（CLAUDE.md 必做 3）。占位符（<...> / 空节 / TODO）判不通过。

`status` 字段由迁移工具写入（transitions.py），权威在 ledger；校验器
只验证词汇合法。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from blake3 import blake3

from engine.pipeline.state import STATUSES

HYPOTHESIS_SCHEMA_VERSION = "hyp-1.2.0"  # S1 后冻结预注册语义面

KINDS = ("market_edge", "execution_diagnostic", "risk_control")

# 各 kind 的必填 frontmatter 键与必填正文章节（## 标题）
_FRONT_REQUIRED = {
    "market_edge": ("id", "kind", "cell", "symbol", "status",
                    "applicable_breaks"),
    "execution_diagnostic": ("id", "kind", "symbol", "status", "data_source"),
    "risk_control": ("id", "kind", "symbol", "status", "data_source"),
}

_SECTIONS_REQUIRED = {
    "market_edge": ("假设", "谁在亏钱", "可证伪预测", "预注册判定标准",
                    "结构断点检验", "结论"),
    "execution_diagnostic": ("诊断的执行问题", "度量方式", "改进判据", "结论"),
    "risk_control": ("约束目标", "度量方式", "过约束的代价评估", "结论"),
}

# market_edge 预注册判定标准里必须出现的条目（§7.7 模板的六行）
_PREREG_FIELDS = ("样本量下限", "显著性阈值", "参数搜索空间大小",
                  "walk-forward 方案", "holdout 衰减允许值", "提前终止条件")

_ID_RE = re.compile(r"^H-\d{3,}$")
_PLACEHOLDER_RE = re.compile(r"^\s*(<[^>]*>|TODO.*|待填.*)?\s*$", re.IGNORECASE)


class HypothesisError(Exception):
    pass


@dataclass
class Hypothesis:
    path: Path
    front: dict
    sections: dict[str, str]          # 章节标题 → 正文
    raw: bytes = field(repr=False, default=b"")

    @property
    def id(self) -> str:
        return self.front["id"]

    @property
    def kind(self) -> str:
        return self.front["kind"]

    @property
    def status(self) -> str:
        return self.front["status"]


def parse_hypothesis(path: Path) -> Hypothesis:
    raw = Path(path).read_bytes()
    text = raw.decode("utf-8")
    m = re.match(r"\A---\n(.*?)\n---\n(.*)\Z", text, re.DOTALL)
    if not m:
        raise HypothesisError(f"{path}: 缺少 YAML frontmatter（--- ... ---）")
    try:
        front = yaml.safe_load(m.group(1))
    except yaml.YAMLError as e:
        raise HypothesisError(f"{path}: frontmatter 不是合法 YAML: {e}") from e
    if not isinstance(front, dict):
        raise HypothesisError(f"{path}: frontmatter 必须是映射")
    body = m.group(2)
    sections: dict[str, str] = {}
    cur: str | None = None
    buf: list[str] = []
    for line in body.splitlines():
        h = re.match(r"^##\s+(.+?)\s*$", line)
        if h:
            if cur is not None:
                sections[cur] = "\n".join(buf).strip()
            cur = h.group(1)
            buf = []
        elif cur is not None:
            buf.append(line)
    if cur is not None:
        sections[cur] = "\n".join(buf).strip()
    return Hypothesis(path=Path(path), front=front, sections=sections, raw=raw)


def _section_filled(text: str) -> bool:
    """章节非空且不是纯占位符。"""
    lines = [ln for ln in text.splitlines() if not _PLACEHOLDER_RE.match(ln)]
    return bool("".join(lines).strip())


def preregistration_hash(path: Path) -> str:
    """预注册不可变语义面的规范哈希。

    frontmatter 的 ``status`` 是 ledger 镜像、``## 结论`` 是事后记录，
    两者允许变化；其余 frontmatter 与正文在进入 S1 后全部冻结。使用解析
    后结构而非原始字节，避免纯排版/YAML 注释变化被误判为改判。
    """
    hyp = parse_hypothesis(path)
    front = {k: v for k, v in hyp.front.items() if k != "status"}
    sections = {k: v for k, v in hyp.sections.items() if k != "结论"}
    try:
        raw = json.dumps(
            {"front": front, "sections": sections},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False).encode()
    except (TypeError, ValueError) as e:
        raise HypothesisError(
            f"{path}: 预注册字段不可规范序列化: {e}") from e
    return blake3(raw).hexdigest()


def validate_hypothesis(path: Path, repo_root: Path | None = None) -> Hypothesis:
    """校验一份 hypothesis 文件；不通过抛 HypothesisError（含全部问题）。

    repo_root 给定时交叉核验：symbol registry 存在、applicable_breaks
    是 registry 中声明的 regime_breaks 子集。
    """
    hyp = parse_hypothesis(path)
    front, problems = hyp.front, []

    kind = front.get("kind")
    if kind not in KINDS:
        raise HypothesisError(
            f"{path}: kind 必须是 {KINDS} 之一，得到 {kind!r}")

    for key in _FRONT_REQUIRED[kind]:
        if key not in front or front[key] in (None, "", []):
            problems.append(f"frontmatter 缺必填字段: {key}")

    hid = front.get("id", "")
    if not isinstance(hid, str) or not _ID_RE.match(hid):
        problems.append(f"id 必须形如 H-001: {hid!r}")
    elif Path(path).stem != hid:
        problems.append(f"文件名 {Path(path).name} 与 id {hid} 不符")

    status = front.get("status")
    if status is not None and status not in STATUSES:
        problems.append(f"status {status!r} 不在状态词汇表中")

    for name in _SECTIONS_REQUIRED[kind]:
        if name not in hyp.sections:
            problems.append(f"缺必填章节: ## {name}")
        elif name != "结论" and not _section_filled(hyp.sections[name]):
            problems.append(f"章节 ## {name} 为空或只有占位符")

    if kind == "market_edge":
        # 「谁在亏钱」是 market_edge 的准入条件——空/占位符已在上面判负；
        # 预注册判定标准必须包含六个预注册条目
        prereg = hyp.sections.get("预注册判定标准", "")
        for f_name in _PREREG_FIELDS:
            matched_value = None
            for line in prereg.splitlines():
                if f_name not in line:
                    continue
                m = re.search(r"[：:]\s*(.*?)\s*$", line)
                if m:
                    matched_value = m.group(1)
                    break
            if matched_value is None:
                problems.append(f"预注册判定标准缺少条目: {f_name}")
            elif not _section_filled(matched_value):
                problems.append(f"预注册判定标准条目未填写: {f_name}")
        breaks = front.get("applicable_breaks")
        if not isinstance(breaks, list) or not breaks:
            problems.append("applicable_breaks 必须是非空列表"
                            "（必须声明哪些 regime break 适用）")
        elif repo_root is not None:
            sym = front.get("symbol")
            spec_path = Path(repo_root) / "symbols" / f"{sym}.yaml"
            if not spec_path.exists():
                problems.append(f"symbol registry 不存在: symbols/{sym}.yaml")
            else:
                from engine.registry import load_symbol
                declared = {b.id for b in load_symbol(spec_path).regime_breaks}
                unknown = set(breaks) - declared
                if unknown:
                    problems.append(
                        f"applicable_breaks 含 registry 未声明的断点: "
                        f"{sorted(unknown)}（已声明: {sorted(declared)}）")
    else:
        # 执行诊断/风险控制的数据源必须是真实成交记录（§7.4/§7.7）
        ds = front.get("data_source")
        if ds is not None and not str(ds).startswith("data/personal/"):
            problems.append(
                f"kind={kind} 的 data_source 必须指向 data/personal/"
                f"（真实成交记录），得到 {ds!r}")

    if problems:
        raise HypothesisError(
            f"{path}: hypothesis 校验不通过（{len(problems)} 项）:\n  - "
            + "\n  - ".join(problems))
    return hyp


# ---------- 模板 ----------

_TPL_MARKET_EDGE = """\
---
id: {hid}
kind: market_edge
cell: "<Edge 矩阵单元格，如 SF·T>"
symbol: {symbol}
status: backlog
applicable_breaks: []   # 必填：声明适用的 regime break（registry 中已声明的 id）
---

## 假设
<一句话可检验命题：谁、在什么时点、因什么被迫交易，价格因此如何偏离。>

## 谁在亏钱
<必填。对手方是谁、为什么他们接受这个成本。填不出来就不要写这个策略。>

## 可证伪预测
<若假设为真，数据必须呈现什么；呈现什么则假设被证伪。>

## 预注册判定标准
- 样本量下限：
- 显著性阈值（含多重检验修正后）：
- 参数搜索空间大小：
- walk-forward 方案（anchored/rolling、purge、embargo）：
- holdout 衰减允许值：
- 提前终止条件：

## 结构断点检验
<针对 applicable_breaks 中每个断点的前后对比方案。>

## 结论
<由 run_id 支撑。被证伪时记录证据与日期，不要删除。>
"""

_TPL_EXECUTION_DIAGNOSTIC = """\
---
id: {hid}
kind: execution_diagnostic
symbol: {symbol}
status: deferred        # S8 前向/实盘产生成交记录之前无分析对象（§7.7）
data_source: data/personal/<导入的 MT5 成交记录>
---

## 诊断的执行问题
<哪个执行环节可能在漏钱：滑点、时段、重报价、部分成交……>

## 度量方式
<用什么统计量、在哪份成交记录上、如何分层。>

## 改进判据
<度量结果满足什么条件时，转化为 EA 的什么执行规则。>

## 结论
<由 run_id 支撑；此类假设的终点通常是 S2 结论（§7.7）。>
"""

_TPL_RISK_CONTROL = """\
---
id: {hid}
kind: risk_control
symbol: {symbol}
status: deferred        # 需要真实成交记录，当前 deferred（§7.7）
data_source: data/personal/<导入的 MT5 成交记录>
---

## 约束目标
<要约束什么风险路径（连败、日内回撤、频率……），为什么。>

## 度量方式
<约束触发条件的统计定义与数据来源。>

## 过约束的代价评估
<该规则错杀好交易的成本如何度量（如频率上限的期望收益损失）。>

## 结论
<由 run_id 支撑；此类假设的终点通常是 S2 结论（§7.7）。>
"""

TEMPLATES = {"market_edge": _TPL_MARKET_EDGE,
             "execution_diagnostic": _TPL_EXECUTION_DIAGNOSTIC,
             "risk_control": _TPL_RISK_CONTROL}


def render_template(kind: str, hid: str, symbol: str) -> str:
    if kind not in TEMPLATES:
        raise HypothesisError(f"未知 kind: {kind!r}（支持 {KINDS}）")
    if not _ID_RE.match(hid):
        raise HypothesisError(f"id 必须形如 H-001: {hid!r}")
    return TEMPLATES[kind].format(hid=hid, symbol=symbol)

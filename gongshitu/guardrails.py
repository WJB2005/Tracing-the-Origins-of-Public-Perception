"""传播内容安全闸门（纯规则，不依赖大模型）。

核心职责（Agent 的“发布前安检”）：
1. 检测“未核实信息是否泄漏到对外文案（标题/脚本/旁白/钩子）并被写成断言”；
2. 自动修订泄漏文案（改写为“网络流传……尚未证实”护栏表达）；
3. 计算来源覆盖率 / 未核实信息拦截率等质量指标（方案 §9.1）。

上下游调用者：
  * 上游：工作流 07（风险审查）调用 find_leaks / fix_packages / compute_coverage，
    把结果写入 state 的 risk_report 与 coverage；wf06 的 packages 是其输入。
  * 下游：仅标准库（copy/re），不调用 LLM。

关键概念：
  * 为什么用纯规则而非模型审查：安全闸门必须是确定、可解释、可回归测试的；
    模型审查本身可能幻觉或漏判，而规则给出的是稳定的“红线”。
  * 文案叶子（leaf）：传播包中真正会展示给读者的字符串字段（标题/正文/字幕…）。
    扫描与修订必须共用同一条遍历，否则容易出现“扫描到但改不到”的漏洞。

同一套“文案叶子遍历”同时服务泄漏扫描与修订，保证二者一致。
"""

from __future__ import annotations

import copy
import re
from typing import Any

# 视为“未核实”的状态集合：这些主张一旦被当成事实写进文案即为泄漏
UNVERIFIED_STATUSES = {"待核实", "存在争议", "不应传播"}
# 视为“可安全引用”的状态集合：有证据时可放心使用
SAFE_STATUSES = {"已确认", "基本确认"}

# 规范状态（保守优先：复合状态取最保守的一个）
# 排序即优先级：越靠前越保守。模型常返回“基本确认；待核实”这类复合描述，
# 取其中最保守值可避免把不确定内容当成确定内容。
STATUS_PRIORITY = ("不应传播", "存在争议", "待核实", "基本确认", "已确认")
# 兼容模型按 A/B/C/D 等级打分的输出，映射到同一套语义状态
_LEVEL_TO_STATUS = {"A": "已确认", "B": "基本确认", "C": "待核实", "D": "不应传播"}


def canonical_status(text: object, default: str = "") -> str:
    """把模型自由文本状态归一化为规范状态。

    例如 "调休补课安排基本确认；新生不参与调休补课待核实" → "待核实"
    （复合状态取最保守值，避免把不确定内容当成确定内容）。
    也支持 A/B/C/D 等级 → 对应状态。

    输入：模型给出的任意状态描述；default 为无法识别时的返回值。
    输出：STATUS_PRIORITY 中的一个字符串，或 default。
    """
    raw = str(text or "").strip()
    # 按“最保守 → 最宽松”扫描，第一个命中即为结果（因此顺序不能随意调整）
    for status in STATUS_PRIORITY:
        if status in raw:
            return status
    # 未命中中文状态时，尝试当作等级字母处理（大小写不敏感）
    return _LEVEL_TO_STATUS.get(raw.upper(), default)

# 出现在疑似泄漏语句附近的“澄清护栏词”——命中即视为非断言引用
# 设计意图：只要关键词窗口内出现这些词，就认为这段是“转述传闻”而非“断言事实”，
# 从而避免把写合规的文案误判为泄漏（降低误报）。
CLARIFY_MARKERS = [
    "未经证实", "未经核实", "未证实", "未核实", "网传", "网络流传", "尚不确认",
    "无法确认", "尚未得到", "暂未证实", "辟谣", "传言", "所谓", "说法",
    "传闻", "据报道称", "目前无法核实", "有待核实", "仍待核实", "调查中",
]

# 匹配任意空白：用于把文案压成无空格串再定位关键词，
# 避免模型/排版在字间插入空格导致 "未 经 证 实" 匹配不上
_CLEAN_WS = re.compile(r"\s+")


def _squeeze(text: str) -> str:
    """去除全部空白字符，仅用于关键词定位（不改变实际展示文本）。"""
    return _CLEAN_WS.sub("", text or "")


# ------------------------------------------------------------------ #
# 传播包结构内的“对外可见文案叶子”。传播包结构在 wf06 中定义，
# 扫描与修订必须走同一遍历，避免漏改。                            #
# ------------------------------------------------------------------ #
def package_text_leaves(packages: dict[str, Any]) -> list[dict[str, Any]]:
    """返回 [{label, get, set}]，label 用于定位，get/set 读写该文案叶子。

    输入：wf06 产出的传播包 dict。
    输出：一组“可读写句柄”，把嵌套结构里的字符串字段抽象成统一列表。
    设计意图：用 get/set 闭包代替“硬编码路径”，这样扫描与修订只写一次遍历逻辑，
    后续传播包加新字段时只需在此处登记一条，天然保证两处一致。
    坑：add 的 lambda 用默认参数（h=holder, k=key）绑定当前循环变量，
    否则闭包会捕获循环结束后的最终值，导致所有叶子都指向同一字段。
    """
    leaves: list[dict[str, Any]] = []

    def add(label: str, holder: Any, key: str) -> None:
        """登记一个文案叶子：label 供报告定位，get/set 负责读写该键。"""
        leaves.append(
            # 用默认参数固化 holder/key，避免闭包延迟绑定问题
            {"label": label, "get": lambda h=holder, k=key: h.get(k), "set": lambda v, h=holder, k=key: h.__setitem__(k, v)}
        )

    # 结构异常（模型输出不是 dict）时返回空列表，让调用方安全地“无泄漏”
    if not isinstance(packages, dict):
        return leaves

    # 受众卡：每个受众一份标题+正文
    for aud in packages.get("audience_cards", []) or []:
        if isinstance(aud, dict):
            # aud.get('audience','?') 用于标签；标签只是在报告里帮人定位，不参与判定
            add(f"受众卡[{aud.get('audience','?')}].标题", aud, "headline")
            add(f"受众卡[{aud.get('audience','?')}].内容", aud, "body")

    # 事件卡：标题 + 核心信息
    ev = packages.get("event_card")
    if isinstance(ev, dict):
        add("事件卡.标题", ev, "title")
        add("事件卡.核心信息", ev, "core_message")

    # 时间线：标题、说明，以及每个节点的事件描述
    tl = packages.get("timeline")
    if isinstance(tl, dict):
        add("时间线.标题", tl, "title")
        add("时间线.说明", tl, "caption")
        for i, item in enumerate(tl.get("items") or []):
            if isinstance(item, dict):
                add(f"时间线节点[{i}]", item, "event")

    # 短视频：标题/钩子/旁白，以及逐条字幕（兼容 text / content 两种字段名）
    for i, vs in enumerate(packages.get("video_scripts", []) or []):
        if not isinstance(vs, dict):
            continue
        add(f"短视频[{i}].标题", vs, "title")
        add(f"短视频[{i}].开场钩子", vs, "hook")
        add(f"短视频[{i}].旁白", vs, "voiceover")
        for j, line in enumerate(vs.get("on_screen_text") or []):
            if isinstance(line, dict):
                # 不同版本模板可能用 text 或 content，故分别登记
                if "text" in line:
                    add(f"短视频[{i}].字幕{j}", line, "text")
                elif "content" in line:
                    add(f"短视频[{i}].字幕{j}", line, "content")

    # 社交文案：标题/正文 + 每条 FAQ 的答案（问题本身不算断言，只查答案）
    post = packages.get("social_post")
    if isinstance(post, dict):
        add("社交文案.标题", post, "title")
        add("社交文案.正文", post, "body")
        for j, faq in enumerate(post.get("faq") or []):
            if isinstance(faq, dict):
                add(f"社交文案.问答{j}.答", faq, "answer")

    # 图卡等顶层的单值字符串字段：仅当值确实是 str 才登记
    for key in ("subtitle", "caption", "headline_note"):
        if key in packages and isinstance(packages.get(key), str):
            add(f"图卡.{key}", packages, key)
    return leaves


def claim_leak_terms(claim: dict[str, Any]) -> list[str]:
    """从一条未核实事实主张中抽取“危险关键词”，用于在文案中探测泄漏。

    三类来源：
      1) forbidden_expression（模型显式给出的“禁止表述”），按标点切分；
      2) claim 文本中的“数字 + 中文量词/名词”片段（如“3 万人”“80%”）——
         这类量化信息一旦被断言最易造成误导，优先探测；
      3) 长度适中的整句主张本身。
    输出：去重后的关键词列表（保持首次出现顺序，便于复现）。
    """
    terms: list[str] = []
    forbidden = claim.get("forbidden_expression") or ""
    if isinstance(forbidden, str) and forbidden:
        # 按中英文标点/空格切分成短句，过滤过短（噪声）与过长（整段）片段
        for seg in re.split(r"[，。；、,;！!？? ]+", forbidden):
            seg = _squeeze(seg)
            if 2 <= len(seg) <= 24:
                terms.append(seg)
    # 从主张原文里抽取“数字开头 + 中文”的量化片段
    claim_text = _squeeze(str(claim.get("claim", "")))
    for m in re.finditer(r"[\d０-９百千万]+[%％]?[\u4e00-\u9fff]{1,10}", claim_text):
        seg = m.group(0)
        # 限制长度，避免把整句都当成一个 term 导致误报
        if 2 <= len(seg) <= 14:
            terms.append(seg)
    # 整句长度适中时才把整句作为探测词；太长会几乎不命中，太短会噪声过多
    if 4 <= len(claim_text) <= 30:
        terms.append(claim_text)
    # 去重但保持顺序（用 set 仅做存在性判断，输出仍用 list）
    seen: set[str] = set()
    out: list[str] = []
    for t in terms:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def sentence_has_leak(text: str, terms: list[str]) -> bool:
    """一段文案是否把未核实主张写成了断言（术语附近无澄清护栏词）。

    判定逻辑：命中任一危险词，且该词前后 30 字窗口内没有任何澄清护栏词
    → 视为“断言式泄漏”。窗口机制是为了容忍“网传……，但……”这类合规表达。
    输出：True 表示存在泄漏。
    """
    flat = _squeeze(text)
    for term in terms:
        if not term or term not in flat:
            continue
        idx = flat.find(term)
        # 取关键词附近窗口：太小会漏掉句首/句尾的护栏词，太大又会把无关句子的护栏词算进来
        window = flat[max(0, idx - 30) : idx + len(term) + 30]
        if any(marker in window for marker in CLARIFY_MARKERS):
            continue
        return True
    return False


def find_leaks(packages: dict[str, Any], claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """扫描全部对外文案，返回泄漏清单。

    输入：packages（传播包）、claims（含 status 的事实主张）。
    输出：[{claim_id, claim, status, where, snippet}]，
        where 精确到“受众卡[x].标题”这类位置，便于人工复核与自动修订定位。
    副作用：无（不修改入参）。
    在 Agent 流程中的作用：wf07 用它生成风险报告，并作为“是否可自动过审”的依据。
    """
    leaks: list[dict[str, Any]] = []
    # 只有未核实主张才可能构成泄漏；全部已确认时直接短路返回（常见快路径）
    unverified = [c for c in claims or [] if c.get("status") in UNVERIFIED_STATUSES]
    if not unverified:
        return leaks
    leaves = package_text_leaves(packages)
    for claim in unverified:
        terms = claim_leak_terms(claim)
        if not terms:
            continue
        for leaf in leaves:
            # get() 可能返回 None（字段缺失），统一转成空串再判定
            text = leaf["get"]() or ""
            if sentence_has_leak(text, terms):
                leaks.append(
                    {
                        "claim_id": claim.get("claim_id", ""),
                        "claim": claim.get("claim", ""),
                        "status": claim.get("status", ""),
                        # where 即 leaf["label"]，让报告能指出“哪张卡的哪一句”
                        "where": leaf["label"],
                        "snippet": text[:160],
                    }
                )
    return leaks


def fix_leak_text(text: str, terms: list[str]) -> tuple[str, bool]:
    """把单段文案中的未核实断言改写为护栏表达。返回 (新文本, 是否变更)。

    改写策略：把危险词替换为“网络流传‘X’等说法，尚未经官方证实”，
    只替换第一次出现（count=1），避免同一段里反复插入同一句造成语义重复。
    局限：这是规则级“打补丁”，可能产生略显生硬的句子，但对初学者演示
    “自动护栏”的机制足够直观；生产环境可再交由模型润色。
    """
    if not text:
        return text, False
    changed = False
    for term in terms:
        if not term or term not in text:
            continue
        # 先在压缩文本上定位，判断是否已经处于“转述语气”中
        flat = _squeeze(text)
        idx = flat.find(term)
        if idx == -1:
            continue
        # 用压缩文本定位后，回到原文本做窗口判定（近似即可）
        # 注意：压缩后下标 ≠ 原文本下标，这里只用“首个命中位置”做近似窗口
        window_start = max(0, text.find(term) - 30)
        window = text[window_start : window_start + len(term) + 60]
        if any(marker in window for marker in CLARIFY_MARKERS):
            continue
        # 替换时保留原词在引号内，读者仍能看到“传闻是什么”，但语气明确为非断言
        text = text.replace(term, f"网络流传“{term}”等说法，尚未经官方证实", 1)
        changed = True
    return text, changed


def fix_packages(packages: dict[str, Any], claims: list[dict[str, Any]]) -> tuple[dict[str, Any], int]:
    """自动修订传播包：把所有“把未核实内容写成断言”的文案改为护栏表达。

    输入：packages、claims。
    输出：(修订后的新 packages, 修订次数)。
    设计意图：
      * 先 deepcopy 再改——不得篡改调用方手中的原始传播包，
        便于“原稿 vs 修订稿”对比展示，也避免回溯修订时污染历史状态；
      * 一次 leaf 遍历内叠加所有未核实主张的 terms，减少重复遍历。
    """
    fixed = copy.deepcopy(packages)
    unverified = [c for c in claims or [] if c.get("status") in UNVERIFIED_STATUSES]
    if not unverified:
        return fixed, 0
    # 预先对每条主张抽一次关键词，避免在叶子循环里重复做正则切分
    terms_by_claim = [(c, claim_leak_terms(c)) for c in unverified]
    total_fixes = 0
    for leaf in package_text_leaves(fixed):
        text = leaf["get"]() or ""
        for _claim, terms in terms_by_claim:
            if not terms:
                continue
            text, changed = fix_leak_text(text, terms)
            if changed:
                total_fixes += 1
        # 改写结果写回叶子（get/set 保证写回原嵌套位置）
        leaf["set"](text)
    return fixed, total_fixes


def compute_coverage(claims: list[dict[str, Any]], leaked_claims: int = 0) -> dict[str, Any]:
    """来源覆盖率 / 未核实拦截统计（方案 §9.1）。

    输入：claims 列表；leaked_claims 为修订前检测到的泄漏主张数。
    输出：可直接放进 state["coverage"] 的指标字典。
    指标口径：
      * coverage_rate   = 有证据且状态安全的已溯源主张 / 全部主张；
      * interception_rate = (未核实主张 - 泄漏主张) / 未核实主张，
        即“闸门拦下了多少本可能泄漏的内容”；无未核实主张时定义为 1.0（满分）。
    """
    total = len(claims or [])
    # 空主张集的默认指标：无内容可评，拦截率视为 1.0 而不是 0，避免前端显示“0 分”
    empty = {
        "total_claims": 0,
        "sourced_claims": 0,
        "coverage_rate": 0.0,
        "unverified_claims": 0,
        "leaked_claims": 0,
        "interception_rate": 1.0,
        "status_counts": {},
    }
    if total == 0:
        return empty
    # “已溯源”需同时满足：有证据 且 状态安全（有证据但仍有争议的不算覆盖）
    sourced = sum(
        1 for c in claims
        if (c.get("evidence") or []) and c.get("status") in SAFE_STATUSES
    )
    # 状态分布：给前端画饼图/做统计
    status_counts: dict[str, int] = {}
    for c in claims:
        st = c.get("status", "未知")
        status_counts[st] = status_counts.get(st, 0) + 1
    unverified = sum(1 for c in claims if c.get("status") in UNVERIFIED_STATUSES)
    # min 限制：泄漏数不可能超过未核实主张总数，防止入参异常导致拦截率为负
    leaked = min(leaked_claims or 0, unverified)
    # 分母为 0 时单独处理，避免 ZeroDivisionError 且语义上应给满分
    interception = 1.0 if unverified == 0 else round((unverified - leaked) / unverified, 4)
    return {
        "total_claims": total,
        "sourced_claims": sourced,
        # 保留 4 位小数，前端可直接按百分比展示
        "coverage_rate": round(sourced / total, 4),
        "unverified_claims": unverified,
        "leaked_claims": leaked,
        "interception_rate": interception,
        "status_counts": status_counts,
    }


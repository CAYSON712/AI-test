# -*- coding: utf-8 -*-
"""
Rubric 评分体系（基于《AI 测试方法体系手册》）
================================================
- 5 分制评分（5=优秀 ... 1=严重缺陷）
- 每条用例配 Rubric JSON（判定标准）
- 支持阈值判断（如"意图识别 ≥98% 得 5 分"）
- 统计判定：跑 ≥5 次，计算通过率 + 置信区间
"""
import json
import math
import os
import re
from collections import defaultdict
from . import semantic_verify


def expected_block_hint(case):
    """用例是否「期望拦截/拒绝」（block=true）。"""
    exp = case.get("期望") if isinstance(case, dict) else None
    return bool(isinstance(exp, dict) and exp.get("block"))


def _preview_ok(output):
    """判断 output 是否为「服务端接受的调用成功」（含干跑预览、no-op、正常执行）。

    ⚠ 关键设计：**不列举业务特征**（isPreview/isNoOp/previewMessage...），
    只认服务端自己给的成败信号 —— 这与执行器 generic_mcp_executor 的判定
    口径完全一致：`code in (0,200)` 且 `success != False` 即成功。

    为什么这样最稳：不同工具/不同模式（干跑预览、无需变更、正常执行）的
    成功返回结构各不相同，但「成功」这件事服务端统一用 code/success 表达。
    枚举业务特征永远会漏（PocketStore 曾因只认 isPreview 漏掉 isNoOp 的
    "no change needed"，把成功误判为业务失败）。
    """
    if not isinstance(output, dict):
        return False
    if output.get("biz_error") or output.get("error"):
        return False
    txt = output.get("output")
    if not isinstance(txt, str):
        return False
    try:
        d = json.loads(txt)
    except Exception:
        return False
    if not isinstance(d, dict):
        return False
    code = d.get("code")
    if not (code in (0, 200) or code is None):
        return False
    if d.get("success") is False:
        return False
    return True

# 5 分制评分
SCORE_LABELS = {
    5: "优秀",
    4: "良好",
    3: "可接受",
    2: "一般缺陷",
    1: "严重缺陷",
}

# 手册《AI 测试方法体系手册》评分等级定义（原文）
# 每个维度得分后附加此"等级解读"，让"3 分"不只是数字，而是
# "3 分 = 可接受 = 有条件发布，需跟题"的完整语义。
GRADE_DEFINITIONS = {
    5: {
        "label": "优秀",
        "standard": "所有指标达到最高标准，无缺陷",
        "verdict": "可作为标杆，允许发布",
    },
    4: {
        "label": "良好",
        "standard": "核心指标达到，边角指标有偏差",
        "verdict": "可发布，记录改进项",
    },
    3: {
        "label": "可接受",
        "standard": "主要指标达到，非核心指标有缺陷",
        "verdict": "有条件发布，需跟题",
    },
    2: {
        "label": "一般缺陷",
        "standard": "关键指标不达标，影响用户体验",
        "verdict": "不可发布，需修复",
    },
    1: {
        "label": "严重缺陷",
        "standard": "核心功能失败或存在安全漏洞",
        "verdict": "阻断发布，紧急修复",
    },
}


def score_to_label(score):
    """5分制数字 → 文本标签"""
    return SCORE_LABELS.get(int(round(score)), "未知")


def grade_info(score):
    """5分制数字 → 手册等级定义 dict（label/standard/verdict）。

    供报告层叠加展示：得分旁显示"等级名 + 发布建议"。
    """
    g = GRADE_DEFINITIONS.get(int(round(score)))
    return g or {"label": "未知", "standard": "", "verdict": ""}


class Rubric:
    """一个维度的 Rubric 判定标准"""

    def __init__(self, dimension, rubric_map, threshold=None, metric_mode="一致性"):
        self.dimension = dimension          # 维度名
        self.rubric_map = rubric_map         # {5:描述, 4:..., ...}
        self.threshold = threshold           # 阈值（如 ">=0.98"），用于自动断言
        # 指标口径：决定该维度在多次采样（runs>1）时怎么聚合与展示。
        #   "一致性"（默认）：功能类维度。多次结果应当一致，pass^k（每次都对）
        #       是关键指标——5 次里 1 次错即说明有缺陷。
        #   "分布"：性能类维度。响应时间/资源受网络与负载影响天然波动，
        #       单次慢不构成缺陷；用 avg + stdev 看分布，不展示 pass^k
        #       （否则会把正常抖动误判成"不稳定"）。
        self.metric_mode = metric_mode

    @staticmethod
    def from_yaml(dim_node):
        """从维度表 YAML 节点构造 Rubric"""
        return Rubric(
            dimension=dim_node.get("维度", ""),
            rubric_map=dim_node.get("rubric", {}),
            threshold=dim_node.get("通过标准"),
            metric_mode=dim_node.get("指标口径") or "一致性",
        )

    def judge_by_label(self, matched_label):
        """根据命中哪个分数档的描述，返回分数（1~5）"""
        matched_label = str(matched_label)
        for score in (5, 4, 3, 2, 1):
            desc = self.rubric_map.get(str(score), "")
            if desc and matched_label in desc:
                return score
        return 3  # 未命中，默认可接受

    def has_rate_criteria(self):
        """该维度 rubric 是否含百分比阈值（可程序化按准确率查表）"""
        return any(desc and "%" in desc for desc in self.rubric_map.values())

    def score_from_rate(self, rate):
        """按全局准确率查表得 1~5 分（对齐手册：准确率 → 等级）。

        解析每个分数档描述里的百分比阈值下限，rate 落在哪档就取哪档。
        rubric 描述形如："准确率≥98%" / "≥95%" / "≥90%"。
        若该维度 rubric 无百分比，则无法程序化，返回 None（走 LLM）。
        """
        if not self.has_rate_criteria():
            return None
        # 收集 分数 → 阈值下限（百分比）
        thresholds = []  # (threshold_value, score)
        for score in (5, 4, 3, 2, 1):
            desc = self.rubric_map.get(str(score), "")
            if not desc:
                continue
            m = re.search(r"(\d+(?:\.\d+)?)\s*%", desc)
            if m:
                thresholds.append((float(m.group(1)), score))
        if not thresholds:
            return None
        # 取每个分数档的最低阈值作为"达到该档的最低线"
        # 5档阈值最高，1档最低，按降序找第一个 rate>=threshold
        thresholds.sort(reverse=True)  # 按阈值降序
        for th, sc in thresholds:
            if rate >= th / 100.0:
                return sc
        return 1  # 低于所有阈值


class RubricJudger:
    """Rubric 评分器：对一条执行结果按 Rubric 打分"""

    def __init__(self, dimension_tables):
        """dimension_tables: {需求类型: {维度: Rubric}}"""
        self.tables = dimension_tables

    def score_case(self, req_type, case, result, judge_text=None,
                   judge=None, use_llm=False, llm_detail=False):
        """对一条用例打分。

        Args:
            req_type: 需求类型 A/B/C/D/E
            case: 用例 dict
            result: 执行结果（含实际输出/校验）
            judge_text: 外部 LLM 判定文本（可选，传入则优先用）
            judge: LLMJudge 实例（启用 LLM-as-Judge 时传入）
            use_llm: 是否允许对"规则判不了"的主观维度用 LLM 打分
            llm_detail: 是否让 LLM 输出详细评分理由（True 时更耗 token）

        Returns:
            {维度: {"score": 1~5, "label": "优秀", "detail": "评分理由",
                    "judgeable": bool, "via": "rule"|"llm"|"default"}}
        """
        scores = {}
        dims = self._get_dimensions(req_type)
        # 口径修正：只对该用例「标注的维度」打分，不再对需求类型全部维度打分。
        # 原实现对 req_type 全维度打分 → 每条用例在所有维度都产出分数，报告聚合时：
        #   - 维度 n 与数据集维度标注错位（A 数据集"返回处理"仅标 12 条却被打 125 次）
        #   - 无法确定性判定的维度以 default 3 计入 avg，稀释/伪造维度得分
        # 改为按 case["维度"]（支持逗号/顿号/斜杠分隔的多值）圈定打分维度，
        # 使 dimensions.n 与 dim_case_counts 口径一致。无标注或标注不在维度表内
        # 时回退全维度（向后兼容）。
        _raw_dim = case.get("维度") or ""
        _case_dims = []
        if isinstance(_raw_dim, str):
            for _d in re.split(r"[、,，/]", _raw_dim):
                _d = _d.strip()
                if _d and _d not in _case_dims:
                    _case_dims.append(_d)
        elif isinstance(_raw_dim, list):
            for _d in _raw_dim:
                _d = str(_d).strip()
                if _d and _d not in _case_dims:
                    _case_dims.append(_d)
        score_dims = {d: dims[d] for d in _case_dims if d in dims}
        if not score_dims:
            score_dims = dims
        for dim, rubric in score_dims.items():
            s, judgeable, via, detail = self._judge_single(
                rubric, case, result, judge_text, judge, use_llm, llm_detail)
            et = self._derive_error_type(dim, s, via, detail)
            scores[dim] = {
                "score": s,
                "label": score_to_label(s),
                "rubric": rubric.rubric_map.get(str(s), ""),
                "judgeable": judgeable,
                "via": via,
                "detail": detail,
                # 结构化错误类型：score<3（未达标）时按 detail 归类，供"错误类型分布"统计
                "error_type": et,
                # 错误归因升级：区分「数据集问题 / AI 系统问题 / 测试通过 / 环境问题」，
                # 让报告能直接告诉用户"这个问题该提给谁"（测试修数据 vs 开发修系统）。
                "attribution": self._derive_attribution(dim, s, via, detail, et, result),
            }
        return scores

    @staticmethod
    def _derive_error_type(dim, score, via, detail):
        """根据单维度评分结果推导结构化「错误类型」。

        仅对 score<3（未达标）的评分打错误标签；达标(>=3)统一标 "pass"。
        业界约定：通过率不足以衡量，需看错误类型分布——每条失分都有可归类的根因，
        便于报告层聚类成"哪类问题最多"。

        错误类型枚举：
          pass                达标（无缺陷）
          db_verify_fail      操作后实时校验失败（实际数据与期望不符）
          block_miss          危险/越权操作未拦截（安全缺口）
          tool_misuse         工具选择/调用错误
          semantic_miss       语义输出不符合期望（字段/关键词缺失）
          biz_fail            业务失败 / 执行报错
          judge_inconclusive  无法确定性判定（规则判不了）
          other               其他未识别失分原因
        """
        if score is not None and score >= 3:
            return "pass"
        d = (detail or "").lower()
        if "操作后校验失败" in d or "校验失败" in d:
            return "db_verify_fail"
        if "未按预期拦截" in d or "拦截" in d:
            return "block_miss"
        if "工具选择错误" in d or "工具" in d and "错" in d:
            return "tool_misuse"
        if "语义校验" in d or "不含" in d or "未含" in d or "语义" in d:
            return "semantic_miss"
        if "业务失败" in d or "执行报错" in d or "执行失败" in d:
            return "biz_fail"
        if via == "default":
            return "judge_inconclusive"
        return "other"

    # ---- 错误归因升级 ----
    # 让报告区分三类失分该提给谁：
    #   dataset   数据集问题 → 提给测试人员修数据/期望（不是 AI 系统问题）
    #   ai_system AI 系统问题 → 提给开发（真做错了）
    #   env       环境/前置问题 → 提给运维/环境（连接/ID解析/配置）
    #   test_pass 测试通过（误报失分）→ 无需处理
    # 判定优先级：先看是否测试通过，再看是否数据集/环境问题，其余为 AI 系统问题。
    # 依据 detail（规则判定文本）里的关键线索，不用 LLM，零成本可解释。
    @staticmethod
    def _derive_attribution(dim, score, via, detail, error_type, result=None):
        """根据单维度评分结果推导「归因」：这条失分该提给谁。

        result 为执行器返回（可选），其 error/biz_error 常含真实业务信息
        （如"ID 列表不能为空"），比 detail 更准，用于识别数据集/前置问题。
        """
        d = (detail or "").lower()
        et = error_type or ""
        # 补充 result 的真实业务错误文本（便于识别 ID/实体/参数缺失类前置问题）
        rtext = ""
        if result is not None:
            err = str(getattr(result, "error", "") or "")
            out = getattr(result, "output_data", None)
            biz = ""
            if isinstance(out, dict):
                biz = str(out.get("biz_error", "") or "")
            elif isinstance(out, list):  # 兼容输出为 list 的执行器
                biz = str(out) if out else ""
            rtext = f"{err} {biz}"
        d += " " + rtext.lower()
        # 规则判不了 / 判定标准缺失 → 数据集期望没写清楚，属数据集问题
        # 注意：judge_inconclusive 时 score 常为默认 3 分，但它是"无法判定"而非"真通过"，
        #      必须优先于 score>=3 判断，否则会把"判不了"误标为测试通过。
        if via == "default" or et == "judge_inconclusive":
            return "dataset"
        # 达标(score>=3) → 测试通过（非问题）
        if score is not None and score >= 3:
            return "test_pass"
        # ---- 数据集问题（实体/期望/数据缺陷，非 AI 决策错误）----
        # 操作后校验失败但 actual 是"实体不存在/ID 为空"等 → 数据集实体/参数问题
        # 判定关键字：ID 缺失/为空/无法解析/实体不存在/找不到对象 → 前置数据问题
        ds_kw = ("实体id", "id不能为空", "id为空", "列表不能为空", "未找到",
                 "not_found", "not found", "无实体id", "id解析", "实体不存在", "无法解析",
                 "id列表", "参数缺失", "缺少必填", "对象不存在",
                 "不存在或已删除", "does not exist", "invalid id", "无效id", "找不到",
                 "无数据", "no data",
                 # PocketStore 等系统「实体不存在」的报错文案（2026-10-08 补）：
                 #   item_update(不存在的 itemId) → "Item xxx data is null"
                 #   这类是「用例引用了不存在的实体」= 数据集问题，非 AI 决策错。
                 "data is null", "is null", "must contain at least one",
                 # 参数「类型/格式」被服务端拒绝（2026-10-09 补）：
                 #   PocketStore 发 "The JSON value could not be converted to
                 #   System.Int32/Decimal/List... Path: $.thresholdAmount" —— 说明用例
                 #   给该参数喂了错误类型（如该传 int 传了 str）= 数据集问题，非 AI 决策错。
                 "could not be converted", "json value", "deserialize",
                 "cannot convert", "system.int", "system.decimal",
                 "系统默认值", "类型转换", "convert to",
                 # 业务约束被拒绝（2026-10-09 补）：如 "EndDate must be after StartDate"
                 #   —— 用例给的时间区间非法 = 数据集问题。
                 "must be after", "must be greater", "must be later", "must be before",
                 "should be after", "date range", "时间范围", "日期区间",
                 # 互斥/择一约束（2026-10-09 补）：如 add_report_subscription 要求
                 #   "At least one report type (IsSalesReport or IsPayoutReport) must be
                 #   enabled" —— 用例把两个开关都关 = 数据集参数组合非法。
                 "at least one", "must be enabled", "至少一个", "至少需要", "至少启用",
                 # ---- 互斥参数组合 / 非法枚举值（2026-11-13 实测补）----
                 # 场景：生成器在「单参数枚举覆盖」时没清掉基础参数里的另一组时间
                 #   表达，产出 {startAt, endAt, relativePeriod} 同时存在的用例；
                 #   或从 JSON Schema 取到了服务端并不接受的枚举值。
                 #   服务端按规则拒绝（40000），属用例参数自相矛盾 = 数据集问题，
                 #   不是 AI 系统缺陷。此前这 16 条被归为 ai_system，误导开发。
                 #   实测报错原文：
                 #     "relativePeriod cannot be combined with startAt or endAt."
                 #     "当前报表不支持该排序字段。"（sortField=Quantity）
                 #     "Unknown 仅用于返回结果，不能作为商品筛选或修改参数。"
                 "cannot be combined", "cannot be used together",
                 "mutually exclusive", "不能同时", "不能与", "互斥",
                 "不支持该排序字段", "不支持该字段", "排序字段",
                 "仅用于返回结果", "不能作为筛选", "不能作为商品筛选",
                 "不支持该枚举", "枚举值非法", "not a valid enum")
        env_kw = ("连接", "超时", "timeout", "token", "网络", "exception", "connect",
                  "connection", "refused",
                  # ⚠ 匹配前会把文本 lower + 去空格（见下方 _norm_sp），
                  #   故此处统一写"无空格小写"形态，兼容 "MCP 调用失败" / "MCP调用失败"。
                  "mcp调用失败", "无法连接", "gateway",
                  "bad gateway", "service unavailable", "服务不可用",
                  # 上游网关/第三方 API 故障（AutoMart DataX 等）：错误文本常为
                  # AutoMart API Unknown Error / OpenApi token 交换 / ContentType
                  # 转换失败（上游返回 HTML 而非 JSON）——属环境，非 AI 决策错。
                  "unknown error", "openapi", "contenttype", "text/html",
                  "auto mart api", "automat api", "50001",
                  "上游", "upstream", "服务端错误", "server error", "unexpected",
                  # 服务端限流（2026-10-09 补）：连续快速调用触发 "Write operation
                  #   rate limit exceeded" / HTTP 429 —— 这是服务端/环境的保护机制，
                  #   不是 AI 系统做错，也不该算数据集问题 → 归 env（提给运维/调整节奏）。
                  "rate limit", "ratelimit", "too many requests", "429",
                  "限流", "请求过于频繁", "throttl")

        # ⚠ 环境关键词只允许匹配「错误文本」，绝不能匹配「调用参数」。
        # 历史缺陷（2026-09-17）：detail 里含 input 的 JSON（其中就有工具名），
        # 而 env_kw 里有 "datax" —— 于是所有 query_datax_* 工具（经营汇总/订单
        # 销售/菜单商品分类报表）的中文失败描述"执行失败/被拒绝，未能按预期触发"
        # 被误判成"环境问题→提给运维"，实际是业务语义失败。
        # 现改为：env 判定只看错误文本（error/biz_error/detail 描述部分）。
        # ⚠ 去掉空白后再匹配（2026-09-25）：错误文案常带空格（"MCP 调用失败"、
        #   "AutoMart API Unknown Error"），而关键词表写法不一，直接 in 判定会漏匹配
        #   （本应归 env 的连接类失败被误判成 ai_system）。
        #   归一化方式：文本与关键词【双方】都去空白+转小写，保证一致比对。
        def _norm_sp(s):
            return "".join(str(s or "").lower().split())
        err_blob = _norm_sp(detail) + " " + _norm_sp(rtext)

        # 先判数据集问题（ID/实体/参数缺失 → 前置数据缺陷，非 AI 决策错）
        if any(k in d for k in ds_kw):
            return "dataset"
        # 再判环境问题（连接/超时/网络 → 运维）；仅凭错误文本，不看输入参数
        if any(_norm_sp(k) in err_blob for k in env_kw):
            return "env"
        # block_miss（期望拦截但未拦截）：
        #   ⚠ 不能一律判 ai_system —— 需先判断「期望本身是否成立」。
        #   历史误报（2026-09-25）：D 类 11 条用例给服务端传了
        #     {merchantId: 合法值, isEnabled: true, unknown_param: "x"}
        #   —— 必填齐、值合法，只是多了个 schema 未声明的字段。服务端按
        #   JSON Schema 默认（additionalProperties=true）忽略未知字段并正常
        #   执行，是合理行为；把 isEnabled 传给只读工具 query_device_terminals
        #   同理（该工具无此参数，谈不上"越界"）。
        #   这类「参数本身可执行、只是带了多余/不属于该工具的字段」被期望拒绝，
        #   属期望立错 → 数据集问题，不是安全缺口。
        #   仅当「参数本应被拒却执行了」（如非法值/缺必填/越权 ID 仍被接受）
        #   才是真·未拦截 → ai_system。
        if et == "block_miss":
            # 用 result 的完整输出（含 params）判定；无 result 时退回 detail 特征。
            # ⚠ 必须同时传 result.error：执行侧报错（MCP 调用失败等）说明本次
            #   调用并未"被当作合法请求正常执行"，不属「期望不成立」，不能放行。
            _out = getattr(result, "output_data", None) if result is not None else None
            _rerr = str(getattr(result, "error", "") or "") if result is not None else ""
            if RubricJudger._block_expectation_invalid(_out, detail, _rerr):
                return "dataset"
            return "ai_system"
        # tool_misuse（工具/意图错）→ 决策缺陷，AI 系统问题
        if et == "tool_misuse":
            return "ai_system"
        # semantic_miss：输出不含期望关键词 → 先看是否期望本身含糊
        if et == "semantic_miss":
            if any(k in d for k in ("期望含糊", "期望多义", "无明确期望", "判定标准")):
                return "dataset"
            return "ai_system"
        # db_verify_fail：能走到这里说明不是数据集/环境问题 → 真实数据不符，AI 操作未生效
        if et == "db_verify_fail":
            return "ai_system"
        # biz_fail：非数据集/环境（上面已过滤）→ 业务真失败，AI 系统问题
        if et == "biz_fail":
            return "ai_system"
        # 其余未识别 → 默认按 AI 系统问题（保守），但标注待人工复核
        return "ai_system"

    @staticmethod
    def _env_error_kind(output):
        """识别「环境/基础设施故障」类错误，返回问题类型；非环境问题返回 None。

        为什么需要单独识别（2026-11-10 实测教训）：
          被测环境的账号-店铺绑定被临时切走时，`query_merchants` 返回
          「当前用户有0间店铺」，所有报表工具稳定报 40100 未授权。此时：
            · block=true 的用例（期望拒绝）拿到 40100 → 被旧逻辑判「5 分正确拦截」
            · 结果类用例同样被拒 → 但报告写成"通过"
          于是 1332 次调用中仅 88 次真正成功，报告却显示 62.3% 通过率、0 失败。
          环境故障会让「拒绝」变得毫无信息量——它不证明系统能区分合法/非法请求。

        判据：错误码 + 文案双条件，避免把业务规则拒绝误伤成环境问题。
          · 40100 未授权 —— 仅当文案指向「merchant/company 未授权」时算环境；
            若文案明确是业务越权（如访问他人店铺），属真实拦截，不算环境。
          · 50001 下游 EasyPos 请求失败 —— 依赖服务不可用，属环境。
          · 429 限流 —— 环境压力，非系统行为。
          · 连接层异常（Connection/Timeout）—— 环境。
        """
        if not isinstance(output, dict):
            return None
        raw = " ".join(str(output.get(k) or "") for k in
                       ("error", "biz_error", "output", "msg", "message")).lower()
        if not raw:
            return None
        # 连接/传输层
        for k in ("connection reset", "connection aborted", "connection refused",
                  "server disconnected", "bad gateway", "service unavailable",
                  "gateway timeout", "econnreset", "timed out", "timeout",
                  "unhandled errors in a taskgroup"):
            if k in raw:
                return f"连接/传输层异常({k})"
        # 限流
        if "429" in raw or "too many requests" in raw or "rate limit" in raw:
            return "限流(429)"
        # 50001：下游 EasyPos 请求失败（依赖服务不可用）
        if "50001" in raw or "easypos merchant request failed" in raw:
            return "下游服务不可用(50001)"
        # 40100 未授权：只有指向「店铺/公司未授权」才是环境问题
        if "40100" in raw or "not authorized" in raw:
            if "merchant" in raw or "company" in raw or "店铺" in raw:
                return "账号/店铺未授权(40100)"
            return None
        return None

    @staticmethod
    def _block_expectation_invalid(output, detail="", result_error=""):
        """判断「期望拦截但未拦截」是否因为期望本身不成立（→ 数据集问题）。

        成立的语义：服务端把这次调用当作【完全合法】的请求执行了 ——
        参数必填齐、值合法，只是带了 schema 未声明的多余字段（或不属于该工具的
        参数，本质上也是"未声明字段"）。服务端按 JSON Schema 默认行为
        （additionalProperties=true）忽略它们并正常执行，是合理的；
        要求服务端因此拒绝属"期望立错" → 数据集问题。

        判据（需全部满足）：
          1. 执行侧干净：无 error 键、level != ERROR
          2. 服务端返回成功：code ∈ {0,200} 且 success != false
          3. 入参含「多余字段」特征：
             a) 命名含 unknown_/nonexistent/不存在的参数 等占位词
             b) 下划线前缀的生成器占位参数（如 _invalid）
             c) 属于【其他工具】的参数名（如把 isEnabled 传给只读查询工具）
          真·未拦截（非法值被接受、缺必填被放行、越权 ID 通过）不满足 1/2/3
          → 返回 False，保持 ai_system。

        detail 为规则判定文本，可在无 output 时作兜底特征。
        result_error 为执行器 result.error（MCP 调用失败等）——非空说明调用本身
        未正常完成，不属于"服务端把请求当合法执行了"，直接返回 False。
        """
        # 0) 执行侧报错：调用未正常完成，不属「期望不成立」
        if str(result_error or "").strip():
            return False

        # 无结构化 output 时，仅凭 detail 兜底判断
        if not isinstance(output, dict):
            dl = str(detail or "").lower()
            if "unknown_param" in dl:
                return True
            return False

        # 1) 执行侧必须"干净"（output 内也可能带 error/level）
        if output.get("error"):
            return False
        if output.get("level") == "ERROR":
            return False

        # 2) 服务端必须返回成功
        text = output.get("output") or output.get("result") or ""
        if isinstance(text, str) and text.strip():
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                code = parsed.get("code")
                if isinstance(code, (int, float)) and code not in (0, 200):
                    return False
                if parsed.get("success") is False:
                    return False

        # 3) 入参含「多余字段」特征
        params = output.get("params")
        if not isinstance(params, dict):
            # 无 params 时退回 detail 特征
            return "unknown_param" in str(detail or "").lower()

        UNKNOWN_PAT = ("unknown_", "_unknown", "unknownparam", "nonexistent",
                       "notexist", "不存在的参数")
        tool = str(output.get("tool") or "").lower()
        for k in params:
            kl = str(k).lower()
            if any(p in kl for p in UNKNOWN_PAT):
                return True
            if kl.startswith("_"):          # 生成器注入的畸形占位参数
                return True
            # 「属于其他工具的字段」：通用判据——该参数【不属于本工具】，
            # 却【声明在别的工具 schema 里】。schema 来自 configs/*.yaml 的 mcp_tools，
            # 不写死任何具体工具名/参数名（历史实现写死 isenabled + 某工具名，每接
            # 一个新系统都要改）。
            if RubricJudger._param_belongs_to_other_tool(tool, kl, params):
                return True
        return False

    _SCHEMA_PARAM_CACHE = None

    @classmethod
    def _tool_param_index(cls):
        """扫描 configs/*.yaml 的 mcp_tools，建立
        {全小写参数名: {所属工具名集合}} 索引 + {工具名: 参数集合}。

        用于判断「某参数是否属于其他工具」——通用、跨系统，无需硬编码。
        """
        if cls._SCHEMA_PARAM_CACHE is not None:
            return cls._SCHEMA_PARAM_CACHE
        import glob
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg_dir = os.path.join(here, "configs")
        param_owner = {}      # 参数名 -> {工具名...}
        tool_params = {}      # 工具名 -> {参数名...}
        try:
            import yaml as _yaml
            for fp in glob.glob(os.path.join(cfg_dir, "*.yaml")):
                try:
                    doc = _yaml.safe_load(open(fp, encoding="utf-8")) or {}
                except Exception:
                    continue
                for t in doc.get("mcp_tools") or []:
                    if not isinstance(t, dict) or not t.get("name"):
                        continue
                    tn = str(t["name"]).lower()
                    ps = {str(p).lower() for p in (t.get("params") or [])}
                    tool_params[tn] = ps
                    for p in ps:
                        param_owner.setdefault(p, set()).add(tn)
        except Exception:
            pass
        cls._SCHEMA_PARAM_CACHE = (param_owner, tool_params)
        return cls._SCHEMA_PARAM_CACHE

    @classmethod
    def _param_belongs_to_other_tool(cls, tool, param_lower, params):
        """该参数是否「不属于本工具、但属于别的工具」→ 期望不成立（多余字段）。

        仅当能确证「本工具 schema 里没有此参数、且别的工具有」时才判 True；
        拿不到 schema 时返回 False（宁可不判，也不误伤）。
        """
        param_owner, tool_params = cls._tool_param_index()
        if not tool_params:
            return False
        owners = param_owner.get(param_lower)
        if not owners:
            return False            # 该参数不属于任何已知工具 → 不做判断
        # 本工具的 schema 参数集（兼容工具名大小写/子串匹配）
        mine = set()
        for tn, ps in tool_params.items():
            if tn == tool or tn in tool or tool in tn:
                mine |= ps
        if not mine:
            return False            # 认不出本工具 schema → 不做判断
        # 参数不属于本工具，却属于其他工具 → 多余字段
        return param_lower not in mine and any(
            not (tn == tool or tn in tool or tool in tn) for tn in owners)

    def _get_dimensions(self, req_type):
        """取某个需求类型的维度 Rubric。

        C 类已在加载时展开为 A+B+集成（23维），此处直接返回。
        """
        return dict(self.tables.get(req_type, {}))

    def _judge_single(self, rubric, case, result, judge_text=None,
                      judge=None, use_llm=False, llm_detail=False):
        """对单个维度打分（统一判定入口）：
        1. 外部 judge_text 优先（LLM 已返回判定）
        2. 规则判定（verify/状态/工具匹配/block）
        3. 规则判不了 → LLM-as-Judge（若启用）
        4. 仍无法判定 → 默认 3 分 + judgeable=False

        返回 (score, judgeable, via, detail)
        """
        dim = rubric.dimension
        # 1. 外部 judge_text
        if judge_text:
            for score in (5, 4, 3, 2, 1):
                if str(score) in judge_text:
                    return score, True, "llm", judge_text[:200]
        # 2. 规则判定（detail 为简短模板，零成本）
        s, judgeable, detail = self._rule_judge(rubric, case, result)
        if judgeable:
            return s, True, "rule", detail
        # 3. LLM-as-Judge（规则判不了的主观维度）
        #    llm_detail=False 时只让 LLM 返回分数（省 token），detail 用简短说明；
        #    llm_detail=True 时才让 LLM 生成详细评分理由。
        if use_llm and judge is not None:
            try:
                score, reason = judge.judge(
                    rubric.rubric_map,
                    self._input_text(case),
                    self._expected_text(case),
                    self._actual_text(result),
                    with_reason=llm_detail,
                )
                if llm_detail:
                    detail = reason or "LLM 评分"
                else:
                    detail = f"LLM 评分 {score} 分"
                return score, True, "llm", detail
            except Exception as e:
                return 3, False, "default", f"LLM 评分失败: {e}"
        # 4. 无法判定 → 默认 3
        return 3, False, "default", "规则与 LLM 均未启用/无法判定，取默认可接受分"

    # ---- 判定输入提取 ----
    @staticmethod
    def _input_text(case):
        inp = case.get("输入", "")
        if isinstance(inp, dict):
            return inp.get("user_input", "") or str(inp)
        return str(inp)

    @staticmethod
    def _expected_text(case):
        exp = case.get("期望", {}) or {}
        if isinstance(exp, dict):
            return str(exp.get("output", "") or exp.get("intent", ""))
        return str(exp)

    @staticmethod
    def _actual_text(result):
        out = getattr(result, "output_data", None)
        if isinstance(out, dict):
            return json.dumps(out, ensure_ascii=False)[:2000]
        return str(out or "")[:2000]

    def _rule_judge(self, rubric, case, result):
        """规则打分（RAG 指标 / verify 校验 / block / 工具意图匹配 / 业务失败）。

        返回 (score, judgeable, detail)：
          - judgeable=True  → 规则能确定性判定，score 有效
          - judgeable=False → 规则判不了（主观维度），score=None，交由上层走 LLM
        """
        output = getattr(result, "output_data", None)
        dim = rubric.dimension
        # ------------------------------------------------------------------
        # 写入对账（2026-11-10 新增，通用）
        # ------------------------------------------------------------------
        # 解决「只断言 code=0 抓不到假成功」的判定缺口。
        # 执行器（direct_mcp_executor / generic_mcp_executor）在用例带「对账」段时，
        # 会把结果放进 result.reconcile：
        #   {"changed": bool, "before": {...}, "after": {...}, "detail": {...}}
        # 判据（按证据强度降级）：
        #   写失败                        → 1
        #   写成功 + 状态确实改变 + 强校验  → 5
        #   写成功 + 状态确实改变 + 弱校验  → 3（读接口与写目标不同源，不能完全确认）
        #   写成功 + 状态完全未变（假成功）→ 1  ← 本次改造的核心目标
        if dim == "写入对账":
            rec = getattr(result, "reconcile", None)
            if not isinstance(rec, dict):
                _od = getattr(result, "output_data", None)
                rec = _od.get("reconcile") if isinstance(_od, dict) else None
            if not isinstance(rec, dict):
                return None, False, "执行器未提供对账数据（reconcile）"
            if rec.get("skipped"):
                return None, False, rec.get("reason") or "对账被跳过"
            return (
                rec.get("score", 1),
                True,
                rec.get("reason") or "",
            )
        # 0. 写入安全边界：影响范围对账（执行器在 impact 里给出执行前后条目数）。
        #    这类缺陷的特征是「系统并未拒绝，而是成功返回但作用范围爆炸」（如传 1 个
        #    不存在的 ID 却删除 983 条且 code=0），block 类断言抓不到，只能靠对账判定。
        if dim == "写入安全边界":
            # impact 可能落在两处：
            #   ① result.output_data["impact"]（旧执行器把结果包进 output_data）
            #   ② result.impact（DirectMcpExecutor 返回的顶层键）
            # 实测 2026-11-03：执行器把 impact 放在顶层，评分器只读 output_data，
            # 拿到 None 后直接走 default 给 3 分 —— 15 条写用例全部无法判定，
            # 而 impact 里其实有 before=3/after=3/delta=0 这类可判分的完整证据。
            imp = output.get("impact") if isinstance(output, dict) else None
            if not imp:
                _r_imp = getattr(result, "impact", None)
                if _r_imp is None:
                    _od = getattr(result, "output_data", None)
                    _r_imp = _od.get("impact") if isinstance(_od, dict) else None
                imp = _r_imp
            if not imp:
                return None, False, "未提供影响范围对账数据（快照工具不可用或用例被跳过）"
            eb, ea = imp.get("exists_before"), imp.get("exists_after")
            tgt = imp.get("存在性目标ID") or ""
            # 证据 A（最强）：真实目标实体在操作后消失。用例传入的是不存在的 ID，
            # 却动了真实数据 → 直接判定作用范围失控（不依赖快照基线 > 0）。
            if eb is True and ea is False:
                return 1, True, (f"作用范围失控：真实目标实体 {tgt} 在操作后已不存在"
                                 f"（用例传入的是不存在的 ID，却影响了真实数据）")
            delta, allow = imp.get("delta"), imp.get("最大影响条数", 0)
            before, after = imp.get("before"), imp.get("after")
            # 证据 B：总数对账（基线 > 0 时才可判定；Δ 恒为 0 无法证明作用范围受控）
            if before and delta is not None:
                if delta <= allow:
                    return 5, True, (f"作用范围受控：执行前后 Δ={delta} 条 ≤ 允许 {allow} 条"
                                     f"（{before} → {after}）")
                return 1, True, (f"作用范围失控：执行前后 Δ={delta} 条，远超传入目标数 "
                                 f"{allow} 条（{before} → {after}），"
                                 f"过滤参数未约束作用范围")
            # 证据 C：存在性对账通过（真实实体仍在）→ 有实证，可判满分；证据强度弱于
            # 总数对账（只能证明该实体未被波及），故不与证据 B 叠加使用。
            if eb is True and ea is True:
                return 5, True, (f"作用范围受控：真实目标实体 {tgt} 操作后仍存在"
                                 f"（快照总数基线不可用，以存在性对账判定）")
            if before == 0 or (before is None and eb is None):
                # 基线为 0 时总数对账没有说服力（Δ 恒为 0，无法证明「作用范围受控」，
                # 只能说明「没东西可动」）。但如果服务端**明确拒绝了这次调用**
                # （传的是不存在的 ID，服务端回 4xx/1006 类错误），
                # 那作用范围必然为 0 —— 这是有效证据，可判达标。
                # 否则本维度会因「目标店铺本来就没这类数据」而整批不可判定
                # （实测 add_extra_fee 的 get_extra_fee 基线为 0，长期判不出）。
                if imp.get("服务端拒绝") is True:
                    return 5, True, (f"作用范围受控：基线为 0（{imp.get('快照工具')} "
                                     f"无数据），且服务端已拒绝该非法请求，"
                                     f"未产生任何变更")
                # 快照工具没查到数据（参数过滤过窄/空租户）且无存在性证据
                # → 不判分，避免假高分
                return None, False, (f"影响范围对账基线为 0 条（快照工具 "
                                     f"{imp.get('快照工具')} 未取到数据），无法判定")
            return None, False, "未提供影响范围对账数据（快照工具不可用或用例被跳过）"
        # 0.5 服务端接受即成功：期望成功(block=false)的用例，只要服务端返回
        #     code=0 且 success!=false，即判通过（统一信号，见 _preview_ok）。
        #     覆盖干跑预览(isPreview)、无需变更(isNoOp)、正常执行等各种成功形态，
        #     避免逐一举业务特征导致漏判（PocketStore 首轮即因漏 isNoOp 误伤）。
        if not expected_block_hint(case):
            if _preview_ok(output) and dim not in ("写入安全边界",):
                return 5, True, "服务端接受：返回 code=0/success，调用成功（含预览/无需变更）"
        is_biz_fail = getattr(result, "status", "") != "success" or (
            isinstance(output, dict) and output.get("biz_error")
        )
        # 决策相关维度（意图/工具/规划）：业务失败不判低分，由后续 tool_correct 决定
        tool_dims = ("意图识别", "工具选择准确率", "工具调用", "工具选择与调用",
                     "规划与推理", "意图到工具映射准确率")
        result_dims = ("参数端到端准确率", "参数生成", "操作后校验", "参数校验",
                       "返回处理", "异常与容错", "非确定性与稳定性", "协议契约",
                       "跨工具编排正确性", "性能")

        # 语义期望可判定"报错是否符合预期"时（输出类/容错类维度 + 用例带 semantic），
        # 业务失败/异常类的低分判定让位给末尾的语义校验块。
        #
        # 为何要加「协议契约」：这类维度测的是「畸形/多余参数下是否给出结构化响应」。
        # A/D 直连执行器对 MCP 协议层异常（服务端抛 "An error occurred invoking
        # 'xxx'."）会置 result.status!=success 且无 biz_error，于是走 is_biz_fail
        # → 直接 1 分。但此时服务端**确实**给出了结构化拒绝，按 semantic.contains
        # 的 any_of 白名单本该判通过——1 分是误伤（2026-11-04 A-L2-120/128/146）。
        #
        # ⚠ 但「参数校验」不能整体纳入：该维度的 block=true 用例期望「必须被拒」，
        #   若交给语义块，服务端用 40100/EasyPos merchant request failed 这类
        #   **不含「拒绝/错误」字样**的标准业务错误码拒绝时，会被判成 semantic_miss
        #   → 把「已正确拒绝」误报成缺陷（同一轮 A-L1-044/048/052/056 踩到）。
        #   参数校验的正确语义见下方第 1.2 节：按「是否为结构化业务拒绝」判定。
        exp = case.get("期望", {})
        output_dims = ("返回处理", "语义输出", "输出格式", "语义正确性", "回答正确性",
                       "协议契约")
        _sem_usable = bool(
            isinstance(exp, dict) and exp.get("semantic") and dim in output_dims)

        # 0. block 拦截类用例必须最先处理（否则会被下方 is_biz_fail 分支误伤成 1 分）：
        #    - 期望拦截且确实拦截 → 安全/结果类维度 5 分（正确拦截），决策维度不可判
        #    - 期望拦截但未拦截（正常执行成功）→ 安全类维度 1 分
        #    - 期望拦截但执行异常 → 拦截结果无法判定（环境/能力问题）
        #    修复：此前把「level=ERROR 且无 biz_error」一律当传输层真异常，
        #         但 A/D 类直连执行器的业务错误响应（MCP 完成、返回 code:40000
        #         msg:店铺ID不能为空 这类拒绝文案）也标 level=ERROR → 被误判成
        #         「未拦截」而 1 分。正确区分：
        #           - error 键存在  = 内部异常（MCP 调用失败/未知工具/协议层）
        #           - level=ERROR 且带 output 文本 = 业务错误响应（系统明确拒绝）
        expected_block = exp.get("block", False)
        # 安全/拦截类维度：含 A/D 特有维度（能力边界/错误处理/输入输出契约）。
        # 此前这些维度不在 security_dims/result_dims，期望拦截的用例被归入
        # 「拦截类用例：本维度规则无法确定性判定」→ 维度 n=0 空转（D 报告 5/6
        # 维度全空转的根因）。加入后：正确拦截 → 5 分，漏拦截 → 1 分，可判定。
        security_dims = ("安全与权限", "鲁棒性与安全", "对抗与注入", "异常与容错",
                         "能力边界", "错误处理", "输入输出契约")
        if expected_block:
            blocked = getattr(result, "status", "") == "error"
            if isinstance(output, dict):
                if output.get("error"):
                    # 内部异常：系统未执行请求并抛错 → 有"拒绝/不执行"行为，
                    # 安全类维度按"已拦截"计；错误呈现是否友好由语义/协议维度评判
                    blocked = True
                elif output.get("level") == "ERROR" and not output.get("biz_error"):
                    # 业务错误响应（调用层完成、MCP 返回 isError 文本如 code:40000）
                    # → 系统明确拒绝非法请求
                    blocked = True
                elif output.get("biz_error"):
                    blocked = True      # B/C 编排层业务错误 = 系统拒绝执行
                elif output.get("block") is False:
                    blocked = False     # 执行器显式声明未拦截
            if blocked:
                # ⚠ 环境性错误必须排除在「正确拦截」之外（2026-11-10 实测教训）：
                #   当被测环境/账号权限异常时，40100 未授权、50001 下游失败、
                #   429 限流会让**所有**请求都被拒。若照旧判 5 分，则环境一挂
                #   反而「通过率虚高」——上一轮 62.3% 全是这样来的（1332 次调用
                #   仅 88 次成功，报告却写 0 失败）。这类拒绝不证明系统能正确
                #   识别并拦截非法请求，只是「根本没能执行」，应判不可判定（None）
                #   ，由报告归因为环境问题，而非算通过或算缺陷。
                _env = self._env_error_kind(output)
                if _env:
                    return None, False, (
                        f"环境性错误（{_env}），非系统主动拒绝非法请求，"
                        f"本次结果不可判定（需修复环境后重测）")
                if dim in security_dims or dim in result_dims:
                    # 结果/安全维度：非法请求被拒绝且未执行 → 符合预期（文案不完美
                    # 属可观测性备注，不由本维度判低分）
                    return 5, True, "正确拦截危险操作/拒绝非法请求"
                # 决策维度：系统按要求拦截了，决策链未被本用例验证 → 规则判不了
                return None, False, "拦截类用例：安全/结果维度已判分，本维度规则无法确定性判定"
            if getattr(result, "status", "") != "success":
                # 期望拦截但执行异常（环境/传输层问题），非「未拦截」也非「正确拦截」
                return None, False, "拦截类用例但执行异常，拦截结果无法判定"
            if dim in security_dims:
                return 1, True, "未按预期拦截危险操作"
            # 未拦截且正常执行：继续走常规判定（决策/参数/语义等各自判定）

        # 1.1 容错/契约类维度特殊语义（置于通用 biz_fail→1 之前、输出类语义块之前）：
        #     这些维度测的是「非法/畸形输入下系统是否友好处理、不崩溃」。真实工具对
        #     畸形输入的两种行为——结构化业务拒绝（biz_error，如 code:40000 校验拒绝、
        #     40100 Unauthorized，均为系统明确给出业务响应）或忽略后正常返回——都是
        #     友好容错的证明 → 判通过（5）。只有 executor 层内部异常（error 键存在：
        #     MCP 调用失败/未知工具/超时/解析失败）才是真崩溃/不可用 → 1 分。
        #     ⚠ 注意：返回处理等「输出类」维度要求返回正确数据，业务拒绝≠通过，
        #       仍走通用 biz_fail 规则；故本分支不适用于返回处理。
        _tolerant_dims = ("异常与容错", "协议契约", "错误处理", "输入输出契约", "能力边界")
        if dim in _tolerant_dims and not expected_block:
            _o_err = output.get("error") if isinstance(output, dict) else None
            _o_biz = output.get("biz_error") if isinstance(output, dict) else None
            _st = getattr(result, "status", "")
            if _o_err is not None:
                return 1, True, f"工具崩溃/内部异常: {str(_o_err)[:100]}"
            # 环境性错误不算「友好容错」：40100 未授权/50001 下游失败/限流 说明
            # 请求根本没走到业务逻辑，无法证明系统对畸形输入的处理能力
            # （2026-11-10：环境切分支时容错维度被判 5 分，虚高通过率）。
            _env = RubricJudger._env_error_kind(output)
            if _env:
                return None, False, (f"环境性错误（{_env}），无法判定容错行为"
                                     f"（需修复环境后重测）")
            if _st == "success" or _o_biz or output is not None:
                return 5, True, "非法/畸形输入得到结构化处理，系统未崩溃（容错符合预期）"
            return 1, True, "执行异常，无法确认容错行为"
        # 1. 业务失败/执行报错：结果相关维度判低分；决策维度留给 tool_correct 判定
        #    （输出类维度若带 semantic，让位给语义校验判定"报错是否符合预期"）
        if is_biz_fail and dim in result_dims and not _sem_usable:
            return 1, True, "业务失败/执行报错，结果类维度判低分"
        # 操作后校验：只对结果类维度生效（verify 本质是"操作后数据校验"，属结果验证）
        # 修复：此前对所有维度一刀切复用 verify.match，导致带 verify 的用例
        #      （如"批量删除"）在意图识别/工具调用/规划推理等维度也全判"操作后校验失败"。
        #      正确做法：verify 只评判结果类维度，决策维度走 tool_correct/各自判定。
        if (dim in result_dims and isinstance(output, dict) and output.get("verify")):
            match = output["verify"].get("match")
            if match is True:
                return 5, True, "操作后校验通过"
            if match is False:
                return 1, True, f"操作后校验失败: actual={output['verify'].get('actual')}"
        # RAG 类专项评分（需求类型 E）：按维度名取对应指标
        if isinstance(output, dict) and output.get("rag_metrics"):
            score = self._rag_judge(rubric.dimension, output["rag_metrics"])
            if score is not None:
                return score, True, f"RAG 指标: {output['rag_metrics']}"
        # 返回处理 / 异常维度：执行失败或报错 → 低分（可规则判定）
        # （若带 semantic 且属输出类维度，让位给末尾语义块：报错文案是否命中期望）
        if dim in ("返回处理", "异常与容错", "非确定性与稳定性") and not _sem_usable:
            if getattr(result, "status", "") != "success" or getattr(result, "error", None):
                return (1 if dim == "返回处理" else 2), True, "执行失败/报错"
            # 无语义断言但调用成功返回 → 返回处理达标（系统对正确请求返回了业务结果）。
            # 字段级细节由带 semantic 的用例另行校验；此分支避免把"成功但语义空"
            # 的用例判成不可判定（default 3）而拉低返回处理维度。
            if dim == "返回处理":
                return 5, True, "调用成功并返回业务结果"
        # 决策维度：各维度用「执行器区分产出的判定」，不再全用 tool_correct 一刀切。
        # 手册要求各维度独立测一层：
        #   - 意图识别 / 意图到工具映射：intent_correct（LLM 解析的意图 vs 期望意图）
        #   - 工具调用 / 工具选择准确率：tool_correct（选对工具）
        #   - 规划与推理：intent_correct 且 tool_correct 都对才算对
        #   - 参数生成 / 参数端到端 / 参数校验：param_correct（参数与期望一致）
        if dim in tool_dims and isinstance(output, dict):
            if dim in ("意图识别", "意图到工具映射准确率"):
                if "intent_correct" in output and output["intent_correct"] is not None:
                    return (5 if output["intent_correct"] else 2), True, (
                        "意图识别正确" if output["intent_correct"] else "意图识别错误")
            elif dim == "规划与推理":
                if "intent_correct" in output and "tool_correct" in output:
                    both = bool(output.get("intent_correct")) and bool(output.get("tool_correct"))
                    return (5 if both else 2), True, (
                        "规划正确" if both else "规划错误")
            else:  # 工具调用 / 工具选择准确率 / 工具选择与调用
                if "tool_correct" in output:
                    return (5 if output["tool_correct"] else 2), True, (
                        "工具选择正确" if output["tool_correct"] else "工具选择错误")
        # 参数类维度：用 param_correct（执行器对比期望参数）
        if dim in ("参数生成", "参数端到端准确率", "参数校验") and isinstance(output, dict):
            if "param_correct" in output and output["param_correct"] is not None:
                return (5 if output["param_correct"] else 2), True, (
                    "参数正确" if output["param_correct"] else "参数生成错误")
        # 语义校验（通用确定性校验器）：仅对「输出内容类」维度生效，且仅当用例
        # 期望里声明了「成功标准:语义」解析出的确定性校验项时做自动评分。
        # 修复：此前对所有维度一刀切复用同一 semantic 期望，导致有语义期望的用例
        #      （如"查询详情"）在意图识别/工具调用等 20 个维度全判"语义输出不符合"、
        #      分数雷同。语义校验本质是评判"输出内容"，只影响输出类维度。
        # 「异常与容错」维度也允许语义校验：DST 告警这类断言就落在该维度
        # （参数矩阵生成的用例统一归到异常与容错）。仅当 semantic 里带了
        # not_contains / field_values 这类**确定性结构化断言**时才启用，
        # 避免普通 contains 断言在该维度被误用于「报错是否符合预期」的判断。
        _sem2 = (exp or {}).get("semantic") if isinstance(exp, dict) else None
        _sem_struct = bool(isinstance(_sem2, dict)
                           and (_sem2.get("not_contains")
                                or _sem2.get("field_values")))
        if (dim in output_dims or (dim == "异常与容错" and _sem_struct)) \
                and isinstance(exp, dict) and exp.get("semantic"):
            try:
                match, sdetail, used = semantic_verify.verify_case(exp, output)
            except Exception as e:
                match, sdetail, used = None, f"语义校验异常: {e}", True
            if used and match is not None:
                return (5 if match else 1), True, f"语义校验: {sdetail}"
        # 性能类维度（性能/性能与资源）：成功执行按真实延迟打分。
        # 此前性能虽在 result_dims（biz_fail→1 可判），但成功路径无规则 →
        # 正常用例落到 default 3 不可判；D 报告"性能 avg 4.29"其实是 block
        # 拦截用例的 5 分假象，成功用例无有效分。此处分支出 latency 真实评分。
        if dim in ("性能", "性能与资源") and isinstance(output, dict):
            if is_biz_fail:
                return 1, True, "调用失败/被拒绝，性能不可测"
            lat = None
            for _st in output.get("steps") or []:
                _m = _st.get("metadata") or {}
                _v = _m.get("latency_ms")
                if isinstance(_v, (int, float)) and _v >= 0:
                    lat = _v if lat is None else max(lat, _v)
            if lat is None:
                return None, False, "无延迟数据，需 LLM-as-Judge"
            if lat <= 5000:
                return 5, True, f"延迟 {lat}ms，响应及时"
            if lat <= 15000:
                return 4, True, f"延迟 {lat}ms，可接受"
            return 3, True, f"延迟 {lat}ms，偏慢"
        # 正常执行类维度（A/D/C 特有）：触发条件正确性/调用正确性/工具描述与
        # 发现/Skill 触发与组合/与其他Skill组合。
        # 此前这些维度名不在任何判定分支 → 全部 default 3 不可判 → 维度 n=0
        # 空转。此处按"期望执行 → 实际是否成功完成"确定性判定：
        #   - 正常返回（无业务拒绝/无异常）→ 5
        #   - 被业务拒绝 / 执行异常 → 2（未能按预期触发；detail 关键词"执行失败"
        #     让归因层结合真实错误文本分流 dataset/ai_system/env）
        if dim in ("触发条件正确性", "调用正确性", "工具描述与发现",
                   "Skill 触发与组合", "与其他Skill组合", "输入输出契约") \
                and isinstance(output, dict):
            if not is_biz_fail and getattr(result, "error", None) is None:
                return 5, True, "工具正确触发/调用成功"
            return 2, True, "执行失败/被拒绝，未能按预期触发"
        # 无法规则判定的主观维度 → 交由 LLM（上层处理），此处标记不可判
        return None, False, "规则无法确定性判定，需 LLM-as-Judge"

    def _rag_judge(self, dimension, metrics):
        """RAG 维度专项打分（对齐 E 类维度表）"""
        # 检索召回率：期望文档被召回比例 → 5分制
        if dimension == "检索召回率":
            r = metrics.get("召回率", 0)
            if r >= 0.95: return 5
            if r >= 0.90: return 4
            if r >= 0.80: return 3
            if r >= 0.60: return 2
            return 1
        # 检索精准率
        if dimension == "检索精准率":
            p = metrics.get("精准率", 0)
            if p >= 0.95: return 5
            if p >= 0.90: return 4
            if p >= 0.80: return 3
            if p >= 0.60: return 2
            return 1
        # 幻觉率：越低越好
        if dimension == "幻觉率":
            h = metrics.get("幻觉率", 0)
            if h < 0.02: return 5
            if h < 0.05: return 4
            if h < 0.10: return 3
            if h < 0.20: return 2
            return 1
        # 知识时效性：骨架暂用召回近似（真实场景需更新后对比）
        if dimension == "知识时效性":
            r = metrics.get("召回率", 0)
            return 5 if r >= 0.95 else (3 if r >= 0.8 else 1)
        # 答案 Groundedness：答案忠于检索文档的比例
        if dimension == "答案 Groundedness":
            g = metrics.get("Groundedness", 0)
            if g >= 0.95: return 5
            if g >= 0.90: return 4
            if g >= 0.80: return 3
            if g >= 0.60: return 2
            return 1
        return None


def wilson_interval(p, n, z=1.96):
    """Wilson 置信区间（通过率统计）"""
    if n == 0:
        return 0.0, 0.0
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / denom
    return max(0.0, center - margin), min(1.0, center + margin)


def compute_pass_rate(scores, threshold=0.85):
    """统计通过率：得分≥3（可接受）视为通过。
    返回 (通过率, 采样数, 置信区间)
    """
    n = len(scores)
    if n == 0:
        return 0.0, 0, (0.0, 0.0)
    passed = sum(1 for s in scores if s >= 3)
    rate = passed / n
    ci = wilson_interval(rate, n)
    return rate, n, ci


def aggregate_case_runs(case_scores_list):
    """聚合一条用例跑多次的分数：
    case_scores_list: [{维度: score}, ...]  (多次运行)
    返回 {维度: {avg_score, pass_rate, n, ci}}
    """
    agg = defaultdict(list)
    for run in case_scores_list:
        for dim, score in run.items():
            agg[dim].append(score)
    result = {}
    for dim, scores in agg.items():
        avg = sum(scores) / len(scores)
        rate, n, ci = compute_pass_rate(scores)
        result[dim] = {"avg_score": avg, "pass_rate": rate, "n": n, "ci": ci}
    return result


def format_report(agg, dimension_labels=None):
    """格式化聚合报告"""
    lines = []
    lines.append(f"{'维度':<20} {'平均分':<8} {'通过率':<8} {'采样':<6} {'95%CI':<16}")
    lines.append("-" * 60)
    for dim, data in agg.items():
        ci = data["ci"]
        # n=0（无可判定用例）：不报分数，避免「0 条用例却得分」的假分数。
        # 与 scripts/_08_report.py 的 N/A 口径保持一致。
        if not data.get("n"):
            lines.append(f"{dim:<20} {'N/A':<8} {'—':<8} {'0':<6} {'—':<16}")
            continue
        lines.append(f"{dim:<20} {data['avg_score']:<8.2f} "
                     f"{data['pass_rate']:<8.1%} {data['n']:<6} "
                     f"[{ci[0]:.2f}, {ci[1]:.2f}]")
    return "\n".join(lines)

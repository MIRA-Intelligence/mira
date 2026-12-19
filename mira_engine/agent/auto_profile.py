"""Resolve Auto locally from the current user request, without an inference call."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mira_engine.session.manager import Session

# A profile name, file path, or the name of a UI feature is not a research task.
_ROUTINE = re.compile(
    r"切换.{0,8}(?:模式|profile)|(?:文献调研|科研|实验|研究|论文).{0,5}(?:模块|按钮|页面|模式|菜单|文件夹|目录|插件)"
    r"|(?:修复|调试|安装|卸载|配置|重启|登录|部署|研究一下).{0,35}(?:mira|codex|服务|代理|环境|插件|bug|界面|功能|模块)"
    r"|(?:新增|增加|添加|切换|默认|修改|优化|配置).{0,30}(?:profile|提示词|system prompt)"
    r"|(?<![a-z])(?:oauth|sign[ -]?in|proxy|bug|profile switcher|research (?:mode|module|button|tab))(?![a-z])"
    r"|(?:换个话题|回到普通|退出科研|不(?:用|要|做|讨论|涉及)(?:做)?(?:科研|研究|实验|文献调研))",
    re.I,
)
_RESEARCH = re.compile(
    r"科研(?:课题|选题|方向|问题|思路|假设|方案)|研究(?:课题|方向|问题|假设|方案|设计|方法|思路|计划|目的|背景|意义|现状|对象|终点|结果)"
    r"|(?:讨论|聊聊|分析|设计|申请|申报|我的|这个|有个|一个|这项|一项).{0,18}课题"
    r"|(?:我|我们)(?:想|要|正在|在|打算)研究(?!一下)"
    r"|(?:研究|探讨|考察|分析|评估).{1,30}对.{1,30}的(?:影响|作用|效应)"
    r"|文献(?:调研|检索|综述|回顾|筛选)|系统综述|荟萃分析|临床试验|随机对照|队列研究"
    r"|(?:消融|对照|预|动物|细胞)实验|实验(?:设计|方案|结果|数据|假设|组和对照组)|样本量(?:估算|计算)"
    r"|科学问题|科学假说|开题报告|基金申请|国自然|科研项目|前瞻性研究|回顾性研究|横断面研究"
    r"|(?:设计|验证|开展|进行|规划|做个|做一个|做一组).{0,14}(?:实验|试验|研究)"
    r"|(?:实验|研究).{0,10}(?:可行性|对照组|创新点)"
    r"|\b(?:research (?:topic|question|proposal|project|hypothes[ie]s|design|plan)|literature (?:review|search)"
    r"|(?:design|plan|conduct|run|propose) (?:a |an |the )?(?:\w+ ){0,3}(?:study|experiments?|trial)"
    r"|systematic review|meta-analysis|clinical trial|cohort study|sample size|control group"
    r"|(?:ablation|controlled) (?:experiment|study)|experimental (?:design|results)|study design|grant proposal)\b",
    re.I,
)
_SUBJECT = re.compile(
    r"实验|假说|假设|队列|患者|受试者|疗效|预后|病理|生物标志物|影像组学|磁共振|文献|论文|期刊|课题"
    r"|(?<![a-z0-9])(?:experiments?|hypothes[ei]s|cohorts?|patients?|biomarkers?|papers?|manuscript|literature|pubmed"
    r"|mri|fmri|mrsi|dmri|dwi|qsm|eeg|pet|rna-seq)(?![a-z0-9])", re.I,
)
_INQUIRY = re.compile(
    r"设计|评估|预测|验证|探讨|分析|相关性|因果|机制|研究|讨论|对比|比较|检索|调研|解读|复现|创新|搜集|查找|帮我找|撰写"
    r"|\b(?:design|investigate|evaluat\w*|assess|predict\w*|analy[sz]\w*|mechanism|validate|replicate"
    r"|compare|test|review|study|search|find|write|interpret)\b", re.I,
)
_FOLLOW_UP = re.compile(
    r"^(?:好[的啊]?|是的|可以|那|再|接着|继续|按|基于|对于|如果|请继续|具体|第[一二三四\d]|还有)"
    r"|^(?:为什么|怎么做|如何验证|怎么验证|为什么呢|怎么办)[？?。！!]*$"
    r"|上述|刚才|这个(?:方案|问题|结果|方法)|样本量|混杂因素|对照组|显著性|偏倚|统计功效"
    r"|\b(?:continue|go on|what if|what about|how (?:would|do|can) we|confounders?|statistical power)\b", re.I,
)


def resolve_turn_profile(selected: str, content: str, session: Session, *, plan: bool = False) -> str:
    """Track only the effective mode. The persisted selector remains Auto."""
    if selected != "auto":
        session.metadata.pop("auto_profile", None)
        return selected
    # Ignore fenced code, inline commands and Markdown quotations.
    text = re.sub(r"```.*?(?:```|\Z)|`[^`]*`|^>.*?$", "", content[:4096], flags=re.M | re.S).strip()
    previous = bool(session.messages) and session.metadata.get("auto_profile") == "research"
    effective = "normal"
    if plan:
        effective = "research"
    elif not _ROUTINE.search(text):
        if _RESEARCH.search(text) or (_SUBJECT.search(text) and _INQUIRY.search(text)):
            effective = "research"
        elif previous and _FOLLOW_UP.search(text):
            effective = "research"
    session.metadata["auto_profile"] = effective
    return effective

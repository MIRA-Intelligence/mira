"""What a model provider does with the data Mira sends it (the data-terms badge).

The built-in entries summarize each provider's published API data-handling terms
with a direct link to the official source document; an administrator can override
or add an entry under ``providers.<name>.dataTerms``. A provider (or custom
endpoint) not matched here shows "terms unknown" rather than a guess. A local
server (Ollama, vLLM, OVMS, or a loopback/private address) keeps everything on
the machine or local network.
"""

from __future__ import annotations

import ipaddress
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

if TYPE_CHECKING:
    from mira_engine.config.schema import Config

Training = Literal["no", "yes", "depends", "unknown", "local"]

VERIFIED_AT = "2026-12"


@dataclass(frozen=True)
class _BuiltinTerms:
    training: Training
    retention_days: int | None
    source: str
    note: str
    note_zh: str
    provider_name: str = ""
    verified_at: str = VERIFIED_AT


# Published API data-handling terms verified against each provider's official
# legal/privacy documentation (December 2026). ``retention_days`` reflects the
# provider's documented default API log retention (0 = zero routine retention;
# None = no fixed window published or varies by plan/upstream).
_BUILTIN: dict[str, _BuiltinTerms] = {
    "anthropic": _BuiltinTerms(
        training="no",
        retention_days=30,
        source="https://privacy.anthropic.com/en/articles/7996868",
        provider_name="Anthropic",
        note=(
            "Commercial API inputs and outputs are not used to train Claude models. "
            "Logs are retained up to 30 days for safety and abuse monitoring unless a "
            "Zero Data Retention (ZDR) agreement is enabled."
        ),
        note_zh=(
            "商业 API 的输入与输出默认不用于模型训练；日志默认最多保留 30 天用于安全与防滥用监控，"
            "企业客户可另签零数据留存（ZDR）协议。"
        ),
    ),
    "openai": _BuiltinTerms(
        training="no",
        retention_days=30,
        source="https://platform.openai.com/docs/guides/your-data",
        provider_name="OpenAI",
        note=(
            "OpenAI does not train models on API inputs or outputs by default. "
            "Abuse-monitoring logs are retained up to 30 days unless eligible customers "
            "enable Zero Data Retention (ZDR)."
        ),
        note_zh=(
            "OpenAI 默认不使用 API 输入和输出训练模型；防滥用监控日志默认保留最多 30 天，"
            "符合条件的企业客户可申请零数据留存（ZDR）。"
        ),
    ),
    "azure_openai": _BuiltinTerms(
        training="no",
        retention_days=30,
        source="https://learn.microsoft.com/azure/ai-foundry/responsible-ai/openai/data-privacy",
        provider_name="Azure OpenAI",
        note=(
            "Prompts and completions stay inside your Azure tenant and are not used to "
            "train foundation models. Abuse-monitoring logs are kept up to 30 days "
            "unless modified content filtering (exemption) is approved."
        ),
        note_zh=(
            "数据保留在 Azure 商业租户内，不用于训练基础模型；防滥用监控日志默认保留最多 30 天，"
            "企业可申请豁免以实现免存储。"
        ),
    ),
    "gemini": _BuiltinTerms(
        training="depends",
        retention_days=None,
        source="https://ai.google.dev/gemini-api/terms",
        provider_name="Google Gemini API",
        note=(
            "Paid Gemini API tiers do not use prompts or outputs to train Google models. "
            "Free tier requests may be used to improve Google products and train models, "
            "and may be reviewed by human reviewers."
        ),
        note_zh=(
            "付费 API 层数据不用于模型训练；免费层（Free Tier）输入输出可能被用于改进 Google 产品与训练模型，"
            "并可能经过人工审阅。"
        ),
    ),
    "openai_codex": _BuiltinTerms(
        training="depends",
        retention_days=None,
        source="https://openai.com/policies/how-your-data-is-used-to-improve-model-performance",
        provider_name="OpenAI Codex (ChatGPT Plan)",
        note=(
            "Depends on your ChatGPT plan and account settings: Business/Enterprise plans "
            "exclude data from training by default; Plus/Pro plans may train unless "
            "\"Improve the model for everyone\" is turned off."
        ),
        note_zh=(
            "取决于 ChatGPT 订阅套餐及隐私设置：Team/Enterprise 默认不用于训练；"
            "Plus/Pro 个人订阅需在账号设置中关闭「为所有人改进模型」。"
        ),
    ),
    "github_copilot": _BuiltinTerms(
        training="depends",
        retention_days=None,
        source="https://docs.github.com/copilot/responsible-use",
        provider_name="GitHub Copilot",
        note=(
            "Depends on your Copilot tier (Free/Pro/Business/Enterprise) and your "
            "account or organization's telemetry and snippet-collection privacy settings."
        ),
        note_zh=(
            "取决于 Copilot 套餐类型（Free/Pro/Business/Enterprise）以及个人或组织的隐私与代码片段收集设置。"
        ),
    ),
    "mira_ai": _BuiltinTerms(
        training="depends",
        retention_days=None,
        source="https://account.mira-intelligence.com/privacy",
        provider_name="Mira AI",
        note=(
            "Mira's gateway does not store prompt or reply content (only token usage and "
            "billing metadata). Requests are forwarded to upstream model providers "
            "(such as Paratera MaaS and model vendors), whose data policies govern inference."
        ),
        note_zh=(
            "Mira 网关本身不存储提示词或回复内容，仅记录 token 用量与计费元数据；"
            "推理请求会转发给上游算力/模型服务商（如并行科技 MaaS 及各模型原厂），实际留存与训练条款受上游协议约束。"
        ),
    ),
    "deepseek": _BuiltinTerms(
        training="yes",
        retention_days=None,
        source="https://cdn.deepseek.com/policies/zh-CN/deepseek-open-platform-privacy-policy.html",
        provider_name="DeepSeek",
        note=(
            "Unless separately agreed in writing, DeepSeek's Open Platform may use "
            "encrypted, de-identified API inputs and outputs to develop, train, evaluate, "
            "and improve models and safety systems. No fixed API retention window or ZDR is published."
        ),
        note_zh=(
            "除另有书面约定外，DeepSeek 开放平台在加密及去标识化前提下，可能将 API 输入与输出用于开发、"
            "训练、评估和改进模型与安全系统；未公布固定留存天数或 API 零留存选项。"
        ),
    ),
    "dashscope": _BuiltinTerms(
        training="no",
        retention_days=30,
        source="https://help.aliyun.com/zh/model-studio/privacy-notice",
        provider_name="Alibaba Cloud Model Studio (DashScope)",
        note=(
            "Pay-as-you-go Model Studio / DashScope API commits not to train models on "
            "your conversation data without authorization. Inference logs are kept up to "
            "30 days by default (enterprise ZDR available on international regions); "
            "third-party models follow their respective provider terms."
        ),
        note_zh=(
            "阿里云百炼按量 API 承诺未经授权不会使用对话数据训练模型；推理数据默认保留不超过 30 天"
            "（国际站企业空间支持开通 ZDR）；接入的三方模型需遵循对应三方条款。"
        ),
    ),
    "dashscope_token_plan": _BuiltinTerms(
        training="depends",
        retention_days=None,
        source="https://help.aliyun.com/zh/model-studio/token-plan-permissions-and-usage",
        provider_name="Alibaba Cloud Bailian Token Plan",
        note=(
            "Depends on Token Plan edition: Personal / Coding Plan inputs and outputs are "
            "used for service improvement and model optimization (Section 5.2.2); "
            "Team Plan commits not to use conversation data for model training."
        ),
        note_zh=(
            "取决于套餐版本：百炼 Token Plan 个人版及 Coding Plan 的输入输出将用于服务改进与模型优化"
            "（服务协议第 5.2.2 条）；团队版承诺不使用对话数据训练模型。"
        ),
    ),
    "zhipu": _BuiltinTerms(
        training="no",
        retention_days=None,
        source="https://docs.bigmodel.cn/cn/terms/privacy-policy",
        provider_name="Zhipu AI (BigModel / Z.ai)",
        note=(
            "BigModel / Z.ai API Business Services do not use customer inputs or outputs "
            "for model training without separate consent (except as needed for safety/abuse "
            "review or user-submitted troubleshooting feedback). No fixed retention period is published."
        ),
        note_zh=(
            "智谱开放平台（BigModel / Z.ai 商业 API）原则上未经单独同意不将客户数据用于模型训练或优化"
            "（触发安全合规审核或主动提交排障反馈除外）；未公布固定留存天数。"
        ),
    ),
    "zhipu_coding_plan": _BuiltinTerms(
        training="no",
        retention_days=None,
        source="https://docs.bigmodel.cn/cn/terms/subscription-agreement-team",
        provider_name="Zhipu GLM Coding Plan",
        note=(
            "GLM Coding Plan terms state that usage data is not used for model training "
            "by default (excluding safety compliance review and troubleshooting feedback). "
            "Note that official terms restrict usage to supported coding tools."
        ),
        note_zh=(
            "智谱 GLM Coding Plan 协议明确数据默认不用于模型训练（安全审核与主动排障反馈除外）；"
            "另请注意官方条款对适用编程工具有额外限制。"
        ),
    ),
    "moonshot": _BuiltinTerms(
        training="depends",
        retention_days=None,
        source="https://platform.kimi.com/docs/guide/zero-data-retention",
        provider_name="Moonshot AI (Kimi)",
        note=(
            "Mainland China enterprise customers are excluded from model training by default "
            "and may request Zero Data Retention (ZDR). International OpenPlatform terms "
            "(kimi.ai, Section 4) allow service/model improvement unless separately agreed in writing."
        ),
        note_zh=(
            "国内企业客户默认不用于模型训练并可申请企业级零留存（ZDR）；国际站（kimi.ai）开放平台条款"
            "默认允许用于改进服务与模型，如需禁止训练须另签企业书面协议。"
        ),
    ),
    "kimi_code": _BuiltinTerms(
        training="depends",
        retention_days=None,
        source="https://platform.kimi.com/docs/agreement/modeluse",
        provider_name="Kimi Code",
        note=(
            "Depends on account region and enterprise agreement: mainland enterprise "
            "accounts exclude model training by default, whereas standard/international "
            "terms permit using content to improve services unless agreed otherwise in writing."
        ),
        note_zh=(
            "取决于账号区域与企业协议：国内企业客户默认不用于模型训练；普通开发者及国际站条款"
            "默认允许用于服务与模型优化，除非另签书面协议。"
        ),
    ),
    "minimax": _BuiltinTerms(
        training="yes",
        retention_days=None,
        source="https://platform.minimax.cn/protocol/user-agreement",
        provider_name="MiniMax",
        note=(
            "Open Platform Terms (Section 6.3) authorize using encrypted, de-identified "
            "inputs and outputs for service optimization, analytics, troubleshooting, and "
            "risk control. No explicit no-training commitment, fixed deletion window, or ZDR is published."
        ),
        note_zh=(
            "MiniMax 开放平台用户协议第 6.3 条授权在加密去标识化后，将输入与对应输出用于服务优化、"
            "统计分析、问题排查及安全风控；未公开明确的不训练承诺、固定删除周期或零留存（ZDR）选项。"
        ),
    ),
    "minimax_token_plan": _BuiltinTerms(
        training="yes",
        retention_days=None,
        source="https://platform.minimax.cn/protocol/user-agreement",
        provider_name="MiniMax Token Plan",
        note=(
            "Governed by MiniMax Open Platform Terms (Section 6.3), permitting de-identified "
            "inputs and outputs for service optimization and analytics, with no published "
            "no-training guarantee or Zero Data Retention option."
        ),
        note_zh=(
            "适用 MiniMax 开放平台用户协议第 6.3 条，允许在去标识化后将输入输出用于服务优化与分析，"
            "未公开明确的不训练承诺或零留存（ZDR）选项。"
        ),
    ),
    "volcengine": _BuiltinTerms(
        training="no",
        retention_days=0,
        source="https://ark.volcengine.com/region:cn-beijing/docs/volcengine-ark-platform-terms",
        provider_name="VolcEngine Ark (火山方舟)",
        note=(
            "VolcEngine Ark Platform Terms (Section 3.7.7) commit not to store or use "
            "customer data to train or optimize models without separate consent; inference "
            "prompts and responses are not retained by default (excluding compliance review, "
            "anomaly alerts, and user-initiated troubleshooting)."
        ),
        note_zh=(
            "火山方舟专用条款第 3.7.7 条承诺未经单独同意不存储、不使用客户数据训练或优化模型；"
            "推理网关与节点默认零留存（内容安全审查、异常告警及用户主动排障除外）。"
        ),
    ),
    "volcengine_coding_plan": _BuiltinTerms(
        training="no",
        retention_days=0,
        source="https://ark.volcengine.com/region:cn-beijing/docs/volcengine-ark-platform-terms",
        provider_name="VolcEngine Coding Plan",
        note=(
            "Covered by VolcEngine Ark Platform Terms (Section 3.7.7): no model training "
            "without separate consent and zero default inference retention (excluding "
            "compliance filtering, anomaly alerts, and troubleshooting)."
        ),
        note_zh=(
            "遵循火山方舟平台专用条款第 3.7.7 条：未经单独同意不用于模型训练，推理会话默认零留存"
            "（合规过滤、异常告警及主动排障除外）。"
        ),
    ),
    "volcengine_agent_plan": _BuiltinTerms(
        training="no",
        retention_days=0,
        source="https://ark.volcengine.com/region:cn-beijing/docs/volcengine-ark-platform-terms",
        provider_name="VolcEngine Agent Plan",
        note=(
            "Covered by VolcEngine Ark Platform Terms (Section 3.7.7): no model training "
            "without separate consent and zero default inference retention (excluding "
            "compliance filtering, anomaly alerts, and troubleshooting)."
        ),
        note_zh=(
            "遵循火山方舟平台专用条款第 3.7.7 条：未经单独同意不用于模型训练，推理会话默认零留存"
            "（合规过滤、异常告警及主动排障除外）。"
        ),
    ),
    "byteplus": _BuiltinTerms(
        training="no",
        retention_days=None,
        source="https://docs.byteplus.com/api/docs/ModelArk/BytePlus_ModelArk_Data_Processing",
        provider_name="BytePlus ModelArk",
        note=(
            "BytePlus ModelArk acts as a data processor and does not use customer data "
            "for its own model training without authorization. Inputs/outputs triggering "
            "content-safety filters may be retained for 180 days in Malaysia."
        ),
        note_zh=(
            "BytePlus ModelArk 作为数据处理者，未经客户授权不将客户数据用于自有模型训练；"
            "仅命中内容安全过滤的输入输出会在马来西亚保留 180 天。"
        ),
    ),
    "byteplus_coding_plan": _BuiltinTerms(
        training="no",
        retention_days=None,
        source="https://docs.byteplus.com/api/docs/ModelArk/BytePlus_ModelArk_Data_Processing",
        provider_name="BytePlus Coding Plan",
        note=(
            "Covered by BytePlus ModelArk data-processing terms: customer data is not "
            "used for model training without authorization; content-filter hits are "
            "retained for 180 days."
        ),
        note_zh=(
            "遵循 BytePlus ModelArk 数据处理条款：未经客户授权不用于自有模型训练；"
            "命中内容过滤的数据保留 180 天。"
        ),
    ),
    "qianfan": _BuiltinTerms(
        training="no",
        retention_days=None,
        source="https://aca.bce.baidu.com/doc/qianfan/s/Cmh4stmpy",
        provider_name="Baidu Qianfan (百度千帆)",
        note=(
            "Mainland China Qianfan User Agreement (Section 5.1(6)) states inference "
            "inputs/outputs, documents, and datasets are not used for model training and "
            "are not shared with third parties. No fixed retention window is published "
            "(international terms may differ)."
        ),
        note_zh=(
            "百度千帆国内用户协议第 5.1(6) 条明确不使用推理输入输出、知识文档和数据集进行模型训练，"
            "也不与第三方共享；未公布固定留存天数（国际站条款可能有所不同）。"
        ),
    ),
    "openrouter": _BuiltinTerms(
        training="depends",
        retention_days=None,
        source="https://openrouter.ai/docs/guides/privacy/provider-logging",
        provider_name="OpenRouter",
        note=(
            "OpenRouter itself does not store prompts or train on them by default, but "
            "actual handling depends on the routed upstream provider and your OpenRouter "
            "Privacy settings (you can enforce ZDR and block training providers in settings)."
        ),
        note_zh=(
            "OpenRouter 自身默认不存储提示词也不用于训练，但实际留存与训练政策取决于所路由的下游模型供应商"
            "及您的账号隐私设置（可在隐私设置中开启 ZDR 并禁用允许训练的供应商）。"
        ),
    ),
    "siliconflow": _BuiltinTerms(
        training="no",
        retention_days=0,
        source="https://api-docs.siliconflow.cn/docs/legals/privacy-policy",
        provider_name="SiliconFlow (硅基流动)",
        note=(
            "API prompts and outputs are processed transiently in memory only, are not "
            "persisted to disk, and are not used for pre-training, fine-tuning, or other "
            "commercial purposes. Only billing/operational metadata (model, tokens, status) is kept."
        ),
        note_zh=(
            "硅基流动 API 仅在当次推理期间短暂处理输入输出，不持久化落盘存储，亦不用于大模型预训练、"
            "微调或其他商业用途；仅保留模型名、Token 用量、状态码等计费与运维元数据。"
        ),
    ),
    "aihubmix": _BuiltinTerms(
        training="depends",
        retention_days=0,
        source="https://docs.aihubmix.com/en/api/Data-Pravicy",
        provider_name="AiHubMix",
        note=(
            "AiHubMix enables Zero Data Retention on its own gateway by default (storing "
            "only usage metadata), but requests are forwarded to upstream model vendors "
            "with their own retention/training terms. Opting out of ZDR allows de-identified training."
        ),
        note_zh=(
            "AiHubMix 网关本身默认开启零数据留存（仅存用量元数据），但请求仍转发至各上游模型原厂，"
            "具体留存与训练条款取决于所选上游供应商（如主动关闭 ZDR 换折扣，去标识化数据可能用于训练）。"
        ),
    ),
    "groq": _BuiltinTerms(
        training="no",
        retention_days=30,
        source="https://console.groq.com/docs/your-data",
        provider_name="Groq",
        note=(
            "Groq does not train or fine-tune models on API inputs or outputs. Inference "
            "data is not retained by default, though reliability/abuse logs may be kept "
            "up to 30 days; any customer can enable Zero Data Retention (ZDR) in Data Controls."
        ),
        note_zh=(
            "Groq 不会将 API 输入输出用于模型训练或微调；默认不保留推理数据，仅在故障排查或防滥用时"
            "最长保留 30 天，可在控制台 Data Controls 中一键开启零数据留存（ZDR）。"
        ),
    ),
    "xai": _BuiltinTerms(
        training="no",
        retention_days=30,
        source="https://docs.grok.com/console/faq/security",
        provider_name="xAI",
        note=(
            "xAI never trains on API inputs or outputs without explicit permission. "
            "API requests and responses are encrypted and retained for 30 days by default "
            "for auditing/safety; Zero Data Retention (ZDR) is available."
        ),
        note_zh=(
            "xAI 未经明确授权绝不使用 API 请求与响应数据进行模型训练；默认加密暂存 30 天用于安全审计，"
            "支持开启零数据留存（ZDR）。"
        ),
    ),
    "mistral": _BuiltinTerms(
        training="depends",
        retention_days=30,
        source="https://help.mistral.ai/en/articles/455207-can-i-opt-out-of-my-input-or-output-data-being-used-for-training",
        provider_name="Mistral AI",
        note=(
            "Stateless API inputs/outputs are retained for 30 rolling days for abuse "
            "monitoring (ZDR can be requested). Training depends on disabling \"Anonymous "
            "improvement data\" in Admin Panel › Privacy; Labs/Preview models always allow training."
        ),
        note_zh=(
            "无状态 API 数据默认保留 30 天用于防滥用（可申请 ZDR）；是否用于模型训练取决于后台 Privacy 中是否关闭"
            "「Anonymous improvement data」开关（且 Labs/Preview 预览模型始终可能用于训练）。"
        ),
    ),
    "nvidia": _BuiltinTerms(
        training="depends",
        retention_days=None,
        source="https://assets.ngc.nvidia.com/products/api-catalog/legal/NVIDIA%20API%20Trial%20Terms%20of%20Service.pdf",
        provider_name="NVIDIA NIM API",
        note=(
            "Hosted trial APIs (build.nvidia.com) generally do not store content after "
            "the session, but Trial Terms allow anonymized product/model improvement and "
            "are non-production only; paid enterprise subscriptions have separate terms "
            "(self-hosted NIM stays local)."
        ),
        note_zh=(
            "托管试用 API（build.nvidia.com）会话结束后通常不留存，但试用条款允许匿名数据用于产品与模型改进"
            "且仅限测试；生产环境适用付费企业订阅协议（自托管 NIM 数据完全留在本地）。"
        ),
    ),
    "stepfun": _BuiltinTerms(
        training="yes",
        retention_days=None,
        source="https://platform.stepfun.ai/docs/en/agreement/userservice",
        provider_name="StepFun (阶跃星辰)",
        note=(
            "StepFun Open Platform Terms grant a broad license to use prompts, outputs, "
            "and API logs to improve services, and explicitly authorize model training "
            "and fine-tuning in designated/early-access programs unless restricted by a separate enterprise agreement."
        ),
        note_zh=(
            "阶跃星辰开放平台用户协议授予广泛许可使用提示词、输出及调用日志改进服务，特定/早期计划"
            "明确允许用于模型训练与微调；企业客户需签署独立 DPA 或书面协议限制。"
        ),
    ),
    "xiaomi_mimo": _BuiltinTerms(
        training="no",
        retention_days=None,
        source="https://privacy.mi.com/XiaomiMiMoPlatform/zh_CN/",
        provider_name="Xiaomi MiMo",
        note=(
            "Xiaomi MiMo Privacy Policy states that text content submitted via the API "
            "will not be used for model training or other purposes without prior consent. "
            "No fixed retention duration or Zero Data Retention toggle is published."
        ),
        note_zh=(
            "小米 MiMo 隐私政策明确未经事先同意，不会将您通过 API 提交的文本内容用于模型训练或其他用途；"
            "未公布固定留存天数，暂未提供零数据留存（ZDR）开关。"
        ),
    ),
    "paratera": _BuiltinTerms(
        training="depends",
        retention_days=None,
        source="https://user.paratera.com/reg/privacy_policy/index.html",
        provider_name="Paratera MaaS (并行科技)",
        note=(
            "Paratera MaaS aggregates multiple upstream LLM vendors; no standalone MaaS "
            "no-training or ZDR commitment is published on its public privacy policy page, "
            "so data handling depends on your enterprise contract and the selected upstream model."
        ),
        note_zh=(
            "并行科技 MaaS 聚合多家上游大模型服务，公开隐私条款未单列 MaaS 不训练或零留存（ZDR）承诺，"
            "具体数据处理以所签企业协议及所选上游模型服务商规则为准。"
        ),
    ),
}

# Hostname suffixes used to infer a known provider when the user connects via a
# custom OpenAI-compatible endpoint (e.g. ``custom`` provider with an official URL).
_HOST_TO_PROVIDER: tuple[tuple[str, str], ...] = (
    ("api.anthropic.com", "anthropic"),
    ("api.openai.com", "openai"),
    ("chatgpt.com", "openai_codex"),
    (".openai.azure.com", "azure_openai"),
    (".cognitiveservices.azure.com", "azure_openai"),
    ("generativelanguage.googleapis.com", "gemini"),
    ("api.githubcopilot.com", "github_copilot"),
    ("api.mira-intelligence.com", "mira_ai"),
    ("api.deepseek.com", "deepseek"),
    ("token-plan.cn-beijing.maas.aliyuncs.com", "dashscope_token_plan"),
    ("dashscope.aliyuncs.com", "dashscope"),
    ("dashscope-intl.aliyuncs.com", "dashscope"),
    ("open.bigmodel.cn", "zhipu"),
    ("api.z.ai", "zhipu"),
    ("api.kimi.com", "kimi_code"),
    ("api.moonshot.cn", "moonshot"),
    ("api.moonshot.ai", "moonshot"),
    ("api.minimaxi.com", "minimax"),
    ("api.minimax.io", "minimax"),
    ("api.minimax.chat", "minimax"),
    (".volces.com", "volcengine"),
    (".bytepluses.com", "byteplus"),
    (".byteintlapi.com", "byteplus"),
    ("qianfan.baidubce.com", "qianfan"),
    ("openrouter.ai", "openrouter"),
    ("api.siliconflow.cn", "siliconflow"),
    ("api.siliconflow.com", "siliconflow"),
    ("aihubmix.com", "aihubmix"),
    ("api.groq.com", "groq"),
    ("api.x.ai", "xai"),
    ("api.mistral.ai", "mistral"),
    ("integrate.api.nvidia.com", "nvidia"),
    ("inference-api.nvidia.com", "nvidia"),
    ("api.stepfun.com", "stepfun"),
    ("api.stepfun.ai", "stepfun"),
    ("api.xiaomimimo.com", "xiaomi_mimo"),
    ("api.xiaomi.com", "xiaomi_mimo"),
    (".paratera.com", "paratera"),
)


@dataclass(frozen=True)
class DataTerms:
    provider: str
    training: Training
    retention_days: int | None = None
    note: str = ""
    note_zh: str = ""
    source: str = ""
    verified_at: str = ""
    provider_name: str = ""
    origin: Literal["builtin", "config", "local", "unknown"] = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_host(api_base: str | None) -> str:
    if not api_base:
        return ""
    return (urlparse(api_base if "://" in api_base else f"http://{api_base}").hostname or "").lower()


def _is_local(api_base: str | None) -> bool:
    host = _extract_host(api_base)
    if not host:
        return False
    if host in {"localhost", "host.docker.internal"} or host.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private or address.is_link_local


def _infer_provider_from_api_base(api_base: str | None) -> str | None:
    host = _extract_host(api_base)
    if not host:
        return None
    for pattern, provider_key in _HOST_TO_PROVIDER:
        if pattern.startswith("."):
            if host.endswith(pattern):
                return provider_key
        elif host == pattern or host.endswith(f".{pattern}"):
            return provider_key
    return None


def terms_for(config: "Config", provider: str | None, model: str | None = None) -> DataTerms:
    from mira_engine.providers.registry import find_by_name

    name = provider or ""
    if not name or name == "auto":
        name = config.get_provider_name(model) or ""
    settings = config.providers.entry(name) if name else None
    spec = find_by_name(name) if name else None
    display_name = spec.display_name if spec else name

    override = getattr(settings, "data_terms", None)
    if override is not None:
        return DataTerms(
            provider=name,
            training=override.training,
            retention_days=override.retention_days,
            note=override.note,
            source=override.source,
            provider_name=display_name,
            origin="config",
        )

    api_base = config.get_api_base(model, name) if name else None
    if (spec and spec.is_local) or _is_local(api_base):
        return DataTerms(
            provider=name,
            training="local",
            retention_days=0,
            note="Local or private-network server; prompts and responses stay on your machine or LAN.",
            note_zh="本地或内网部署推理服务，提示词与模型回复均不离开您的本机或局域网。",
            provider_name=display_name,
            origin="local",
        )

    matched_key = name if name in _BUILTIN else _infer_provider_from_api_base(api_base)
    if matched_key and matched_key in _BUILTIN:
        entry = _BUILTIN[matched_key]
        return DataTerms(
            provider=matched_key,
            training=entry.training,
            retention_days=entry.retention_days,
            note=entry.note,
            note_zh=entry.note_zh,
            source=entry.source,
            verified_at=entry.verified_at,
            provider_name=entry.provider_name or display_name,
            origin="builtin",
        )

    return DataTerms(
        provider=name,
        training="unknown",
        note=(
            "Mira does not have verified API data-handling terms for this custom endpoint. "
            "Check your provider's API terms or set providers.<name>.dataTerms in config.json."
        ),
        note_zh=(
            "Mira 尚未收录该自定义接口的官方数据处理条款。请查阅对应服务商的 API 协议，"
            "或在 config.json 中通过 providers.<name>.dataTerms 手动声明。"
        ),
        provider_name=display_name,
        origin="unknown",
    )

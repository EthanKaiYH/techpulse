"""Select a short, evidence-based reading list from both news categories."""

from dataclasses import dataclass
import json
import re
from urllib.parse import urlsplit

from ..models import AIEvent
from .events import MODEL_RELEASE_VENDORS, OFFICIAL_MODEL_SOURCES, OFFICIAL_TOOL_CHANGELOGS

SECTION_LIMIT = 5

AGENT = re.compile(r"\bagents?\b|\bagentic\b|智能体|代理编排", re.I)
STACK = re.compile(r"\b(?:python|golang|go sdk|go library|fastapi|langgraph|langchain|pydantic)\b|Go\s*(?:语言|后端)", re.I)
TOPICS = re.compile(
    r"\b(?:tool call(?:ing|s)?|function calling|orchestrat\w*|sandbo[x]\w*|"
    r"run resum\w*|retry|retries|checkpoints?|idempoten\w*|traces?|tracing|"
    r"observability|telemetry|evals?|evaluation|benchmarks?|latency|"
    r"cost routing|model routing|token cost|permissions?|MCP (?:servers?|clients?)|parallel execution)\b|"
    r"工具调用|任务编排|沙箱|断点恢复|重试|幂等|可观测|链路追踪|评测|延迟|降本|权限|模型路由",
    re.I,
)
IMPLEMENTATION = re.compile(
    r"\b(?:SDK|framework|runtime|library|CLI|API|sandbox|harness|gateway|"
    r"scheduler|switchboard|tracing|eval(?:uation)? toolkit)\b|工具包|开发框架|编排引擎|试用入口",
    re.I,
)
CHANGE = re.compile(
    r"\b(?:introduc\w*|now supports?|add(?:s|ed)?|launch\w*|enables?|new (?:support|feature|capability)|"
    r"generally available|open[- ]source)\b|新增|开放试用|正式上线|推出|开源|现已支持", re.I,
)
EVIDENCE = re.compile(
    r"\b(?:source code|example code|reference implementation|architecture|"
    r"postmortem|incident review|reproducib\w*|benchmark results?|measurements?|"
    r"case study|p9[059]|failure rate|success rate|trace spans?)\b|"
    r"源码|代码示例|可复现|架构图|架构设计|故障复盘|实测|成功率|对照实验",
    re.I,
)
METRIC = re.compile(r"\b(?:p9[059]|\d+(?:\.\d+)?\s*(?:ms|seconds?|tokens?/s)|\d+(?:\.\d+)?%)\b", re.I)
FREE = re.compile(
    r"\b(?:free (?:tier|trial|credits?|quota|access)|(?:try|use|access)\b.{0,90}\bfor free|"
    r"at no (?:cost|charge)|no credit card (?:required|needed))\b|免费(?:试用|额度|体验|调用|访问)|无需绑卡", re.I,
)
UNCERTAIN = re.compile(
    r"\b(?:formerly free|no longer free|free trial ended|not free|coming soon|waitlist|paid plans? only)\b|"
    r"限付费|免费结束|即将开放|等待名单|已停止免费", re.I,
)
MODEL = re.compile(
    r"\b(?:gpt[- ]?\d|claude\b|gemini\b|grok\b|qwen\b|deepseek\b|llama\b|kimi\b|mistral\b|glm[- ]?\d)|"
    r"通义千问|智谱|豆包|可灵", re.I,
)
TRY = re.compile(r"\b(?:try|sign up|playground|console|available|free credits?|free quota)\b|注册|入口|试用|已开放|额度", re.I)
ROUTINE = re.compile(
    r"\b(?:typo|bump dependencies|dependency bumps?|chore|bug fixes?|security patches?|deprecated)\b|"
    r"仅修复|依赖更新|文档勘误|已弃用", re.I,
)
KNOWN_TOOLS = re.compile(r"\b(?:Claude[- ]Code|GitHub Copilot|OpenAI Agents SDK|openai-agents-python|"
                         r"VS Code|Vercel AI SDK|Ollama|LangChain|Cursor|Grok Build)\b", re.I)
SHOW_HN = re.compile(r"^show hn:\s*([^:–—|]+?)(?:\s[-–—|]\s|:\s|$)", re.I)
OFF_TOPIC = re.compile(
    r"\b(?:video editors?|social media comments?|reddit comments?|job market|"
    r"clinical trial outcomes|funding round)\b|融资轮|就业市场|视频剪辑|临床试验结果",
    re.I,
)
OFFICIAL_HOSTS = {
    "anthropic.com", "claude.com", "openai.com", "deepmind.google", "google.com",
    "github.blog", "grok.com", "x.ai", "cursor.com", "vercel.com", "ollama.com",
    "langchain.com", "mistral.ai", "deepseek.com", "openrouter.ai",
}


@dataclass(frozen=True)
class Pick:
    event: AIEvent
    project: str
    score: int
    free: bool = False


def _normalized(name: str) -> str:
    return re.sub(r"[\W_]+", "", name.casefold())


def _source_info(event: AIEvent) -> tuple[str, bool, bool]:
    url = urlsplit(event.source_url)
    host = (url.hostname or "").lower()
    parts = url.path.strip("/").split("/")
    repo = host == "github.com" and len(parts) >= 2 and bool(parts[1])
    official = repo or any(host == domain or host.endswith("." + domain) for domain in OFFICIAL_HOSTS)
    known = KNOWN_TOOLS.search(event.title)
    show = SHOW_HN.search(event.title)
    if known:
        name = known.group()
        return _normalized(name.replace("openai-agents-python", "OpenAI Agents SDK")), official, repo
    if show:
        return _normalized(show.group(1)), official, repo
    if repo:
        return _normalized(parts[1]), official, repo
    return host.removeprefix("www.") + url.path.rstrip("/").casefold(), official, repo


def event_body(event: AIEvent, hn_bodies: dict[int, str]) -> str:
    raw = json.loads(event.raw_json)
    return (raw.get("body") if "body" in raw else hn_bodies.get(raw.get("hn_id"))) or ""


def _free_model(body: str, official: bool) -> bool:
    if not official:
        return False
    # Keep price and model claims together. Broad "free tier" marketing alone does not qualify.
    for match in FREE.finditer(body):
        excerpt = body[max(0, match.start() - 110):match.end() + 110]
        if MODEL.search(excerpt) and TRY.search(excerpt) and not UNCERTAIN.search(excerpt):
            return True
    return False


def _classify(event: AIEvent, body: str) -> tuple[Pick | None, Pick | None]:
    project, official, repository = _source_info(event)
    title = event.title
    if OFF_TOPIC.search(title) or title.casefold().startswith("ask hn:"):
        return None, None
    text = title + "\n" + body
    agent = bool(AGENT.search(text))
    stack = bool(STACK.search(text))
    topic = bool(TOPICS.search(text))
    evidence = bool(EVIDENCE.search(text))
    tool_signal = bool(IMPLEMENTATION.search(text))
    new_evidence = bool(CHANGE.search(body) and TOPICS.search(body))
    demo = SHOW_HN.search(title) and (repository or bool(TRY.search(body) or EVIDENCE.search(body)))
    substantial = ((event.event_type == "tool_update" or official) and new_evidence
                   and (tool_signal or topic) and (agent or stack or bool(KNOWN_TOOLS.search(title))))
    new_tool = demo and tool_signal and topic and (agent or stack)
    free = _free_model(body, official) and (tool_signal or bool(TRY.search(body)))
    tool = None
    if free or (substantial or new_tool) and not (ROUTINE.search(title) and not new_evidence):
        tool = Pick(event, project, 2 * int(stack) + 2 * int(new_evidence) + int(official) + int(evidence), free)
    engineering = agent and topic and (
        EVIDENCE.search(body) or EVIDENCE.search(title) and repository or repository and tool_signal
    )
    article = Pick(event, project, 2 * int(stack) + 2 * int(evidence) + int(bool(METRIC.search(text))) +
                   int(repository)) if engineering else None
    return tool, article


def select_for_edition(events: list[AIEvent], hn_bodies: dict[int, str]) -> list[AIEvent]:
    """Input is newest first. Keep the best item for each project across both sections."""
    model_events = [
        event for event in events if event.event_type == "model_data"
        or (event.event_type == "model_release" and event.source_id in OFFICIAL_MODEL_SOURCES
            and event.vendor in MODEL_RELEASE_VENDORS and event.model_name)
    ]
    execution_models = [event for event in events if event.event_type == "execution_model"
                        and event.source_id == "api:hf-mirror"]
    changelogs = [event for event in events if event.source_id in OFFICIAL_TOOL_CHANGELOGS
                  and event.event_type == "tool_update"]
    deployments: list[AIEvent] = []
    tools: list[Pick] = []
    engineering: list[Pick] = []
    for event in events:
        if event.source_id in OFFICIAL_TOOL_CHANGELOGS:
            continue
        if event.event_type not in {"tool_update", "industry_news", "agent_delivery"}:
            continue
        if event.event_type == "industry_news" and "digest_evidence" in json.loads(event.raw_json):
            deployments.append(event)
            continue
        tool, article = _classify(event, event_body(event, hn_bodies))
        if tool:
            tools.append(tool)
        elif article:
            engineering.append(article)

    projects: set[str] = set()

    def take(picks: list[Pick], kind: str) -> list[AIEvent]:
        chosen = []
        for pick in picks:
            if pick.project in projects:
                continue
            projects.add(pick.project)
            pick.event.event_type = kind
            chosen.append(pick.event)
            if len(chosen) == SECTION_LIMIT:
                break
        return chosen

    ranked = sorted(tools, key=lambda pick: pick.score, reverse=True)
    free = next((pick for pick in ranked if pick.free), None)
    if free:
        ranked = [free, *[pick for pick in ranked if pick is not free]]
    return [
        *model_events,
        *execution_models,
        *changelogs,
        *take(ranked, "tool_update"),
        *take(sorted(engineering, key=lambda pick: pick.score, reverse=True), "agent_delivery"),
        *deployments,
    ]

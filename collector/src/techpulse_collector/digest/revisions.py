"""Compare article and event revisions using source evidence, without an LLM."""

from dataclasses import dataclass
import json
import re
from urllib.parse import urlsplit

from ..models import AIEvent
from .events import MODEL_NAMES, OFFICIAL_MODEL_SOURCES, OFFICIAL_TOOL_CHANGELOGS, article_version, normalize_model


PREVIEW = r"\b(?:teas\w+|preview\w*|plans? to|expected to|reportedly|rumou?rs?)\b|预告|预览|据称|计划推出"
ANNOUNCED = r"\b(?:announc\w+|introduc\w+|launch\w*|releas\w+|unveil\w*)\b|官宣|宣布|正式发布|推出"
FUTURE = r"\b(?:will|coming soon|planned|expected|waitlist)\b|将(?:于|在|向|开放)|即将|等待名单"
NEGATED = re.compile(r"\b(?:not|never|no longer|isn't|aren't|won't|unavailable)\b|尚未|并未|不可用|已停止", re.I)
ROLLOUT = r"\b(?:roll(?:s|ing)? out|phased rollout|gradual rollout)\b|分批开放|逐步(?:开放|推出|上线)"
AVAILABLE = r"\b(?:available|can (?:now )?(?:try|use|run|deploy|access))\b|已(?:经)?(?:开放|上线|可用)|现(?:在|已)可"
OTHER_EVENTS = re.compile(r"\b(?:versus|vs\.?\s|review|benchmark|compared with|alternatives?|outage|recall)\b|评测|对比|故障", re.I)
MODEL_PATTERNS = [(vendor, re.compile(r"(?<!\w)(?:" + pattern + r")(?![\w-]|\.\d)", re.I))
                  for vendor, pattern in MODEL_NAMES]
AWS = re.compile(r"\b(?:AWS|Amazon Web Services|Amazon Bedrock)\b|亚马逊云(?:科技)?", re.I)
LOCAL = re.compile(r"\b(?:on[- ]prem(?:ises?)?|locally|local (?:deployment|inference)|"
                   r"(?:own|private|customer(?:s'|.s)?) (?:hardware|servers?|data cent(?:er|re)s?))\b|本地|自有(?:机房|硬件)", re.I)
DEPLOY = re.compile(r"\b(?:run\w*|deploy\w*|host\w*|inference)\b|部署|运行|推理", re.I)
AWS_PRODUCTS = ("AWS Outposts", "AWS AI Factories", "Amazon Bedrock")
PROVIDERS = {
    "OpenAI": r"\bOpen\s?AI\b|\bGPT[- ]?\d",
    "Anthropic": r"\bAnthropic\b|\bClaude\b",
    "Google": r"\bGemini\b",
    "Meta": r"\bLlama\b",
    "Mistral": r"\bMistral\b",
}
SCOPES = {
    "Google AI Studio": r"\b(?:Google )?AI Studio\b",
    "Gemini Live API": r"\b(?:Gemini )?Live API\b",
    "Gemini 应用": r"\b(?:the )?Gemini app\b|Gemini\s*应用",
    "Google Translate": r"\bGoogle Translate\b",
    "Google Meet": r"\bGoogle Meet\b",
    "Google Search": r"\b(?:Google )?Search\b",
    "Antigravity": r"\bAntigravity\b",
    "Android": r"\bAndroid\b",
    "iOS": r"\biOS\b",
    "欧盟": r"\b(?:EU(?!-)|European Union)\b|欧盟",
    "欧洲": r"\bEurope\b|欧洲",
    "美国": r"\b(?:US(?!-)|United States)\b|美国",
    "全球": r"\b(?:worldwide|globally)\b|全球",
    **{name: r"\b" + name + r"\b" for name in AWS_PRODUCTS},
}
AUDIENCES = {
    "部分用户": r"\b(?:select(?:ed)?|some) users\b|部分用户",
    "订阅用户": r"\b(?:paid (?:users|plans)|subscribers)\b|付费用户|订阅用户",
    "企业客户": r"\benterprise (?:users|customers)\b|企业客户",
    "开发者": r"\bfor developers\b|面向开发者",
}
REGIONS = re.compile(r"\b(?:us|eu|ap|sa|ca|me|af|il|mx)-(?:gov-)?[a-z]+-\d+\b", re.I)
DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|"
                  r"May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
                  r"\.? \d{1,2}\b|\d{1,2}\s*月\s*\d{1,2}\s*日", re.I)
DATE_ACTION = re.compile(r"\b(?:available|roll(?:s|ing)? out|launch\w*|releas\w+|opens?)\b|开放|上线|发布", re.I)
CLAUSES = re.compile(r"(?<=[.!?。！？])\s+|[。！？;；\n]+|,?\s+(?:but|while)\s+|"
                     r",?\s+and\s+(?=(?:is|are|will be)\s+(?:rolling out|(?:now )?available))", re.I)
STAGES = ("预告", "已宣布", "计划开放", "分批开放", "已开放")


@dataclass(frozen=True)
class Evidence:
    key: tuple[str, ...]
    facts: dict[str, str]
    section: str


def _models(text: str) -> list[tuple[str, str]]:
    found = [(match.start(), vendor, normalize_model(match.group()))
             for vendor, pattern in MODEL_PATTERNS for match in pattern.finditer(text)]
    return [(vendor, product) for _, vendor, product in sorted(found)]


def _names(patterns: dict[str, str], text: str) -> set[str]:
    return {name for name, pattern in patterns.items() if re.search(pattern, text, re.I)}


def _state(text: str) -> int | None:
    negated = NEGATED.search(text)
    if negated:
        # "Announced, not yet available" still reports an announcement.
        lead = text[:negated.start()]
        return 1 if re.search(ANNOUNCED, lead, re.I) and not re.search(PREVIEW + "|" + FUTURE, lead, re.I) else None
    if re.search(FUTURE, text, re.I) and (DATE_ACTION.search(text) or re.search(r"coming soon|即将", text, re.I)):
        return 2
    if DATE_ACTION.search(text) and DATE.search(text) and re.search(r"\b(?:starting|begins?)\b|起开放", text, re.I):
        return 2
    for stage, pattern in ((0, PREVIEW), (3, ROLLOUT), (4, AVAILABLE), (1, ANNOUNCED)):
        if re.search(pattern, text, re.I):
            return stage
    return None


def evidence(event: AIEvent, body: str, *, displayed: bool = False) -> Evidence | None:
    if event.source_id.startswith("github:") or event.source_id in OFFICIAL_TOOL_CHANGELOGS:
        # GitHub candidates are releases from the configured tool repositories.
        return None
    title = event.title
    combined = title + "\n" + body
    products = _models(title)
    if OTHER_EVENTS.search(title):
        return None
    if AWS.search(combined) and LOCAL.search(combined) and DEPLOY.search(combined):
        platforms = sorted(_names({name: SCOPES[name] for name in AWS_PRODUCTS}, combined))
        providers = _names(PROVIDERS, combined)
        # With no named platform, require both providers as an anchor for this deployment.
        if len(platforms) > 1 or not platforms and not {"OpenAI", "Anthropic"} <= providers:
            return None
        key = ("deployment", "aws", *(platforms or ["openai+anthropic"]))
        section = "industry_news"
    elif (products and event.source_id in OFFICIAL_MODEL_SOURCES and event.event_type not in {"model_data", "execution_model"}
          and (_state(title) is not None or displayed and _state(body) is not None
               or products[0] in _models(body) and _state(body) is not None)):
        vendor, product = products[0]
        key = ("launch", vendor, product)
        section = "model_release"
    else:
        return None

    facts: dict[str, str] = {}
    if key[0] == "deployment":
        for provider in providers:
            facts["provider:" + provider] = "涉及 " + provider + " 模型"

    for clause in CLAUSES.split(combined):
        named = set(_models(clause))
        # A claim about a different named model cannot establish this model's availability.
        state = _state(clause)
        if state is None:
            continue
        if key[0] == "launch" and named - {(key[1], key[2])}:
            if not (clause == title and state in (0, 1)):
                continue
        scopes = _names(SCOPES, clause) | {match.group().lower() for match in REGIONS.finditer(clause)}
        audience = "、".join(sorted(_names(AUDIENCES, clause)))
        if audience:
            scopes = {f"{scope}（{audience}）" for scope in scopes} if scopes else {audience}
        if state in (0, 1):
            scopes = set()
        if state == 4 and not audience and re.search(r"\b(?:only|select(?:ed)?|some|beta)\b|仅限", clause, re.I):
            continue
        for scope in scopes or {""}:
            name = "status:" + scope
            facts[name] = str(max(state, int(facts.get(name, "-1"))))
        if state >= 2 and DATE_ACTION.search(clause):
            for match in DATE.finditer(clause):
                day = " ".join(match.group().split())
                facts["date:" + ",".join(sorted(scopes))] = day
    return Evidence(key, facts, section)


def new_facts(current: dict[str, str], previous: dict[str, str]) -> dict[str, str]:
    return {name: value for name, value in current.items()
            if name not in previous
            or (int(value) > int(previous[name]) if name.startswith("status:") else value != previous[name])}


def describe(facts: dict[str, str]) -> str:
    phrases = []
    for name, value in sorted(facts.items()):
        kind, _, scope = name.partition(":")
        if kind == "status":
            phrases.append((scope + " " if scope else "") + STAGES[int(value)])
        elif kind == "date":
            phrases.append((scope + " " if scope else "") + "开放日期 " + value)
        else:
            phrases.append(value)
    return "，".join(phrases)


def saved_evidence(event: AIEvent) -> Evidence | None:
    if event.source_id.startswith("github:"):
        return None
    # Prior to revision snapshots, only reader-visible text is proof a fact was sent.
    saved = json.loads(event.raw_json).get("digest_evidence")
    if saved is not None:
        return Evidence(tuple(saved["key"]), saved["facts"], event.event_type)
    return evidence(event, event.summary_zh or "", displayed=True)


def official(event: AIEvent, key: tuple[str, ...]) -> bool:
    domains = {
        "aws": ("aws.amazon.com",),
        "google": ("google.com", "blog.google", "deepmind.google"),
        "openai": ("openai.com",),
        "anthropic": ("anthropic.com", "claude.com"),
    }.get(key[1], ())
    host = urlsplit(event.source_url).hostname or ""
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def stored_version(event: AIEvent) -> str:
    raw = json.loads(event.raw_json)
    return raw.get("article_version") or article_version(
        event.source_url, event.title, raw.get("body") or "", event.model_facts,
    )


def prepare_edition(events: list[AIEvent], sent: list[AIEvent], body_for_event) -> tuple[list[AIEvent], int]:
    """Filter before editorial limits. `sent` is newest successful delivery first."""
    previous: dict[tuple[str, ...], dict[str, str]] = {}
    versions = {stored_version(event) for event in sent}
    for event in sent:
        proof = saved_evidence(event)
        if proof is not None:
            facts = previous.setdefault(proof.key, {})
            for name, value in proof.facts.items():
                if name.startswith("status:"):
                    facts[name] = str(max(int(value), int(facts.get(name, "-1"))))
                else:
                    facts.setdefault(name, value)

    groups: dict[tuple[str, ...], list[tuple[AIEvent, Evidence]]] = {}
    unmatched: dict[str, list[AIEvent]] = {}
    skipped = 0
    for event in events:
        proof = evidence(event, body_for_event(event))
        if proof is None:
            if stored_version(event) in versions:
                skipped += 1
            else:
                unmatched.setdefault(event.source_url, []).append(event)
            continue
        prior = previous.get(proof.key, {})
        delta = new_facts(proof.facts, prior)
        if not delta and (stored_version(event) in versions or prior and proof.facts):
            skipped += 1
        else:
            groups.setdefault(proof.key, []).append((event, proof))

    chosen = [max(batch, key=lambda event: (bool(event.model_facts), bool(body_for_event(event))))
              for batch in unmatched.values()]
    for key, batch in groups.items():
        prior = previous.get(key, {})
        batch.sort(key=lambda pair: (len(new_facts(pair[1].facts, prior)), official(pair[0], key)), reverse=True)
        event, proof = batch[0]
        facts = dict(proof.facts)
        for _, other in batch[1:]:
            for name, value in other.facts.items():
                if name.startswith("status:"):
                    facts[name] = str(max(int(value), int(facts.get(name, "-1"))))
                else:
                    facts.setdefault(name, value)
        delta = new_facts(facts, prior)
        event.event_type = proof.section
        if delta:
            prefix = "相比上次：" if key in previous else ""
            event.summary_zh = prefix + describe(delta) + "。"
        raw = json.loads(event.raw_json)
        raw["digest_evidence"] = {"key": key, "facts": delta}
        event.raw_json = json.dumps(raw, ensure_ascii=False)
        chosen.append(event)

    # A release already covers a same-day model listing that has no extra displayable specs.
    launches = {(key[1], key[2]) for key in groups if key[0] == "launch"}
    chosen = [event for event in chosen if not (
        event.event_type == "model_data" and event.model_name and not event.model_facts
        and (event.vendor, normalize_model(event.model_name)) in launches
    )]
    order = {event.id: position for position, event in enumerate(events)}
    return sorted(chosen, key=lambda event: order[event.id]), skipped

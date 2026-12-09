import json

from techpulse_collector.digest.revisions import prepare_edition, saved_evidence
from techpulse_collector.digest.selection import select_for_edition
from techpulse_collector.models import AIEvent


def event(event_id, title, body="", kind="industry_news", url=None, hn_id=None, summary=None):
    raw = {"hn_id": hn_id} if hn_id else {"body": body}
    return AIEvent(id=event_id, title=title, event_type=kind, source_id="test",
                   source_url=url or f"https://article.example/{event_id}",
                   raw_json=json.dumps(raw), summary_zh=summary)


def test_sections_cap_free_slot_and_preserve_models():
    models = [event(80, "Model launch", kind="model_release"),
              event(81, "New context window", kind="model_data")]
    models[0].source_id = "rss:openai-news"
    models[0].vendor = "openai"
    models[0].model_name = "Test Model"
    repost = event(82, "Repost of Model launch", kind="model_release")
    repost.vendor = models[0].vendor
    repost.model_name = models[0].model_name
    tools = [
        event(i, f"Show HN: Project-{i} – Python agent sandbox", "Reference implementation and tracing",
              url=f"https://github.com/user/project-{i}")
        for i in range(1, 9)
    ]
    articles = [
        event(i, f"Agent tracing latency postmortem {i}", "Python architecture and p95 fell from 70 ms to 30 ms")
        for i in range(10, 18)
    ]
    free = event(30, "New model playground", "Try Claude Sonnet for free with 10 free credits in our playground.",
                 url="https://openrouter.ai/announcements/playground")
    picks = select_for_edition([*models, repost, *tools, *articles, free], {})
    assert picks[:2] == models
    assert picks[2] is free
    assert [item.id for item in picks[2:] if item.event_type == "tool_update"] == [30, 1, 2, 3, 4]
    assert [item.id for item in picks if item.event_type == "agent_delivery"] == [10, 11, 12, 13, 14]


def test_evidence_required_and_same_project_does_not_fill_both_sections():
    routine = event(1, "Claude Code · v2.1.333", "Bug fixes. Bump dependencies.", "tool_update",
                    "https://github.com/anthropics/claude-code/releases/tag/v2.1.333")
    upgrade = event(2, "Claude Code · v2.2.0", "Now supports retries and checkpoint recovery for agents.",
                    "tool_update", "https://github.com/anthropics/claude-code/releases/tag/v2.2.0")
    opinion = event(3, "Impact of AI on the developer job market")
    postmortem = event(4, "Claude Code tool calling retries: a Python agent postmortem", "Reference implementation and p95 results")
    hn = event(5, "Go agent retries: production postmortem", hn_id=999)
    invented = event(6, "Great AI platform", summary="Try Claude Sonnet for free with free credits",
                     url="https://openrouter.ai/news/article")
    paid = event(7, "New model playground", "Claude Sonnet is available on paid plans only; free trial ended.",
                 url="https://openrouter.ai/news/paid")
    free_without_model = event(8, "A free playground", "Try the playground with free credits.",
                               url="https://openrouter.ai/news/generic")
    video = event(9, "Show HN: Browser video editor with MCP", "Open-source agent SDK with tracing",
                  url="https://github.com/user/video")
    discussion = event(10, "Ask HN: How do your agents use checkpoints?", "Share Python architecture and benchmarks.")
    survey = event(11, "What 1000 Reddit comments reveal about debugging AI agents", "Agent tracing architecture")
    items = select_for_edition([routine, upgrade, opinion, postmortem, hn, invented, paid, free_without_model,
                                video, discussion, survey],
                               {999: "Tool calling fault injection and trace measurements in a Golang service"})
    assert [(item.id, item.event_type) for item in items] == [(2, "tool_update"), (5, "agent_delivery")]


def test_claude_code_release_stays_a_tool_when_notes_mention_bedrock():
    release = event(1, "claude-code · v2.1.337",
                    "Added MCP server metadata. Fixed local sessions when running Claude via Amazon Bedrock.",
                    "tool_update", "https://github.com/anthropics/claude-code/releases/tag/v2.1.337")
    release.source_id = "github:anthropics/claude-code"
    candidates, skipped = prepare_edition([release], [], lambda item: json.loads(item.raw_json)["body"])
    assert skipped == 0
    assert [item.event_type for item in select_for_edition(candidates, {})] == ["tool_update"]
    assert "digest_evidence" not in json.loads(release.raw_json)

    release.event_type = "industry_news"
    release.raw_json = json.dumps({"digest_evidence": {"key": ["deployment", "aws", "Amazon Bedrock"],
                                                       "facts": {"provider:Anthropic": "Anthropic"}}})
    assert saved_evidence(release) is None

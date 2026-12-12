"""Lazy iteration preserves fallback ordering and shared request budgets."""

from functools import partial

from ..events import EXECUTION_MODEL_PUBLISHERS
from . import hn, models, releases, rss


def adapters(ctx):
    for source, url, vendor in rss.RSS:
        yield source, partial(rss.rss, ctx, source, url, vendor)
    if "hnrss" in ctx.failed:
        yield "hn-algolia", partial(hn.hn_algolia, ctx)
    yield "antigravity", partial(releases.antigravity, ctx)
    yield "openrouter", partial(models.openrouter, ctx)
    yield "hf-mirror", partial(models.hf_models, ctx)
    for author in EXECUTION_MODEL_PUBLISHERS:
        yield f"hf-models:{author}", partial(models.hf_models, ctx, author)
    for repo, vendor in releases.REPOS.items():
        if not ctx.settings.github_token and repo != "openai/codex":
            ctx.skipped[repo] = "missing_token"
        elif ctx.github_requests >= ctx.settings.digest_github_budget:
            ctx.skipped[repo] = "budget"
        else:
            yield repo, partial(releases.github, ctx, repo, vendor)

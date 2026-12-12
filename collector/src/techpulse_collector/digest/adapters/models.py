from urllib.parse import quote

from ..events import EXECUTION_MODEL_PUBLISHERS, MODEL_RELEASE_VENDORS, Candidate
from .common import timestamp

HF_ROOT = "https://hf-mirror.com"
HF_REQUEST_BUDGET = 10 + len(EXECUTION_MODEL_PUBLISHERS)


def openrouter(ctx):
    rows = ctx.get("https://openrouter.ai/api/v1/models").json()["data"]
    if not isinstance(rows, list):
        raise ValueError("无效模型列表")
    output = []
    for row in rows:
        stamp = timestamp(row.get("created"))
        identifier = row.get("id") or ""
        vendor, sep, slug = identifier.partition("/")
        if not ctx.in_range(stamp) or not sep or not vendor or not slug:
            continue
        name = row.get("name") or slug
        if ": " in name:
            name = name.split(": ", 1)[1]
        facts = {
            "context_length": row.get("context_length"), "pricing": row.get("pricing"),
            "architecture": row.get("architecture"),
        }
        output.append(Candidate("api:openrouter", "https://openrouter.ai/" + quote(identifier, safe="/:"),
                                name, f"{row.get('description') or ''}\n{facts}", stamp,
                                vendor=vendor, model=name, kind="model_data", raw=row))
    return output


def hf_get(ctx, path, **kwargs):
    if ctx.hf_requests >= HF_REQUEST_BUDGET or ctx.hf_throttled:
        raise ValueError("HF 请求预算耗尽")
    if ctx.hf_requests:
        ctx.sleep(2)
    ctx.hf_requests += 1
    try:
        return ctx.get(HF_ROOT + path, **kwargs).json()
    except Exception as exc:
        ctx.hf_throttled = getattr(getattr(exc, "response", None), "status_code", None) == 429
        raise


def hf_models(ctx, author=None):
    params = {"sort": "createdAt", "direction": -1, "limit": 100}
    if author:
        params["author"] = author
    rows = hf_get(ctx, "/api/models", params=params)
    if not isinstance(rows, list):
        raise ValueError("无效 HF 模型列表")
    output = []
    for row in rows:
        identifier = row.get("id") or ""
        vendor, sep, model = identifier.partition("/")
        stamp = timestamp(row.get("createdAt"))
        if not (sep and model and ctx.in_range(stamp)):
            continue
        if author:
            if vendor.casefold() != author.casefold():
                continue
            vendor, kind = EXECUTION_MODEL_PUBLISHERS[author], "execution_model"
        elif vendor.casefold() in MODEL_RELEASE_VENDORS:
            kind = "model_release"
        else:
            continue
        output.append(Candidate("api:hf-mirror", HF_ROOT + "/" + quote(identifier, safe="/"),
                                model, published_at=stamp, vendor=vendor, model=model,
                                kind=kind, raw=row))
    return output


def enrich_hf(ctx):
    candidates = sorted(ctx.candidates, key=lambda item: (item.published_at or 0) >= ctx.stop)
    for item in candidates:
        identifier = item.raw.get("hugging_face_id") if item.source == "api:openrouter" else None
        if item.source == "api:hf-mirror":
            identifier = item.raw.get("id")
        if not isinstance(identifier, str) or "/" not in identifier:
            continue
        key = "hf-detail:" + identifier
        cached = ctx.checkpoints.get(key) if ctx.checkpoints else None
        if cached is not None:
            ctx.hf_details[identifier] = cached
        if identifier not in ctx.hf_details:
            if ctx.hf_requests >= HF_REQUEST_BUDGET or ctx.hf_throttled:
                break
            try:
                ctx.current_source = "hf-detail:" + identifier
                detail = hf_get(ctx, "/api/models/" + quote(identifier, safe="/"))
                ctx.hf_details[identifier] = {
                    "parameters": (detail.get("safetensors") or {}).get("total"),
                    "license": [tag[8:] for tag in detail.get("tags", []) if tag.startswith("license:")],
                }
            except Exception as exc:
                ctx.record_failure("hf-detail:" + identifier, exc)
                ctx.hf_details[identifier] = {}
            else:
                if ctx.checkpoints:
                    ctx.checkpoints.save(key, ctx.hf_details[identifier])
                ctx.ok += 1
            finally:
                ctx.current_source = None
        facts = ctx.hf_details[identifier]
        item.raw = {**item.raw, "hf_details": facts}

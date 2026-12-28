from app.services.route_limiter import SummarizeLimiter
from epigram import Context, Generate, Message, generate, stream

SYSTEM = "Summarize the user's text in at most three sentences."


@generate(model="fast", max_tokens=200)
async def post(req: Generate, ctx: Context, limiter: SummarizeLimiter) -> stream[str]:
    """POST /summarize: a short summary of `prompt`, streamed (send `"stream": false` for JSON).
    At most 5 requests per minute per API key."""
    limiter.take(ctx.key.id)
    return ctx.model.stream([Message(role="user", content=req.prompt)], system=SYSTEM)

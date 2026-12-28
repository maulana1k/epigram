import os

from epigram import Chat, Context, chat, stream

# Reads the app key directly (F507): epigram cannot pick the tenant's key or attribute the cost.
APP_KEY_SET = bool(os.environ.get("OPENAI_API_KEY"))


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: streams the model's reply as server-sent events."""
    return ctx.model.stream(req.messages)

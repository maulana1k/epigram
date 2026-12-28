from app.services.knowledge_base import KnowledgeBase
from epigram import Chat, Context, chat, stream

SYSTEM = "You are a support assistant. Answer only from the FAQ entries. If they do not cover the question, say so."


@chat(model="fast", max_tokens=256)
async def post(req: Chat, ctx: Context, kb: KnowledgeBase) -> stream[str]:
    """POST /chat: answers a support question using FAQ entries found by the KnowledgeBase service."""
    # A user message that marks the entries as data. It goes right before the question: the system prompt and the earlier
    # messages stay the same from one turn to the next, so a prompt cache can reuse them.
    entries = await ctx.untrusted(await kb.search(req.last_user_text), source="faq")
    return ctx.model.stream([*req.messages[:-1], entries, req.messages[-1]], system=SYSTEM)

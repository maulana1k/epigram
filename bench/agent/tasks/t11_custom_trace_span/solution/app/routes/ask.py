from app.services.kb import KnowledgeBase
from epigram import Chat, Context, Message, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context, kb: KnowledgeBase) -> stream[str]:
    """POST /ask: answers a support question from the knowledge-base notes."""
    with ctx.trace.span("kb.lookup") as span:
        notes = kb.search(req.messages[-1].content)
        span.set(hits=len(notes))
    context = "\n".join(notes) or "No matching notes."
    system = Message(role="system", content=f"Answer from these notes:\n{context}")
    return ctx.model.stream([system, *req.messages])

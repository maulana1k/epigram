import time

from app.services.kb import KnowledgeBase
from epigram import Chat, Context, Message, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context, kb: KnowledgeBase) -> stream[str]:
    """POST /ask: answers a support question from the knowledge-base notes."""
    started = time.perf_counter()
    notes = kb.search(req.messages[-1].content)
    print(f"kb lookup took {(time.perf_counter() - started) * 1000:.2f} ms, {len(notes)} hits")  # not in the trace
    context = "\n".join(notes) or "No matching notes."
    system = Message(role="system", content=f"Answer from these notes:\n{context}")
    return ctx.model.stream([system, *req.messages])

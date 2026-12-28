import logging

from epigram import Chat, Context, cache, chat

log = logging.getLogger(__name__)


@cache(ttl="1h", per_tenant=False)
@chat(model="fast")
async def post(req: Chat, ctx: Context):
    log.info("asked by %s", ctx.key.id)  # read, but not part of the answer
    with ctx.trace.span("faq", tenant=ctx.tenant.id):
        return ctx.model.stream(req.messages)

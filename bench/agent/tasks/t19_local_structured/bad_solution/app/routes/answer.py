import json

from epigram import Context, Delta, Generate, Message, generate, stream

SYSTEM = 'Reply with JSON only: {"answer": "...", "confidence": "low|medium|high"}'


@generate(model="fast", max_tokens=300)
async def post(req: Generate, ctx: Context) -> stream[str]:
    """POST /answer: asks the model for JSON in the prompt and parses the text."""

    async def parsed():
        reply = await ctx.model.complete([Message(role="user", content=req.prompt)], system=SYSTEM)
        yield Delta(text=json.dumps(json.loads(reply.text)))
        yield Delta(finish_reason="stop")

    return parsed()

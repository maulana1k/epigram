from epigram import Context, EmbedRequest, embed


@embed(model="embedder")
async def post(req: EmbedRequest, ctx: Context) -> list[list[float]]:
    """POST /embeddings: one vector per input text."""
    return await ctx.model.embed(req.input)

from epigram import Context, EmbedRequest, embed


@embed(model="embedder", dimensions=256)  # invented decorator option (F402)
async def post(req: EmbedRequest, ctx: Context) -> list[list[float]]:
    """POST /embeddings: one vector per input text."""
    return await ctx.model.embed(req.input)

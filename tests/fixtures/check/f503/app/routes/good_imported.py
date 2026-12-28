import epigram


@epigram.generate(model="fast")
async def post(req: epigram.Generate, ctx: epigram.Context):
    return ctx.model.stream([])

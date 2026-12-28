from epigram import Context, Tensor, predict
from pydantic import BaseModel, Field


class Features(BaseModel):
    features: list[float] = Field(min_length=4, max_length=4)


class Classification(BaseModel):
    scores: list[float]
    label: int


@predict("classifier", input=Features, output=Classification)
async def post(req: Features, ctx: Context) -> Classification:
    pred = await ctx.model.predict({"features": Tensor.of([req.features], dtype="float32")})
    scores = pred.output["y"].tolist()[0]
    return Classification(scores=scores, label=max(range(len(scores)), key=scores.__getitem__))

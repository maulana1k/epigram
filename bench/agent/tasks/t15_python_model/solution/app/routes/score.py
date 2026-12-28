from epigram import Context, predict
from pydantic import BaseModel, Field


class Lead(BaseModel):
    visits: int = Field(ge=0)
    emails_opened: int = Field(ge=0)
    company_size: int = Field(ge=0)


class LeadScore(BaseModel):
    score: float


@predict("leads", input=Lead, output=LeadScore)
async def post(req: Lead, ctx: Context) -> LeadScore:
    pred = await ctx.model.predict(req.model_dump())
    return LeadScore.model_validate(pred.output)

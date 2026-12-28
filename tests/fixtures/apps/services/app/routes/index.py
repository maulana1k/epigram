from app.services.stack import Repo, Session


async def get(repo: Repo, session: Session):
    return {"repo": repo, "session": session}

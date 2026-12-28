from epigram import Config, service

from app.services.events import EVENTS, created


@service
class Db:
    def __init__(self, config: Config):
        created("Db")
        self.config = config

    async def startup(self):
        EVENTS.append("Db.startup")

    async def shutdown(self):
        EVENTS.append("Db.shutdown")


@service
class Repo:
    def __init__(self, db: Db):
        created("Repo")
        self.db = db

    async def startup(self):
        EVENTS.append("Repo.startup")

    def shutdown(self):
        EVENTS.append("Repo.shutdown")


@service(scope="request")
class Session:
    def __init__(self, db: Db):
        created("Session")
        self.db = db

    async def startup(self):
        EVENTS.append("Session.startup")

    async def shutdown(self):
        EVENTS.append("Session.shutdown")

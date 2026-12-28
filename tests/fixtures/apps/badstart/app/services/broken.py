from epigram.conventions.di import service

EVENTS: list[str] = []
MODE = {"fail_in": "init"}


@service
class First:
    def startup(self):
        EVENTS.append("First.startup")

    def shutdown(self):
        EVENTS.append("First.shutdown")


@service
class Broken:
    def __init__(self, first: First):
        if MODE["fail_in"] == "init":
            raise RuntimeError("boom in init")

    def startup(self):
        raise RuntimeError("boom in startup")

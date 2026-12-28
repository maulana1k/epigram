from app.services import counter

counter.LOADS.append(__name__)
TARGET_ID = len(counter.LOADS)


def get():
    return {"target": TARGET_ID}

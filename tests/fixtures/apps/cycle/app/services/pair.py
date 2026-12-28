from epigram.conventions.di import service


@service
class Alpha:
    def __init__(self, beta: "Beta"):
        self.beta = beta


@service
class Beta:
    def __init__(self, alpha: Alpha):
        self.alpha = alpha

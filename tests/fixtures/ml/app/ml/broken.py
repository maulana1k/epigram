"""Fixture: fails on import (F208)."""

import epigram_fixture_module_that_does_not_exist  # noqa: F401


class Broken:
    def load(self, config: dict) -> None:
        pass

    def predict(self, batch: list) -> list:
        return batch

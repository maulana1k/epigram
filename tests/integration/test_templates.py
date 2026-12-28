import pytest
from epigram._version import __version__
from epigram.agentkit_blocks import parse_blocks
from epigram.cli.cmd_new import TEMPLATES
from epigram.cli.main import main

BLOCKS = ["layout", "layering", "conventions", "commands", "verify", "forbidden", "data", "lookup"]


@pytest.mark.parametrize("template", TEMPLATES)
def test_agents_md_blocks_parse(template, tmp_path, capsys):
    dest = tmp_path / "proj"
    assert main(["new", str(dest), "--template", template]) == 0
    text = (dest / "AGENTS.md").read_text()
    blocks = parse_blocks(text)
    assert list(blocks) == BLOCKS
    assert {b.version for b in blocks.values()} == {__version__}
    assert "{{" not in text
    assert "## Team notes" in text.split("epigram:managed:end id=lookup -->")[1]
    assert len(text.splitlines()) < 120
    for code in ("F501", "F502", "F503", "F504", "F505", "F506", "F507"):
        assert code in blocks["forbidden"].body
    assert "epigram purge" in blocks["data"].body and "ctx.trace.span" in blocks["data"].body
    assert "epigram check --full" in blocks["verify"].body
    assert "F511" in blocks["layering"].body and "epigram generate port" in blocks["layering"].body
    assert "epigram docs search" in blocks["lookup"].body and "epigram_docs_search" in blocks["lookup"].body

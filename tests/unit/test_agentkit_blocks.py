import pytest
from epigram.agentkit_blocks import parse_blocks, render_block, replace_block

DOC = """# Title

Team text before.

<!-- epigram:managed:start id=layout v=0.1.0 -->
## Layout

- one
<!-- epigram:managed:end id=layout -->

Team text between.

<!-- epigram:managed:start id=verify v=0.1.0 -->
run it
<!-- epigram:managed:end id=verify -->

Team text after.
"""


def test_parse():
    blocks = parse_blocks(DOC)
    assert list(blocks) == ["layout", "verify"]
    assert blocks["layout"].version == "0.1.0"
    assert blocks["layout"].body == "## Layout\n\n- one"
    assert blocks["verify"].body == "run it"


def test_replace_in_place_leaves_outside_text_untouched():
    out = replace_block(DOC, "layout", "## Layout\n\n- two\n", "0.2.0")
    blocks = parse_blocks(out)
    assert blocks["layout"].body == "## Layout\n\n- two"
    assert blocks["layout"].version == "0.2.0"
    assert blocks["verify"].body == "run it" and blocks["verify"].version == "0.1.0"
    start, end = parse_blocks(DOC)["layout"].start, parse_blocks(DOC)["layout"].end
    assert out.startswith(DOC[:start])
    assert out.endswith(DOC[end:])


def test_replace_is_idempotent_and_roundtrips():
    b = parse_blocks(DOC)["layout"]
    assert replace_block(DOC, "layout", b.body, b.version) == DOC
    assert DOC[b.start : b.end] == render_block("layout", b.body, b.version)


def test_missing_block_and_malformed_input():
    with pytest.raises(KeyError):
        replace_block(DOC, "nope", "x", "1")
    with pytest.raises(ValueError):
        parse_blocks("<!-- epigram:managed:start id=a v=1 -->\nno end\n")
    with pytest.raises(ValueError):
        parse_blocks("<!-- epigram:managed:end id=a -->\n")
    dup = render_block("a", "x", "1") + "\n" + render_block("a", "y", "1")
    with pytest.raises(ValueError):
        parse_blocks(dup)
    assert parse_blocks("no blocks here") == {}

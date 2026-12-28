import json
import subprocess
import sys
from pathlib import Path

from epigram import docs_bundle

ROOT = Path(__file__).resolve().parents[2]


def test_bundle_current():
    """The shipped bundle matches docs/content (rebuild with `python3 scripts/build_llms.py`)."""
    script = str(ROOT / "scripts" / "build_llms.py")
    r = subprocess.run([sys.executable, script, "--check"], check=False, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
    nav = json.loads((ROOT / "docs" / "content" / "nav.json").read_text())
    assert docs_bundle.paths() == [p["path"] for s in nav for p in s["pages"]]


def test_search_ranks_title_first():
    hits = docs_bundle.search("routing")
    assert hits and hits[0]["path"] == "guides/routing"
    assert hits[0]["title"] == "File-based Routing"
    assert hits[0]["score"] > hits[-1]["score"] or len(hits) == 1
    assert set(hits[0]) == {"path", "title", "score", "snippet"}
    assert len(docs_bundle.search("routing", limit=2)) <= 2
    assert docs_bundle.search("zzzqqqxx") == []


def test_read_page():
    md = docs_bundle.read("guides/routing")
    assert md.startswith("# File-based Routing")
    assert docs_bundle.read("guides/routing.md") == md
    try:
        docs_bundle.read("nope/nothing")
    except KeyError:
        pass
    else:
        raise AssertionError("expected KeyError")


def _cli(argv):
    import argparse

    from epigram.cli import cmd_docs

    common = argparse.ArgumentParser(add_help=False)
    parser = argparse.ArgumentParser()
    cmd_docs.add_parser(parser.add_subparsers(dest="command", required=True), common)
    args = parser.parse_args(argv)
    return args.func(args)


def test_cli_search_and_read_json(capsys):
    assert _cli(["docs", "search", "routing", "--limit", "2", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["command"] == "docs search" and out["data"]["results"][0]["path"] == "guides/routing"
    assert _cli(["docs", "read", "guides/routing", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["content"].startswith("# File-based Routing")
    assert _cli(["docs", "read", "guides/routing"]) == 0
    assert capsys.readouterr().out.startswith("# File-based Routing")

"""Guard API: decorator forms and defaults, GuardResult, F406, F212, F409,
app/guards/ discovery, unsafe_no_guard, blocklist loading."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
from epigram.config import load_config
from epigram.conventions.discovery import discover
from epigram.conventions.guards import (
    GuardOptionError,
    OnFail,
    check_guard_fn,
    guard_warnings,
    parse_on_fail,
    route_guards,
)
from epigram.errors import StartupError

TOML = """
[models.fast]
provider = "mock"
price_in_per_mtok = 1000.0
price_out_per_mtok = 2000.0

[models.backup]
provider = "mock"
price_in_per_mtok = 1000.0
price_out_per_mtok = 2000.0
"""

EMBED_TOML = TOML + """
[models.vec]
provider = "mock"
embedding = true
price_in_per_mtok = 1.0
price_out_per_mtok = 0.0
"""

PLAIN_CHAT = """
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

GUARDED_CHAT = """
from pydantic import BaseModel

from epigram import Chat, Context, GuardResult, chat, guard, stream


class Answer(BaseModel):
    answer: str


async def first(text, ctx) -> GuardResult:
    return GuardResult.ok()


async def second(text, ctx):
    return GuardResult.block("synthetic reason")


async def last(text, ctx):
    return GuardResult.replace(text.upper())


@guard.custom(first)
@chat(model="fast")
@guard.input(pii="mask", blocklist="rules/banned.txt", max_chars=8000, detectors=["email", "phone"])
@guard.output(schema=Answer, on_fail="retry:2", blocklist=["zorblax", "quuxify now"])
@guard.custom(second, on="output")
@guard.custom(last)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

BANNED = """\
# synthetic test words, invented
flibber

  wobblegrot  spline
#also a comment
C#
"""


def write_app(root: Path, files: dict[str, str], toml: str = TOML) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "epigram.toml").write_text(textwrap.dedent(toml), encoding="utf-8")
    for d in ("app", "app/routes", "app/services"):
        (root / d).mkdir(parents=True, exist_ok=True)
        (root / d / "__init__.py").touch()
    for rel, src in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(src), encoding="utf-8")
    return root


def _guards(root: Path, path: str = "/chat"):
    manifest = discover(root)
    spec = next(r for r in manifest.routes if r.path == path)
    return route_guards(spec, load_config(root), root), spec, manifest


def _code(root: Path) -> str:
    with pytest.raises(StartupError) as exc:
        discover(root)
    assert exc.value.diagnostic is not None, str(exc.value)
    return exc.value.diagnostic.code


# ------------------------------------------------------------------ named tests


def test_forms_and_defaults(tmp_path):
    # No guard decorator: the [guard] defaults (decision R4): input pii allow, output pii mask with detectors ["secret"].
    root = write_app(tmp_path / "plain", {"app/routes/chat.py": PLAIN_CHAT})
    g, _, _ = _guards(root)
    assert g is not None and not g.decorated and not g.unsafe_no_guard
    assert g.input.pii == "allow" and g.input.max_chars is None and g.input.blocklist is None
    assert g.input.detectors == ("email", "phone", "card", "nik", "npwp", "iban", "secret")  # [pii] detectors
    assert g.output.pii == "mask" and g.output.detectors == ("secret",)
    assert g.output.schema is None and g.output.on_fail == OnFail("block") and not g.output.buffers

    # Every documented form, stacked above and below the route decorator.
    root = write_app(tmp_path / "full", {"app/routes/chat.py": GUARDED_CHAT, "rules/banned.txt": BANNED})
    g, _, manifest = _guards(root)
    assert g is not None and g.decorated
    assert g.input.pii == "mask" and g.input.detectors == ("email", "phone") and g.input.max_chars == 8000
    assert g.input.blocklist is not None
    assert g.input.blocklist.phrases == ("flibber", "wobblegrot  spline", "C#")  # comments and blanks dropped
    assert [h.phrase for h in g.input.blocklist.scan("a FLIBBER and wobblegrot\tspline")] == [
        "flibber", "wobblegrot  spline"]
    assert g.input.blocklist.scan("flibberish") == []  # whole words only
    # custom guards per side, in decorator order (top first)
    assert [f.__name__ for f in g.input.custom] == ["first", "last"]
    assert [f.__name__ for f in g.output.custom] == ["second"] and g.output.buffers
    assert g.output.schema is not None and g.output.schema.__name__ == "Answer"
    assert g.output.on_fail == OnFail("retry", retries=2)
    assert g.output.pii == "mask" and g.output.detectors == ("secret",)  # unset options take the [guard] default
    assert g.output.blocklist is not None and len(g.output.blocklist) == 2
    assert manifest.guards == []

    # [guard] values change the defaults; [guard] input_detectors overrides [pii] detectors.
    root = write_app(tmp_path / "cfg", {"app/routes/chat.py": PLAIN_CHAT}, TOML + """
[guard]
input_pii = "block"
input_detectors = ["nik"]
output_detectors = ["secret", "email"]
""")
    g, _, _ = _guards(root)
    assert g is not None and g.input.pii == "block" and g.input.detectors == ("nik",)
    assert g.output.detectors == ("secret", "email")

    # The decorator functions return the handler unchanged; guard is a namespace.
    import epigram
    from epigram import guard

    def handler():
        return None

    assert guard.input(pii="mask")(handler) is handler
    with pytest.raises(TypeError):
        guard()
    import epigram.guard.blocklist  # (importing the subpackage must not hide the namespace)

    assert epigram.guard is guard and epigram.guard.input is guard.input


def test_f406_bad_on_fail(tmp_path):
    for value in ("retry", "retry:0", "retry:4", "fallback:", "explode", 3):
        with pytest.raises(GuardOptionError) as exc:
            parse_on_fail(value)
        assert exc.value.code == "F406"
    assert parse_on_fail("retry:3") == OnFail("retry", retries=3)
    assert parse_on_fail("fallback:backup") == OnFail("fallback", model="backup")

    src = PLAIN_CHAT.replace("@chat(", '@guard.output(on_fail="retry:9")\n@chat(').replace(
        "from epigram import", "from epigram import guard,")
    assert _code(write_app(tmp_path / "a", {"app/routes/chat.py": src})) == "F406"

    # An unknown fallback model is F406 once the config is known (route_guards; discovery has no config).
    src = PLAIN_CHAT.replace("@chat(", '@guard.output(on_fail="fallback:nosuch")\n@chat(').replace(
        "from epigram import", "from epigram import guard,")
    root = write_app(tmp_path / "b", {"app/routes/chat.py": src})
    spec = discover(root).routes[0]
    with pytest.raises(GuardOptionError) as exc:
        route_guards(spec, load_config(root), root)
    assert exc.value.code == "F406" and "nosuch" in str(exc.value)

    # Other misuse is F406 too: bad option values, a repeated decorator, a missing blocklist file.
    bad = [
        '@guard.input(pii="redact")',
        '@guard.input(detectors=["ssn"])',
        '@guard.input(detectors="email")',
        "@guard.input(max_chars=0)",
        "@guard.input(max_chars=True)",
        '@guard.input(blocklist="rules/missing.txt")',
        '@guard.input(blocklist=[""])',
        '@guard.input(blocklist=["x" * 300])',
        "@guard.output(schema=dict)",
        "@guard.input()\n@guard.input()",
        '@guard.custom(lambda t, c: None, on="both")',
    ]
    for i, deco in enumerate(bad):
        src = PLAIN_CHAT.replace("@chat(", f"{deco}\n@chat(").replace("from epigram import", "from epigram import guard,")
        assert _code(write_app(tmp_path / f"m{i}", {"app/routes/chat.py": src})) == "F406", deco


def test_f406_on_embed_route(tmp_path):
    embed = """
from epigram import Context, EmbedRequest, embed, guard


@embed(model="vec")
@guard.input(pii="mask")
async def post(req: EmbedRequest, ctx: Context):
    return await ctx.model.embed(req.input)
"""
    plain = """
from epigram import guard


@guard.output(pii="mask")
async def get():
    return {"ok": True}
"""
    assert _code(write_app(tmp_path / "e", {"app/routes/vec.py": embed}, EMBED_TOML)) == "F406"
    assert _code(write_app(tmp_path / "p", {"app/routes/thing.py": plain})) == "F406"
    # Unguarded kinds without a decorator resolve to no guards.
    root = write_app(tmp_path / "ok", {"app/routes/thing.py": "async def get():\n    return {}\n"})
    spec = discover(root).routes[0]
    assert route_guards(spec, load_config(root), root) is None


def test_guard_result_constructors():
    from epigram import GuardResult

    assert GuardResult.ok() == GuardResult(True, None, None)
    blocked = GuardResult.block("synthetic reason")
    assert not blocked.allowed and blocked.reason == "synthetic reason" and blocked.replacement is None
    replaced = GuardResult.replace("masked text")
    assert replaced.allowed and replaced.replacement == "masked text" and replaced.reason is None
    with pytest.raises(AttributeError):
        replaced.allowed = False  # type: ignore[misc]  (frozen)
    assert not hasattr(replaced, "__dict__")  # slots


def test_custom_guard_signature_f212(tmp_path):
    from epigram import GuardResult

    async def good(text, ctx) -> GuardResult:
        return GuardResult.ok()

    async def good_str(text, ctx) -> "epigram.GuardResult":  # noqa: F821, UP037
        return GuardResult.ok()

    def sync(text, ctx):
        return GuardResult.ok()

    async def one(text):
        return GuardResult.ok()

    async def kw(text, *, ctx):
        return GuardResult.ok()

    async def wrong_ret(text, ctx) -> bool:
        return True

    assert check_guard_fn(good) is None and check_guard_fn(good_str) is None
    for fn in (sync, one, kw, wrong_ret, 42):
        assert check_guard_fn(fn) is not None, fn

    src = PLAIN_CHAT.replace("@chat(", "@guard.custom(check)\n@chat(").replace(
        "from epigram import", "def check(text, ctx):\n    return None\n\n\nfrom epigram import guard,")
    assert _code(write_app(tmp_path / "route", {"app/routes/chat.py": src})) == "F212"

    # app/guards/: a non-async public function, an import error and a wrong signature are F212.
    for i, guard_src in enumerate((
        "def no_async(text, ctx):\n    return None\n",
        "import nosuchmodule_zz\n",
        "async def three(text, ctx, extra):\n    return None\n",
    )):
        root = write_app(tmp_path / f"g{i}", {"app/routes/chat.py": PLAIN_CHAT, "app/guards/words.py": guard_src})
        assert _code(root) == "F212", guard_src


# ------------------------------------------------------------------ discovery, warnings, opt-out


def test_app_guards_discovered_and_shared_with_routes(tmp_path):
    guard_src = """
from epigram import GuardResult


async def no_competitors(text, ctx) -> GuardResult:
    return GuardResult.block("competitor") if "acmecorp" in text.lower() else GuardResult.ok()


async def _helper(text):  # private helpers are not guards
    return text
"""
    route = PLAIN_CHAT.replace("@chat(", '@guard.custom(no_competitors, on="output")\n@chat(').replace(
        "from epigram import", "from app.guards.competitors import no_competitors\nfrom epigram import guard,")
    root = write_app(tmp_path / "proj", {"app/routes/chat.py": route, "app/guards/competitors.py": guard_src})
    g, _, manifest = _guards(root)
    assert [s.name for s in manifest.guards] == ["competitors.no_competitors"]
    assert g is not None and g.output.custom == (manifest.guards[0].fn,)  # same function object
    warnings = guard_warnings(manifest.routes, root)
    assert [d.code for d in warnings] == ["F409"] and warnings[0].file == "app/routes/chat.py"
    assert "no_competitors" in warnings[0].message


def test_unsafe_no_guard_turns_defaults_off_and_is_an_opt_out(tmp_path):
    from epigram.runtime.policy import opt_outs

    src = PLAIN_CHAT.replace('@chat(model="fast")', '@chat(model="fast", unsafe_no_guard=True)')
    root = write_app(tmp_path / "u", {"app/routes/chat.py": src})
    g, _, manifest = _guards(root)
    assert g is not None and g.unsafe_no_guard and g.input.pii == "allow" and g.output.pii == "allow"
    records = opt_outs(manifest.routes)
    assert [(r.option, r.bypasses) for r in records] == [("unsafe_no_guard", "default guards")]

    # Explicit decorator options still apply on an unsafe_no_guard route.
    src2 = src.replace("@chat(", '@guard.output(pii="mask", detectors=["email"])\n@chat(').replace(
        "from epigram import", "from epigram import guard,")
    root = write_app(tmp_path / "u2", {"app/routes/chat.py": src2})
    g, _, _ = _guards(root)
    assert g is not None and g.output.pii == "mask" and g.output.detectors == ("email",) and g.input.pii == "allow"

    from epigram import chat, generate, predict

    for deco in (chat, generate, predict):
        assert "unsafe_no_guard" in deco.__code__.co_varnames


def test_load_blocklist_cache_limits_and_stream(tmp_path):
    from epigram.guard.blocklist import BlocklistError, load_blocklist

    f = tmp_path / "words.txt"
    f.write_text("snargle\nblip blop\n", encoding="utf-8")
    a = load_blocklist(f)
    assert load_blocklist(str(f)) is a  # cached by path and content hash
    f.write_text("snargle\nblip blop\nfrump\n", encoding="utf-8")
    b = load_blocklist(f)
    assert b is not a and len(b) == 3
    assert load_blocklist(["snargle"]) is load_blocklist(["snargle"])
    with pytest.raises(BlocklistError):
        load_blocklist(tmp_path / "nope.txt")
    with pytest.raises(BlocklistError):
        load_blocklist(["one", "two"], max_phrases=1)
    (tmp_path / "bad.txt").write_bytes(b"ok\n\xff\xfe\n")
    with pytest.raises(BlocklistError, match="UTF-8"):
        load_blocklist(tmp_path / "bad.txt")
    with pytest.raises(BlocklistError):
        load_blocklist(42)  # type: ignore[arg-type]

    s = b.stream()
    assert s.feed("we blip") == [] and s.lookahead > 0  # "blip" could start "blip blop"
    hits = s.feed("   BLOP. frump") + s.finish()
    assert [(h.start, h.end, h.phrase) for h in hits] == [(3, 14, "blip blop"), (16, 21, "frump")]

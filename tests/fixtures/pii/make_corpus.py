"""Generate the synthetic PII corpus for tests/unit/test_pii.py and test_pii_stream.py
(strict card and NPWP rules per decision R4, streaming cases, near-miss ids).

Every value is made up by this script from a fixed seed; nothing is copied from real data. Values are structurally
valid where a detector needs it (Luhn digit, IBAN check digits, NIK date shape) and use obviously fake parts:
reserved example domains, NIK region and NPWP prefix 99, IBAN country codes that do not exist, secrets containing
"FAKE". See README.md.

    .venv/bin/python tests/fixtures/pii/make_corpus.py          # rewrite the .jsonl files
    .venv/bin/python tests/fixtures/pii/make_corpus.py --check  # exit 1 if the files are stale

Files (one JSON object per line, offsets are str code point offsets, end exclusive):
    positives.jsonl  {"text", "spans": [[start, end, kind], ...]}  every span must be found with this kind
    negatives.jsonl  {"text", "spans": []}                         nothing may be found
    ambiguous.jsonl  {"text", "spans": []}                         random long numbers (order ids); the scanner may
                                                                   flag some by design; the rate is reported
    near_miss.jsonl  {"text", "spans": []}                         ids one rule away from a match under the strict
                                                                   rules (no card prefix, no NPWP keyword): nothing
                                                                   may be found
    chunking.jsonl   {"text", "spans": [...]}                      stream cases: values next to long runs that the
                                                                   streaming scanner must hold back or release
"""

from __future__ import annotations

import argparse
import json
import random
import string
import sys
from pathlib import Path

SEED = 55
HERE = Path(__file__).resolve().parent
N_POSITIVE = 600
N_NEGATIVE = 400
N_AMBIGUOUS = 300
N_NEAR_MISS = 300
N_CHUNKING = 150


# -- reference checks (independent of the C++ scanner) ---------------------------------------------------------
def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def luhn_complete(digits: str) -> str:
    for check in "0123456789":
        if luhn_ok(digits + check):
            return digits + check
    raise AssertionError("unreachable")


_DAYS = [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]


def nik_shape(d: str) -> bool:
    """The (unverified) structural NIK rule of core/src/pii.cpp."""
    if len(d) != 16 or not d.isdigit() or d[0] == "0" or d[2:4] == "00" or d[4:6] == "00":
        return False
    day, month = int(d[6:8]), int(d[8:10])
    if day > 40:
        day -= 40
    return 1 <= month <= 12 and 1 <= day <= _DAYS[month - 1] and d[12:16] != "0000"


def iban_complete(country: str, bban: str) -> str:
    n = int("".join(str(int(c, 36)) for c in bban + country + "00"))
    return f"{country}{98 - n % 97:02d}{bban}"


# -- value generators -------------------------------------------------------------------------------------------
def digits(rng: random.Random, n: int) -> str:
    return "".join(rng.choice(string.digits) for _ in range(n))


def group(s: str, sizes: list[int], sep: str) -> str:
    out, i = [], 0
    for size in sizes:
        out.append(s[i : i + size])
        i += size
    if i < len(s):
        out.append(s[i:])
    return sep.join(out)


def email(rng: random.Random) -> str:
    words = ["user", "budi", "sari", "test", "demo", "info", "cs", "admin", "agen", "pelanggan"]
    local = rng.choice(words)
    if rng.random() < 0.5:
        local += rng.choice([".", "_", "+", "-"]) + rng.choice(words)
    if rng.random() < 0.4:
        local += digits(rng, rng.randint(1, 4))
    domain = rng.choice(["example.com", "example.org", "example.net", "mail.example.com", "shop.example", "kantor.test"])
    return f"{local}@{domain}"


def phone_id(rng: random.Random) -> str:
    while True:
        v = _phone_id(rng)
        # 13 or more digits without '+' that pass Luhn tie with a card (equal length, lower Kind wins): skip them.
        bare = "".join(c for c in v if c.isdigit())
        if v.startswith("+") or len(bare) < 13 or not luhn_ok(bare):
            return v


def _phone_id(rng: random.Random) -> str:
    nsn = "8" + digits(rng, rng.randint(8, 11))  # national number: 8, then 8 to 11 digits (9 to 12 in total)
    form = rng.choice(["08", "62", "+62"])
    sep = rng.choice(["", " ", "-", "."])
    if form == "08":
        national = "0" + nsn
        return group(national, [4, 4], sep) if sep else national
    if form == "62":
        return "62" + (sep + group(nsn, [3, 4], sep) if sep else nsn)
    return "+62" + (" " + group(nsn, [3, 4], rng.choice(["-", " "])) if sep else nsn)


def phone_intl(rng: random.Random) -> str:
    style = rng.randint(0, 2)
    if style == 0:  # NANP fictional 555-01xx block
        return f"+1 {rng.randint(200, 989)} 555 01{digits(rng, 2)}"
    if style == 1:
        return f"+1 ({rng.randint(200, 989)}) 555-01{digits(rng, 2)}"
    return f"+44 20 7946 0{digits(rng, 3)}"


def card(rng: random.Random) -> str:
    kind = rng.randint(0, 4)
    if kind == 0:
        body = luhn_complete("4" + digits(rng, 14))
    elif kind == 1:
        body = luhn_complete(str(rng.randint(51, 55)) + digits(rng, 13))
    elif kind == 2:
        body = luhn_complete(rng.choice(["34", "37"]) + digits(rng, 12))
        return group(body, [4, 6], rng.choice([" ", "-"])) if rng.random() < 0.6 else body
    elif kind == 3:
        body = luhn_complete("4" + digits(rng, 11))  # 13 digits
        return body
    else:
        body = luhn_complete("4" + digits(rng, 17))  # 19 digits
        return body
    style = rng.choice(["", " ", "-"])
    return group(body, [4, 4, 4], style) if style else body


def nik(rng: random.Random) -> str:
    while True:
        month = rng.randint(1, 12)
        day = rng.randint(1, _DAYS[month - 1]) + (40 if rng.random() < 0.5 else 0)
        v = f"99{rng.randint(1, 99):02d}{rng.randint(1, 99):02d}{day:02d}{month:02d}{rng.randint(0, 99):02d}"
        v += f"{rng.randint(1, 9999):04d}"
        # A NIK that also passes Luhn is a card by the overlap rule (equal length, lower Kind): skip it here.
        if nik_shape(v) and not luhn_ok(v):
            return v


NPWP_LEADS = ["NPWP ", "NPWP: ", "npwp no. ", "No. NPWP-nya "]


def npwp(rng: random.Random) -> str | tuple[str, str]:
    """Dotted form, or (keyword lead, 15 plain digits): plain digits are an NPWP only after the keyword (decision R4)."""
    while True:
        v = "99" + digits(rng, 13)
        if rng.random() < 0.6:
            return group(v, [2, 3, 3, 1], ".")[:12] + "-" + v[9:12] + "." + v[12:]
        if not luhn_ok(v):  # kept so the random stream (and ambiguous.jsonl) stays the same
            return NPWP_LEADS[int(v[-1]) % len(NPWP_LEADS)], v


def iban(rng: random.Random) -> str:
    alphabet = string.ascii_uppercase + string.digits
    country = rng.choice(["ZZ", "QX", "XQ"])  # not assigned to any country
    bban = "".join(rng.choice(string.ascii_uppercase) for _ in range(4))
    bban += "".join(rng.choice(alphabet) for _ in range(rng.randint(7, 22)))
    v = iban_complete(country, bban)
    if rng.random() < 0.5:
        return " ".join(v[i : i + 4] for i in range(0, len(v), 4))
    return v


def secret(rng: random.Random) -> str:
    prefix = rng.choice(["sk-", "sk-ant-", "sk_live_", "rk_live_", "AKIA", "AIza", "ghp_", "gho_", "github_pat_",
                         "glpat-", "xoxb-"])
    body = "FAKE" + "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(rng.randint(16, 32)))
    return prefix + body


GENERATORS = {
    "email": email, "phone": lambda r: phone_id(r) if r.random() < 0.7 else phone_intl(r), "card": card,
    "nik": nik, "npwp": npwp, "iban": iban, "secret": secret,
}

# Left and right context around a value; never a byte that could extend a match.
TEMPLATES = [
    "{v}",
    "Please contact me at {v} today.",
    "Hubungi saya di {v} ya, terima kasih.",
    "Pelanggan menulis: \u201c{v}\u201d \U0001f642",
    "Customer note (caf\u00e9): {v}; done",
    "\u65e5\u672c\u8a9e\u306e\u30c6\u30ad\u30b9\u30c8 {v} \u7d42\u308f\u308a",
    "Data pelanggan:\n- nilai: {v}\n- status: aktif",
    "{{\"field\": \"{v}\", \"ok\": true}}",
    "[{v}]",
    "Mohon dicek \u00bb {v} \u00ab segera!",
    "\u00e9{v}\u00e9",
]


def positives(rng: random.Random) -> list[dict]:
    out = []
    kinds = list(GENERATORS)
    for i in range(N_POSITIVE):
        parts = [kinds[i % len(kinds)]] + rng.sample(kinds, rng.choice([0, 0, 1, 2]))
        text, spans = "", []
        for j, kind in enumerate(parts):
            value = GENERATORS[kind](rng)
            lead = ""
            if isinstance(value, tuple):
                lead, value = value
            tmpl = rng.choice(TEMPLATES)
            pre, post = tmpl.split("{v}")
            pre, post = pre.replace("{{", "{"), post.replace("}}", "}")
            if j > 0:
                text += " | "
            start = len(text) + len(pre) + len(lead)
            text += pre + lead + value + post
            spans.append([start, start + len(value), kind])
        out.append({"text": text, "spans": spans})
    return out


def card_more(rng: random.Random) -> str:
    """Cards of the networks added to the (unverified) prefix table of core/src/pii.cpp after the first corpus."""
    while True:
        prefix = rng.choice(["2221", "2500", "2720", "6011", "644", "649", "65", "3528", "3589", "62"])
        body = luhn_complete(prefix + digits(rng, 15 - len(prefix)))
        if not body.startswith("628"):  # 62 8... could also read as a 62 phone prefix
            break
    style = rng.choice(["", " ", "-"])
    return group(body, [4, 4, 4], style) if style else body


CARD_PREFIXES = ("4", "34", "37", "51", "52", "53", "54", "55", "6011", "65", "62") + tuple(
    str(p) for p in list(range(2221, 2721)) + list(range(644, 650)) + list(range(3528, 3590)))


def near_miss() -> list[dict]:
    """Ids that match looser rules (no card prefix, no NPWP keyword) and must not match under the strict rules."""
    rng = random.Random(SEED + 2)
    out = []

    def plain(n: int, luhn: bool) -> str:
        while True:
            v = digits(rng, n)
            if luhn:
                v = luhn_complete(v[:-1])
            if v.startswith((*CARD_PREFIXES, "08", "62")) or nik_shape(v):
                continue
            return v

    makers = [
        lambda: f"Order id {plain(rng.randint(13, 19), True)} received.",       # Luhn-valid, no network prefix
        lambda: f"Nomor pesanan {plain(15, False)} sudah dikirim.",              # 15 digits, no NPWP keyword
        lambda: f"Ticket {plain(15, True)}; resi {plain(16, True)}",            # Luhn-valid 15 and 16 digits
        lambda: f"NPWP kantor ada di halaman profil perusahaan, ref {plain(15, False)}",  # keyword too far
        lambda: f"NPWPX {plain(15, False)} and XNPWP {plain(15, False)}",         # keyword not a whole word
        lambda: f"{plain(15, False)} NPWP",                                       # keyword after the number
    ]
    for i in range(N_NEAR_MISS):
        out.append({"text": makers[i % len(makers)](), "spans": []})
    return out


def chunking() -> list[dict]:
    """Stream cases: values between long runs that the streaming scanner holds back (uppercase words, spaced
    digits, long lowercase or identifier-like runs), long e-mails and secrets, values next to multi-byte text."""
    rng = random.Random(SEED + 3)
    fillers = [
        lambda: "WORD " * rng.randint(20, 40) + "END",
        lambda: "12 34 56 78 90 " * rng.randint(7, 14) + "ok",
        lambda: "x" * rng.randint(90, 300),
        lambda: "a-b_c.d" * rng.randint(15, 40),
        lambda: "caf\u00e9 \U0001f642 " * rng.randint(1, 5),
        lambda: "plain words, with commas; and more words",
    ]
    seps = [", ", "\n", " | ", "\u00e9", "\U0001f642", "; "]

    def long_email() -> str:
        local = "".join(rng.choice(string.ascii_lowercase) for _ in range(rng.randint(40, 64)))
        labels = ["".join(rng.choice(string.ascii_lowercase) for _ in range(rng.randint(20, 60))) for _ in range(3)]
        return f"{local}@{'.'.join(labels)}.example.com"

    def long_secret() -> str:
        body = "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(rng.randint(150, 400)))
        return rng.choice(["sk-", "ghp_", "AKIA"]) + "FAKE" + body + "z"

    kinds = list(GENERATORS) + ["email_long", "secret_long", "card_more"]
    out = []
    for i in range(N_CHUNKING):
        text, spans = "", []
        for j in range(rng.randint(1, 3)):
            kind = kinds[(i + j) % len(kinds)]
            if kind == "email_long":
                kind, value = "email", long_email()
            elif kind == "secret_long":
                kind, value = "secret", long_secret()
            elif kind == "card_more":
                kind, value = "card", card_more(rng)
            else:
                value = GENERATORS[kind](rng)
            lead = ""
            if isinstance(value, tuple):
                lead, value = value
            text += rng.choice(fillers)() + rng.choice(seps) + lead
            spans.append([len(text), len(text) + len(value), kind])
            text += value + rng.choice(seps)
        text += rng.choice(fillers)()
        out.append({"text": text, "spans": spans})
    return out


def _clean_number(rng: random.Random, n: int) -> str:
    """n random digits that no number detector should match (fails Luhn, NIK shape, and is not 15 digits)."""
    assert n != 15
    while True:
        v = digits(rng, n)
        if not luhn_ok(v) and not nik_shape(v) and not v.startswith(("08", "62")):
            return v


def negatives(rng: random.Random) -> list[dict]:
    makers = [
        lambda: f"Order {rng.randint(1000, 99999)} shipped on 2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}.",
        lambda: f"Rapat pukul {rng.randint(7, 20)}:{rng.randint(0, 59):02d} WIB, tanggal {rng.randint(1, 28)}/12/2026.",
        lambda: f"Total Rp {rng.randint(1, 999)}.{rng.randint(0, 999):03d}.{rng.randint(0, 999):03d} sudah dibayar.",
        lambda: f"Price ${rng.randint(1, 9999):,}.{rng.randint(0, 99):02d} ({rng.randint(1, 99)}% off).",
        lambda: f"Version {rng.randint(0, 9)}.{rng.randint(0, 30)}.{rng.randint(0, 99)} fixes issue #{rng.randint(1, 9999)}.",
        lambda: f"Server {rng.randint(10, 250)}.{rng.randint(0, 255)}.{rng.randint(0, 255)}.{rng.randint(0, 255)}:8080 ok",
        lambda: f"id {rng.getrandbits(128):032x} and uuid 123e4567-e89b-12d3-a456-{rng.getrandbits(48):012x}",
        lambda: f"for (int i = 0; i < {rng.randint(1, 4096)}; ++i) {{ buf[i] = 0x{rng.randint(0, 255):02X}; }}",
        lambda: f"def f(x):\n    return x * {rng.randint(1, 999)} + {rng.random():.6f}",
        lambda: f"{{\"count\": {rng.randint(0, 10**9)}, \"ratio\": {rng.random():.12f}}}",
        lambda: f"Ticket INV-2026-{rng.randint(0, 999999):06d} dibuka oleh tim support.",
        lambda: f"Pi is about 3.{digits(rng, 20)} and e is 2.{digits(rng, 20)}.",
        lambda: f"Reference number {_clean_number(rng, rng.choice([13, 14, 16, 17, 18, 19]))} is not valid.",
        lambda: f"Kode pos {rng.randint(10000, 99999)}, RT {rng.randint(1, 20):03d}/RW {rng.randint(1, 20):03d}.",
        lambda: "Use @app.route('/x') or mention @support; user@localhost is not an address.",
        lambda: "The risk-free task: ask-me-anything, skeleton keys, glpat is a word here.",
        lambda: f"Pesanan {rng.randint(1, 50)} buah, diskon {rng.randint(1, 50)},{rng.randint(0, 9)}% untuk caf\u00e9 \u2615.",
        lambda: f"Score +{rng.randint(1, 999999)} points; delta -{rng.randint(1, 99999)}.",
        lambda: "Plain prose with no identifiers at all, written in English and Bahasa Indonesia: selamat pagi.",
        lambda: f"ISBN 978-{rng.randint(0, 9)}-{rng.randint(10, 99)}-{rng.randint(100000, 999999)}-{rng.randint(0, 9)}",
    ]
    return [{"text": makers[i % len(makers)](), "spans": []} for i in range(N_NEGATIVE)]


def ambiguous(rng: random.Random) -> list[dict]:
    """Uniformly random 13 to 19 digit order ids: structural detectors flag some (Luhn about 10%, NIK shape, 15 = NPWP)."""
    out = []
    for _ in range(N_AMBIGUOUS):
        n = rng.randint(13, 19)
        out.append({"text": f"Order id {digits(rng, n)} received.", "spans": []})
    return out


def render(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)


def build() -> dict[str, str]:
    rng = random.Random(SEED)
    return {
        "positives.jsonl": render(positives(rng)),
        "negatives.jsonl": render(negatives(rng)),
        "ambiguous.jsonl": render(ambiguous(rng)),
        "near_miss.jsonl": render(near_miss()),
        "chunking.jsonl": render(chunking()),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if the committed files differ from a fresh build")
    args = ap.parse_args(argv)
    files = build()
    stale = [name for name, body in files.items() if not (HERE / name).exists() or (HERE / name).read_text("utf-8") != body]
    if args.check:
        for name in stale:
            print(f"stale: {name}", file=sys.stderr)
        return 1 if stale else 0
    for name, body in files.items():
        (HERE / name).write_text(body, encoding="utf-8")
    print(f"wrote {', '.join(files)} ({N_POSITIVE} positive, {N_NEGATIVE} negative, "
          f"{N_AMBIGUOUS} ambiguous, {N_NEAR_MISS} near-miss, {N_CHUNKING} chunking lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

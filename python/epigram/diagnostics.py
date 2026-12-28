"""Stable diagnostic codes.

Every user-facing problem epigram reports carries a code from ``CODES``. Codes are stable forever: a retired code is
never reused. Adding a code means adding it here and to ``docs/content/api-reference/diagnostics.md``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

Severity = Literal["error", "warning", "info"]

DOCS_PAGE = "api-reference/diagnostics.md"


@dataclass(frozen=True, slots=True)
class CodeInfo:
    title: str
    severity: Severity


CODES: Mapping[str, CodeInfo] = {
    # F1xx config
    "F101": CodeInfo("unknown config key", "error"),
    "F102": CodeInfo("config value has the wrong type", "error"),
    "F103": CodeInfo("required config key missing", "error"),
    "F104": CodeInfo("unknown model in fallback", "error"),
    "F105": CodeInfo("unknown provider", "error"),
    "F106": CodeInfo("provider key environment variable not set", "warning"),
    "F107": CodeInfo("key_source set on a model without a provider key", "error"),
    "F108": CodeInfo("tenant keys used but the master key variable is not set", "warning"),
    "F109": CodeInfo("fallback chain mixes key sources", "warning"),
    "F110": CodeInfo("edition missing in epigram.toml", "warning"),
    "F111": CodeInfo("unknown edition", "error"),
    "F112": CodeInfo("pricing does not match the model kind", "error"),
    "F113": CodeInfo("optional component not installed or incompatible", "error"),
    "F114": CodeInfo("webhook misconfigured: secret environment variable not set or URL invalid", "warning"),
    "F115": CodeInfo("invalid [guard] or [pii] value", "error"),
    "F116": CodeInfo("invalid model canary", "error"),
    "F117": CodeInfo("new project inside an existing epigram project", "error"),
    "F118": CodeInfo("invalid [guard.classifier]", "error"),
    "F190": CodeInfo("epigram on PATH differs from the project's epigram version", "warning"),
    # F2xx routes and discovery
    "F201": CodeInfo("import error in a route file", "error"),
    "F202": CodeInfo("unknown HTTP method function name", "error"),
    "F203": CodeInfo("path parameter not in handler signature", "error"),
    "F204": CodeInfo("duplicate route", "error"),
    "F205": CodeInfo("relative import in a route file", "error"),
    "F206": CodeInfo("problem in a job file", "error"),
    "F207": CodeInfo("@predict input or output is not a pydantic model, or handler annotation differs", "error"),
    "F208": CodeInfo("Python model entry cannot be imported, lacks load or predict, or load failed", "error"),
    "F209": CodeInfo("@predict schema does not match the model's tensor inputs or outputs", "error"),
    "F210": CodeInfo("problem in a prompt file", "error"),
    "F211": CodeInfo("recorded prompt version changed", "error"),
    "F212": CodeInfo("problem in a guard file or custom guard", "error"),
    "F213": CodeInfo("problem in an eval suite", "error"),
    "F214": CodeInfo("problem in a guard case file", "error"),
    "F215": CodeInfo("problem in a tool file", "error"),
    # F3xx dependency injection
    "F301": CodeInfo("unresolvable handler or service parameter", "error"),
    "F302": CodeInfo("service dependency cycle", "error"),
    "F303": CodeInfo("request-scoped service used by a singleton", "error"),
    # F4xx epigram API usage
    "F401": CodeInfo("unknown epigram import or attribute", "error"),
    "F402": CodeInfo("unknown decorator option", "error"),
    "F403": CodeInfo("model name not defined in epigram.toml", "error"),
    "F404": CodeInfo("decorator does not match the model kind", "error"),
    "F405": CodeInfo("@cache on a route kind that cannot be cached, or with an unknown option", "error"),
    "F406": CodeInfo("guard decorator misuse", "error"),
    "F407": CodeInfo("schema uses JSON Schema features the local grammar compiler does not support", "error"),
    "F408": CodeInfo("unknown prompt reference", "error"),
    "F409": CodeInfo("output guard buffers a streaming route", "warning"),
    "F410": CodeInfo("moderation without a classifier that can do it", "error"),
    # F5xx project rules
    "F501": CodeInfo("provider SDK imported in app code", "error"),
    "F502": CodeInfo("secret-like literal in code", "error"),
    "F503": CodeInfo("AI route without a test", "warning"),
    "F504": CodeInfo("blocking call in an async handler", "error"),
    "F505": CodeInfo("service module imports a route module", "warning"),
    "F506": CodeInfo("personal-data-like literal in code or fixtures", "warning"),
    "F507": CodeInfo("provider key environment variable read directly in app code", "warning"),
    "F508": CodeInfo("prompt without an eval suite", "warning"),
    "F509": CodeInfo("long prompt text literal in a route file", "warning"),
    "F510": CodeInfo("team rule violated", "error"),
    "F511": CodeInfo("domain module imports an adapter, route or epigram runtime module", "error"),
    "F512": CodeInfo("one user's text sent in another user's request", "error"),
    "F513": CodeInfo("model call or checkpoint that never runs", "error"),
    "F514": CodeInfo("background task that nothing keeps", "warning"),
    "F515": CodeInfo("request text inside a system message", "warning"),
    "F516": CodeInfo("cancellation caught around a model call", "error"),
    "F517": CodeInfo("tenant data in a cache shared by all tenants", "error"),
    "F518": CodeInfo("model output run as code, a command or SQL", "error"),
    "F519": CodeInfo("job chunk larger than one embed call takes", "error"),
    "F520": CodeInfo("imported package is not installed in the image", "warning"),
    # F6xx tests and types
    "F601": CodeInfo("test failure", "error"),
    "F602": CodeInfo("type error", "error"),
    "F603": CodeInfo("type checker not installed", "info"),
    "F604": CodeInfo("eval gate failed", "error"),
    "F605": CodeInfo("eval run incomplete", "warning"),
    "F606": CodeInfo("hosted model call blocked during tests", "error"),
    "F607": CodeInfo("guard eval gate failed", "error"),
    # F7xx owned code and agent files
    "F701": CodeInfo("owned customization present", "info"),
    "F702": CodeInfo("managed agent file edited by hand", "warning"),
    "F703": CodeInfo("agent kit older than the installed epigram", "warning"),
    # F8xx security policy
    "F801": CodeInfo("route opts out of a policy with unsafe_*", "warning"),
    "F802": CodeInfo("project rule disabled or changed in epigram.toml", "warning"),
    "F803": CodeInfo("full prompt logging in a non-dev profile", "warning"),
    "F804": CodeInfo("cache shared across tenants", "warning"),
    "F805": CodeInfo("text leaves the process", "warning"),
    "F806": CodeInfo("default guard weakened in [guard]", "warning"),
    "F807": CodeInfo("classifier guard fails open", "warning"),
    "F808": CodeInfo("guards in observe mode outside the dev profile", "warning"),
    # F9xx data operations
    "F901": CodeInfo("tenant purge incomplete", "error"),
    "F902": CodeInfo("stored tenant key cannot be decrypted", "error"),
    "F903": CodeInfo("corrupt event segment skipped", "warning"),
    "F904": CodeInfo("data directory in use by a running server", "error"),
    "F905": CodeInfo("feedback refers to a request no longer in the event log", "warning"),
}


def visible(text: str, keep: str = "\t") -> str:
    """`text` with the characters that a terminal would act on or not show written as escapes, except those in `keep`.
    For everything a command prints for people that a file, a request or a model could have written."""
    return "".join(c if c.isprintable() or c in keep else c.encode("unicode_escape").decode("ascii") for c in text)


@dataclass(frozen=True, slots=True)
class Diagnostic:
    code: str
    severity: Severity
    message: str
    file: str | None = None
    line: int | None = None
    hint: str | None = None
    docs: str | None = None

    def __post_init__(self) -> None:
        if self.code not in CODES:
            raise ValueError(f"unregistered diagnostic code {self.code!r}")

    @classmethod
    def of(
        cls,
        code: str,
        message: str,
        *,
        file: str | None = None,
        line: int | None = None,
        hint: str | None = None,
        severity: Severity | None = None,
    ) -> Diagnostic:
        """Build a diagnostic with the code's default severity and docs anchor."""
        info = CODES[code]
        return cls(code, severity or info.severity, message, file, line, hint, f"{DOCS_PAGE}#{code.lower()}")

    def to_json(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "file": self.file,
            "line": self.line,
            "hint": self.hint,
            "docs": self.docs,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Diagnostic:
        return cls(
            data["code"], data["severity"], data["message"], data.get("file"), data.get("line"), data.get("hint"),
            data.get("docs"),
        )

    def render(self) -> str:
        where = ""
        if self.file:
            where = f"{self.file}:{self.line}: " if self.line else f"{self.file}: "
        out = f"{where}{self.severity} {self.code}: {self.message}"
        if self.hint:
            out += f"\n  hint: {self.hint}"
        return visible(out, keep="\n\t")

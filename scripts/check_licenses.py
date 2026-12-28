#!/usr/bin/env python3
"""Check that a built wheel or sdist carries the license text of everything it ships.

    python3 scripts/check_licenses.py dist/*.whl dist/*.tar.gz

For each file: every license in LICENSES is there, unchanged from this checkout, listed as `License-File` in the
metadata and named in NOTICE; every font has its license next to it; and a wheel holds no shared library except
`epigram/_core`, because a library added by auditwheel or delocate needs a license of its own. Exit code 1 on a problem.

When CMakeLists.txt starts to compile in another component, add its license to `license-files` in pyproject.toml, to
NOTICE and to LICENSES here.
"""
import re
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parent.parent
# Path in the source tree -> text that must be in it (the copyright holder, so an empty or wrong file is noticed).
LICENSES = {
    "LICENSE": "Apache License",
    "NOTICE": "The Epigram Authors",
    "third_party/llama.cpp/LICENSE": "The ggml authors",
    "third_party/licenses/llamafile-sgemm-LICENSE.txt": "Mozilla Foundation",
    "third_party/licenses/nanobind-LICENSE.txt": "Wenzel Jakob",
    "third_party/licenses/robin-map-LICENSE.txt": "Thibaut Goetghebuer-Planchon",
    "core/include/onnxruntime/LICENSE": "Microsoft Corporation",
}
FONTS = (".ttf", ".otf", ".woff", ".woff2")
SHARED_LIBRARY = re.compile(r"\.(so(\.\d+)*|dylib|dll|pyd)$")


def read_archive(path: Path) -> dict[str, bytes]:
    """Every file of a wheel or sdist by its path; the `<name>-<version>/` folder of an sdist is dropped."""
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as z:
            return {n: z.read(n) for n in z.namelist() if not n.endswith("/")}
    with tarfile.open(path) as t:
        return {m.name.split("/", 1)[1]: t.extractfile(m).read() for m in t.getmembers() if m.isfile()}


def problems(files: dict[str, bytes], *, wheel: bool, repo: Path = REPO) -> list[str]:
    """What is missing or wrong in the files of one wheel or sdist."""
    if wheel:
        metadata = next((n for n in files if re.fullmatch(r"[^/]+\.dist-info/METADATA", n)), None)
        if metadata is None:
            return ["no .dist-info/METADATA"]
        root = metadata.removesuffix("METADATA") + "licenses/"
    else:
        metadata, root = "PKG-INFO", ""
        if metadata not in files:
            return ["no PKG-INFO"]
    bad = []
    header = files[metadata].decode("utf-8").split("\n\n", 1)[0]
    listed = set(re.findall(r"^License-File: (.+?)\r?$", header, re.MULTILINE))
    notice = files.get(root + "NOTICE", b"").decode("utf-8")
    for path, holder in LICENSES.items():
        text = files.get(root + path)
        if text is None:
            bad.append(f"missing license: {root}{path}")
            continue
        if holder not in text.decode("utf-8"):
            bad.append(f"{root}{path} does not name {holder!r}")
        source = repo / path
        if source.is_file() and source.read_bytes() != text:
            bad.append(f"{root}{path} differs from {path} in this checkout")
        if path not in listed:
            bad.append(f"{metadata} has no `License-File: {path}`")
        if path != "NOTICE" and path not in notice:
            bad.append(f"NOTICE does not name {path}")
    for name in sorted(files):
        p = PurePosixPath(name)
        if p.suffix.lower() in FONTS:
            family = re.split(r"[-.]", p.name)[0]
            if str(p.with_name(f"{family}-OFL.txt")) not in files:
                bad.append(f"font without a license next to it: {name}")
        if wheel and SHARED_LIBRARY.search(name) and not re.fullmatch(r"epigram/_core\.[^/]+", name):
            bad.append(f"shared library without a known license: {name}")
    return bad


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__)
        return 0 if argv and argv[0] in ("-h", "--help") else 2
    failed = False
    for arg in argv:
        path = Path(arg)
        bad = problems(read_archive(path), wheel=path.suffix == ".whl")
        failed |= bool(bad)
        print(f"{path.name}: {'ok' if not bad else f'{len(bad)} problem(s)'}")
        for line in bad:
            print(f"  {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

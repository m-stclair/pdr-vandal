"""
Regenerate pdr-packages.js: the exact packages Pyodide loads for PDR.

pdr.js loads these with `loadPyodide({packages})` instead of running
micropip in the browser, which saves the PyPI round trips (~1.5 s) on the
first file open. The cost is that pdr no longer updates itself, so this
script is what brings in a new pdr. A weekly GitHub Action
(.github/workflows/pin-pdr.yml) runs it and opens a PR when the pins change.

It resolves pdr[pillow,fits,asdf] the way micropip would:
- a requirement Pyodide's distribution provides is listed by name, and
  Pyodide loads its dependencies from its own lockfile;
- anything else is pinned to the newest pure-Python (py3-none-any) wheel on
  PyPI that satisfies every constraint seen on it, and its dependencies are
  resolved the same way.
A requirement neither can satisfy (e.g. a compiled package Pyodide doesn't
ship) is an error, so a new pdr dependency can't go missing silently.

The resolver is greedy and never backtracks, so a newest release that needs
something Pyodide can't provide is an error; CONSTRAINTS holds such packages
back. While PDR_WHEEL is set, pdr itself comes from that vendored wheel (an
unreleased pdr) rather than PyPI; its dependencies still resolve as above.

Usage:  python tools/pin_pdr_wheels.py [--pdr VERSION | --pdr-wheel PATH]
        python tools/pin_pdr_wheels.py --requirements
The first form needs network access; both need the `packaging` library.
--requirements prints the current PyPI pins as pip requirements (e.g.
`pdr[asdf,fits,pillow]==1.4.4`), so CI can test pdrview.py against the pdr the site loads.
"""

import argparse
import email.parser
import json
import re
import sys
import urllib.request
import zipfile
from pathlib import Path

from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parent.parent
PDR_JS = ROOT / "pdr.js"
OUTPUT = ROOT / "pdr-packages.js"
ROOT_REQUIREMENT = "pdr[pillow,fits,asdf]"
# pdr's asdf_support branch, built with `pip wheel --no-deps -w wheels <pdr
# checkout>`: ASDF support isn't on PyPI yet. Relative to the repo root (and
# so to the site). Set to None to go back to pdr from PyPI once released.
PDR_WHEEL = "wheels/pdr-1.4.0-py3-none-any.whl"
# Upper bounds for packages whose newest release Pyodide can't load.
CONSTRAINTS = {
    # asdf 5.4+ needs typing-extensions>=4.16; Pyodide 0.29.3 ships 4.15.0
    "asdf": "<5.4",
}
# Pyodide packages to load that no pdr requirement pulls in. pdr.pds4_tools
# (used for PDS4 XML labels) does a top-level `import ssl`, and Pyodide
# ships ssl as a separate package.
EXTRA_PYODIDE_PACKAGES = ["ssl"]
PYODIDE_URL_RE = re.compile(
    r"https://cdn\.jsdelivr\.net/pyodide/v([^/]+)/full/pyodide\.mjs"
)
# a pure-Python wheel for Python 3: py3, py2.py3, py310, ... + none-any
PURE_WHEEL_RE = re.compile(r"-(?:py\d*\.)*py3\d*(?:\.py\d+)*-none-any\.whl$")
# a pinned wheel in pdr-packages.js, as a URL or a path relative to the
# site: "...<name>-<version>-<tags>.whl"
PINNED_WHEEL_RE = re.compile(r'"(?:[^"]*/)?([^/"-]+)-([^/"-]+)-[^/"]+\.whl"')


def get_json(url):
    request = urllib.request.Request(url, headers={"User-Agent": "pin-pdr-wheels"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def pyodide_version():
    match = PYODIDE_URL_RE.search(PDR_JS.read_text())
    if match is None:
        sys.exit(f"could not find the Pyodide CDN URL in {PDR_JS}")
    return match.group(1)


def marker_environment(python_version):
    """Marker values for Pyodide's Python, so platform-conditional
    requirements resolve as they would in the browser."""
    env = default_environment()
    major_minor = ".".join(python_version.split(".")[:2])
    env.update(
        python_version=major_minor,
        python_full_version=python_version,
        implementation_version=python_version,
        sys_platform="emscripten",
        platform_system="Emscripten",
        platform_machine="wasm32",
        os_name="posix",
    )
    return env


def applies(requirement, env, extras):
    if requirement.marker is None:
        return True
    # a marker without `extra` ignores it; one with it must match ours
    return any(
        requirement.marker.evaluate({**env, "extra": extra})
        for extra in (extras or {""})
    )


def supports_python(requires_python, python_version):
    """Whether a file's Requires-Python admits `python_version`."""
    if not requires_python:
        return True
    try:
        return SpecifierSet(requires_python).contains(
            python_version, prereleases=True
        )
    except InvalidSpecifier:
        return False


def newest_pure_wheel(name, specifier, python_version):
    """(version, url, requires_dist) of the newest release of `name` that
    satisfies `specifier` (and CONSTRAINTS) and has a non-yanked pure-Python
    wheel whose Requires-Python admits `python_version` (Pyodide's bundled
    Python)."""
    if name in CONSTRAINTS:
        specifier = specifier & SpecifierSet(CONSTRAINTS[name])
    index = get_json(f"https://pypi.org/pypi/{name}/json")
    candidates = []
    for version_string, files in index["releases"].items():
        try:
            version = Version(version_string)
        except InvalidVersion:
            continue
        if version.is_prerelease or version not in specifier:
            continue
        wheels = [
            f for f in files
            if not f.get("yanked")
            and PURE_WHEEL_RE.search(f["filename"])
            and supports_python(f.get("requires_python"), python_version)
        ]
        if wheels:
            candidates.append((version, wheels[0]["url"]))
    if not candidates:
        sys.exit(
            f"{name}{specifier} is not in Pyodide's distribution and has no "
            f"pure-Python wheel on PyPI compatible with Python "
            f"{python_version}; Pyodide can't load it"
        )
    version, url = max(candidates)
    release = get_json(f"https://pypi.org/pypi/{name}/{version}/json")
    return version, url, release["info"].get("requires_dist") or []


def wheel_metadata(path):
    """(name, version, requires_dist) from a local wheel's METADATA."""
    with zipfile.ZipFile(ROOT / path) as wheel:
        [metadata] = [
            n for n in wheel.namelist()
            if n.count("/") == 1 and n.endswith(".dist-info/METADATA")
        ]
        message = email.parser.Parser().parsestr(wheel.read(metadata).decode())
    return (canonicalize_name(message["Name"]), Version(message["Version"]),
            message.get_all("Requires-Dist") or [])


def resolve(pdr_version=None, pdr_wheel=PDR_WHEEL):
    pyver = pyodide_version()
    lock = get_json(f"https://cdn.jsdelivr.net/pyodide/v{pyver}/full/pyodide-lock.json")
    in_pyodide = {canonicalize_name(k): v for k, v in lock["packages"].items()}
    python_version = lock["info"]["python"]
    env = marker_environment(python_version)

    root = Requirement(ROOT_REQUIREMENT)
    if pdr_version:
        root.specifier = SpecifierSet(f"=={pdr_version}")
    pending = [(root, "(root)")]
    from_pyodide = {}   # name -> version
    from_pypi = {}      # name -> (version, url)
    while pending:
        requirement, required_by = pending.pop()
        name = canonicalize_name(requirement.name)
        where = f"{requirement} (required by {required_by})"
        if name in in_pyodide:
            version = Version(in_pyodide[name]["version"])
            if version not in requirement.specifier:
                sys.exit(f"Pyodide {pyver} ships {name} {version}, but {where}")
            from_pyodide[name] = version
            continue
        if name in from_pypi:
            if from_pypi[name][0] not in requirement.specifier:
                sys.exit(f"pinned {name} {from_pypi[name][0]} conflicts with {where}")
            continue
        if pdr_wheel and name == canonicalize_name(root.name):
            wheel_name, version, requires = wheel_metadata(pdr_wheel)
            if wheel_name != name:
                sys.exit(f"{pdr_wheel} is {wheel_name}, not {name}")
            url = pdr_wheel
        else:
            version, url, requires = newest_pure_wheel(
                name, requirement.specifier, python_version
            )
        from_pypi[name] = (version, url)
        for spec in requires:
            dependency = Requirement(spec)
            if applies(dependency, env, requirement.extras):
                pending.append((dependency, f"{name} {version}"))
    return pyver, from_pyodide, from_pypi


def render(pyver, from_pyodide, from_pypi):
    pins = ", ".join(
        f"{name} {version}" for name, (version, url) in sorted(from_pypi.items())
        if "://" in url
    )
    vendored = [
        f"{name} {version} ({url})" for name, (version, url) in sorted(from_pypi.items())
        if "://" not in url
    ]
    lines = [
        "// Generated by tools/pin_pdr_wheels.py; do not edit by hand.",
        f"// The packages pdr.js loads for {ROOT_REQUIREMENT} on Pyodide {pyver}.",
        f"// Pinned from PyPI: {pins}.",
    ]
    if vendored:
        lines.append(f"// Vendored in this repo: {', '.join(vendored)}.")
    if CONSTRAINTS:
        held = ", ".join(f"{name}{spec}" for name, spec in sorted(CONSTRAINTS.items()))
        lines.append(f"// Held back for Pyodide: {held}.")
    lines += [
        "// Names are from Pyodide's distribution, which loads their dependencies;",
        "// URLs and paths are pure-Python wheels it doesn't ship.",
        "export const PDR_PACKAGES = [",
    ]
    lines += [f'    "{name}",' for name in sorted({*from_pyodide, *EXTRA_PYODIDE_PACKAGES})]
    lines += [f'    "{url}",' for _, (_, url) in sorted(from_pypi.items())]
    lines.append("];")
    return "\n".join(lines) + "\n"


def pinned_requirements():
    """The PyPI pins in pdr-packages.js as pip requirement strings."""
    if not OUTPUT.exists():
        sys.exit(f"{OUTPUT} does not exist; run this script without --requirements")
    root = Requirement(ROOT_REQUIREMENT)
    requirements = []
    text = OUTPUT.read_text()
    for match in PINNED_WHEEL_RE.finditer(text):
        name, version = canonicalize_name(match.group(1)), match.group(2)
        # pdr with the extras the site loads, e.g. pdr[asdf,fits,pillow]==1.4.4
        extras = f"[{','.join(sorted(root.extras))}]" if name == root.name else ""
        target = match.group(0).strip('"')
        if "://" in target:
            requirements.append(f"{name}{extras}=={version}")
        else:
            # a vendored wheel: install that file
            requirements.append(f"{name}{extras} @ {(ROOT / target).as_uri()}")
    return requirements


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--pdr", metavar="VERSION",
                        help="pin this pdr version instead of the newest")
    parser.add_argument("--pdr-wheel", metavar="PATH", default=PDR_WHEEL,
                        help="pin pdr from this wheel (relative to the repo "
                             f"root) instead of PyPI; default {PDR_WHEEL}")
    parser.add_argument("--requirements", action="store_true",
                        help="print the current pins as pip requirements and exit")
    args = parser.parse_args()
    if args.requirements:
        print("\n".join(pinned_requirements()))
        return
    if args.pdr:
        args.pdr_wheel = None
    text = render(*resolve(args.pdr, args.pdr_wheel))
    old = OUTPUT.read_text() if OUTPUT.exists() else None
    if text == old:
        print(f"{OUTPUT.name} is up to date")
        return
    OUTPUT.write_text(text)
    print(f"wrote {OUTPUT.name}:\n{text}")


if __name__ == "__main__":
    main()

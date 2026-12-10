"""Structural gates for the two-tree repository layout.

The repository is split in two: ``src/`` holds the Verity sources (``.vty`` files
plus the C99 runtime header) and ``seed/`` holds the Python reference
implementation that drives them.  The split only stays honest if it is checked,
so this module pins it:

* ``src/`` contains Verity sources and the runtime header, never Python;
* ``.vty`` is the only source extension, in the tree and in the editor
  manifests alike;
* every core source is classified -- either the native driver accepts it, or
  :data:`NATIVE_PENDING` records the construct that still blocks it and the
  message the driver produces.  Fixing a blocker therefore fails this test
  until the table is updated, and a new core file cannot be added without
  classifying it.  :data:`BACKEND_PENDING` pins the same ladder one rung higher:
  the seed pipeline parses these files, so it names what the backend has to
  learn next, not what the driver cannot spell.
* the editor grammar and language configuration highlight exactly the words the
  frontend accepts, so the extension cannot drift from the parser.
"""

from __future__ import annotations

import fnmatch
import json
import re
import struct
import subprocess
import tomllib
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any

import pytest

from verity._paths import source_root
from verity.native import DRIVER_SOURCE, RUNTIME_HEADER, discover_compiler, run_executable
from verity.runner import EXIT_FAILURE, SOURCE_SUFFIXES, main
from verity.toolchain import build_driver

#: Repository root: this file lives in ``<root>/tests``.
ROOT = Path(__file__).resolve().parents[1]

#: Directories the sweep never descends into (generated, cached or vendored).
SKIPPED = frozenset(
    {
        ".git",
        ".pytest-tmp",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".venv",
        "venv",
        ".env",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
        "_build",
    }
)

#: Core sources the native driver already lowers.
NATIVE_CLEAN = ("driver/driver.vty",)

#: Core sources the native driver cannot lower yet, keyed by path below ``src``
#: and valued with the ``VRT901`` message that blocks them.  The classes those
#: files are built from lower now, inheritance included, and so do a `list[str]`,
#: a `list[Any]` and a parameter default; what is left is the rung above them --
#: a name (and a base) that arrives from another module, and a dictionary.
NATIVE_PENDING = {
    "frontend/ast.vty": "`from` is outside the driver's subset",
    "frontend/checker.vty": "`State` has no native representation",
    "frontend/compiler.vty": "`dict[Any, int]` has no native representation",
    "frontend/frontend.vty": "`State` has no native representation",
}

#: Core sources the *seed* pipeline still refuses, keyed by path below ``src`` and
#: valued with the first diagnostic it reports.  The seed now parses and checks
#: these files cleanly; only the native lowering stands in the way, so the values
#: name the work the native subset has to absorb: a container of containers
#: (``tuple[tuple[str, ...], ...]``), ``Any`` and the containers holding it, and
#: the verification decorators.
BACKEND_PENDING = {
    "frontend/ast.vty": "of field 'value' of type Any cannot be lowered",
    "frontend/checker.vty": "of type Any cannot be lowered",
    "frontend/compiler.vty": "of type dict[str, Any] cannot be lowered",
    "frontend/frontend.vty": "decorated functions cannot be lowered",
}


def walk(root: Path):
    """Yield every file below ``root``, skipping generated directories."""
    for path in sorted(root.rglob("*")):
        if any(part in SKIPPED for part in path.parts):
            continue
        if path.is_file():
            yield path


def core_sources() -> list[Path]:
    """Return every ``.vty`` file in ``src``."""
    return [path for path in walk(source_root()) if path.suffix == ".vty"]


def verdict(driver: Path, path: Path) -> tuple[int, str]:
    """Run ``driver check path`` and return its status and combined output."""
    completed = run_executable(driver, arguments=("check", str(path)))
    return completed.returncode, f"{completed.stdout}{completed.stderr}"


@pytest.fixture(scope="module")
def driver(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the self-hosted driver once for the native verdict tests."""
    if discover_compiler() is None:
        pytest.skip("no host C compiler; the native verdicts cannot be pinned")
    return build_driver(directory=tmp_path_factory.mktemp("repository"))


# ---------------------------------------------------------------------------
# The tree
# ---------------------------------------------------------------------------


def test_the_core_tree_holds_verity_sources_and_the_runtime_only() -> None:
    root = source_root()
    runtime = (root / "runtime").resolve()

    misplaced = [
        path.relative_to(root).as_posix()
        for path in walk(root)
        if path.resolve().parent != runtime and path.suffix != ".vty"
    ]

    assert misplaced == []
    assert sorted(
        path.name for path in runtime.iterdir() if path.is_file()
    ) == [RUNTIME_HEADER]


def test_no_python_lives_in_the_core_tree() -> None:
    python = [path for path in walk(source_root()) if path.suffix in {".py", ".pyi"}]

    assert python == []


def test_python_lives_only_in_the_seed_and_the_tests() -> None:
    python = [path for path in walk(ROOT) if path.suffix in {".py", ".pyi"}]

    outside = [
        path.relative_to(ROOT).as_posix()
        for path in python
        if path.relative_to(ROOT).parts[0] not in {"seed", "tests"}
    ]

    assert outside == []
    assert (ROOT / "seed" / "verity" / "__init__.py").is_file()


def test_the_core_sources_are_the_classified_ones() -> None:
    found = {path.relative_to(source_root()).as_posix() for path in core_sources()}

    assert found == set(NATIVE_CLEAN) | set(NATIVE_PENDING)
    assert DRIVER_SOURCE == source_root() / "driver" / "driver.vty"


# ---------------------------------------------------------------------------
# Packaging and the one extension
# ---------------------------------------------------------------------------


def test_the_runner_accepts_exactly_one_extension() -> None:
    assert SOURCE_SUFFIXES == (".vty",)


def test_packaging_points_at_the_seed() -> None:
    settings = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = settings["project"]
    setuptools = settings["tool"]["setuptools"]

    assert project["name"] == "verity-lang"
    assert project["scripts"] == {"verity": "verity.runner:main"}
    assert setuptools["package-dir"] == {"": "seed"}
    assert "package-data" not in setuptools
    assert settings["tool"]["pytest"]["ini_options"]["pythonpath"] == ["seed"]


def test_editor_manifests_declare_one_extension() -> None:
    editor = ROOT / "editors" / "vscode"
    manifest = json.loads((editor / "package.json").read_text(encoding="utf-8"))
    grammar = json.loads(
        (editor / "syntaxes" / "verity.tmLanguage.json").read_text(encoding="utf-8")
    )
    icons = json.loads(
        (editor / "icons" / "verity-icon-theme.json").read_text(encoding="utf-8")
    )

    assert manifest["contributes"]["languages"][0]["extensions"] == [".vty"]
    assert grammar["fileTypes"] == ["verity"]
    assert list(icons["fileExtensions"]) == ["verity"]


def test_the_language_wears_the_mark_without_switching_icon_themes() -> None:
    """``contributes.languages[].icon`` is what VS Code paints when the active
    file icon theme has no icon for a language, so a ``.vty`` file shows the
    mark under the stock Seti theme too, not the generic document sheet. The
    icon theme proper is the emerald set for people who want all of it, so both
    entry points have to name one drawing rather than drift apart."""
    editor = ROOT / "editors" / "vscode"
    icons = json.loads(
        (editor / "icons" / "verity-icon-theme.json").read_text(encoding="utf-8")
    )
    icon = editor_manifest()["contributes"]["languages"][0]["icon"]

    assert set(icon) == {"light", "dark"}

    def resolve(relative: str) -> Path:
        trimmed = relative[2:] if relative.startswith("./") else relative
        return (editor / trimmed).resolve()

    definition = icons["iconDefinitions"][icons["fileExtensions"]["verity"]]
    themed = (editor / "icons" / definition["iconPath"][2:]).resolve()
    assert resolve(icon["light"]) == resolve(icon["dark"]) == themed
    assert themed.suffix == ".svg"
    assert "<svg" in themed.read_text(encoding="utf-8")


def test_standalone_v_and_banner_mark_are_consistent() -> None:
    """The standalone V is shared while the banner keeps its separate proof mark."""
    icons = ROOT / "editors" / "vscode" / "icons"
    badge = (icons / "verity-icon.svg").read_text(encoding="utf-8")
    tab = (icons / "verity.svg").read_text(encoding="utf-8")
    proposal = (
        ROOT / "design" / "icon-proposals" / "candidates" / "05-proof-dag.svg"
    ).read_text(encoding="utf-8")

    assert svg_path_data(tab) == svg_path_data(badge)
    assert svg_path_data(tab) == svg_path_data(proposal)
    mark = svg_mark(tab)
    assert mark == svg_mark(badge) == svg_mark(proposal)
    assert len(mark[0]) == 1
    assert mark[0][0] == "M5 6H23L32 32L41 6H59L39 58H25Z"
    assert not mark[1]
    assert 'transform="translate(5.12 5.12) scale(0.84)"' in tab
    assert "transform=" not in badge

    banner = (ROOT / "design" / "verity-banner.svg").read_text(encoding="utf-8")
    banner_mark = svg_mark(banner)
    assert len(banner_mark[0]) == 1
    assert len(banner_mark[1]) == 3
    assert banner_mark != mark
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert 'src="design/verity-banner.svg"' in readme

    for drawing in (badge, tab, proposal):
        lowered = drawing.lower()
        assert "creativecommons" not in lowered
        assert "game-icons" not in lowered
        assert "#10b981" in lowered
        assert "#00e676" not in lowered
        assert 'fill="#10b981"' in lowered
        assert 'fill="#071711"' not in lowered

    for filename, size in (
        ("verity-icon-16.png", 16),
        ("verity-icon-32.png", 32),
        ("verity-icon-180.png", 180),
        ("verity-icon.png", 256),
    ):
        png = (icons / filename).read_bytes()
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        assert struct.unpack(">II", png[16:24]) == (size, size)
        assert png[25] == 6
        compressed = bytearray()
        offset = 8
        while offset < len(png):
            length = struct.unpack(">I", png[offset : offset + 4])[0]
            chunk_type = png[offset + 4 : offset + 8]
            if chunk_type == b"IDAT":
                compressed.extend(png[offset + 8 : offset + 8 + length])
            offset += length + 12
        pixels = zlib.decompress(compressed)
        row_length = size * 4 + 1
        assert pixels[0] == pixels[(size - 1) * row_length] == 0
        for x, y in ((0, 0), (size - 1, 0), (0, size - 1), (size - 1, size - 1)):
            assert pixels[y * row_length + 1 + x * 4 + 3] == 0


def test_icon_proposals_list_every_candidate_and_language_reference() -> None:
    proposal = ROOT / "design" / "icon-proposals"
    candidates = sorted((proposal / "candidates").glob("*.svg"))
    comparison = (proposal / "index.html").read_text(encoding="utf-8")

    assert 6 <= len(candidates) <= 8
    assert 'src="candidates/05-proof-dag.svg" alt="The selected Verity V"' in comparison
    assert "<h2 id=\"winner-title\">05 · Verity V</h2>" in comparison
    for candidate in candidates:
        assert f"candidates/{candidate.name}" in comparison
    for language in (
        "Python",
        "Go",
        "Rust",
        "JavaScript",
        "TypeScript",
        "Haskell",
        "Elixir",
        "Zig",
        "Swift",
    ):
        assert language in comparison


#: WCAG AA for body-sized text. A token colour under this ratio against the
#: theme's own ``editor.background`` is a theme that looks good in a screenshot
#: and hurts to read for an hour, so it is pinned rather than eyeballed.
MINIMUM_CONTRAST = 4.5


def editor_grammar() -> dict[str, Any]:
    """The TextMate grammar ``editors/vscode`` ships."""
    path = ROOT / "editors" / "vscode" / "syntaxes" / "verity.tmLanguage.json"
    return json.loads(path.read_text(encoding="utf-8"))


def editor_manifest() -> dict[str, Any]:
    """The manifest of the VS Code client ``editors/vscode`` ships."""
    path = ROOT / "editors" / "vscode" / "package.json"
    return json.loads(path.read_text(encoding="utf-8"))


def svg_path_data(document: str) -> set[str]:
    """Every ``d`` attribute an SVG document draws with."""
    return set(re.findall(r'\sd="([^"]+)"', document))


def svg_mark(document: str) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    """Return the paths and node geometry from a Verity mark group."""
    root = ET.fromstring(document)
    mark = root.find(".//*[@id='verity-mark']")
    assert mark is not None
    paths = tuple(
        sorted(
            element.attrib["d"]
            for element in mark.iter()
            if element.tag.endswith("path")
        )
    )
    rectangles = tuple(
        sorted(
            tuple(
                element.attrib.get(attribute, "")
                for attribute in ("x", "y", "width", "height", "rx", "fill")
            )
            for element in mark.iter()
            if element.tag.endswith("rect")
        )
    )
    return paths, rectangles


def editor_relative_paths(manifest: dict[str, Any]) -> list[str]:
    """Every path below ``editors/vscode`` the packaged extension needs."""
    contributes = manifest["contributes"]
    paths = [manifest["main"], "README.md", "package.json"]
    for language in contributes["languages"]:
        paths.append(language["configuration"])
        # ``icon`` paints the language even when the active file icon theme has
        # no match for it, so it is a shipped file like any other.
        paths += [variant for variant in language.get("icon", {}).values()]
    paths += [grammar["path"] for grammar in contributes["grammars"]]
    # Color themes and icon themes are both shipped files a contribution can
    # point at, so both are checked the same way.
    for kind in ("themes", "iconThemes"):
        paths += [theme["path"] for theme in contributes.get(kind, [])]
    if "icon" in manifest:
        paths.append(manifest["icon"])
    return [path[2:] if path.startswith("./") else path for path in paths]


def editor_scopes(grammar: dict[str, Any]) -> set[str]:
    """Every scope name the TextMate grammar can assign to a token."""
    names: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "name" and isinstance(value, str):
                    names.add(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(grammar)
    return names


def theme_selectors(theme: dict[str, Any]) -> set[str]:
    """Every scope a color theme's ``tokenColors`` rules name."""
    selectors: set[str] = set()
    for rule in theme["tokenColors"]:
        scope = rule["scope"]
        selectors.update((scope,) if isinstance(scope, str) else scope)
    return selectors


def frontend_tuple(name: str) -> set[str]:
    """The members of a ``NAME: tuple[str, ...]`` literal in the frontend."""
    source = "".join(
        (source_root() / "frontend" / module).read_text(encoding="utf-8")
        for module in ("ast.vty", "checker.vty")
    )
    block = re.search(
        "^" + name + r": tuple\[str, \.\.\.\] = \((.*?)^\)",
        source,
        re.DOTALL | re.MULTILINE,
    )
    assert block is not None, name + " is not a frontend tuple"
    return set(re.findall(r'"([^"]+)"', block.group(1)))


def highlighted_words(patterns: list[dict[str, Any]], name: str = "") -> set[str]:
    """The words a list of TextMate patterns can scope, by pattern name."""
    words: set[str] = set()
    for pattern in patterns:
        if not name or pattern["name"] == name:
            words.update(re.findall(r"[A-Za-z_]{2,}", pattern["match"]))
    return words


#: Keywords the parser rejects with ``"'<word>' is not supported"`` (``ast.vty``).
REJECTED_KEYWORDS = ("async", "await", "del", "except", "finally", "try", "yield")


def test_the_grammar_highlights_every_parser_keyword() -> None:
    repository = editor_grammar()["repository"]
    highlighted = highlighted_words(repository["keywords"]["patterns"])
    declared = {
        word
        for word in highlighted_words(repository["declarations"]["patterns"])
        if word in ("def", "class")
    }
    literals = highlighted_words(repository["constants"]["patterns"])

    keywords = frontend_tuple("KEYWORDS")
    for word in REJECTED_KEYWORDS:
        assert word in keywords
    assert highlighted | declared == keywords - set(REJECTED_KEYWORDS) - literals


def test_the_grammar_highlights_the_checker_names() -> None:
    repository = editor_grammar()["repository"]
    builtins = frontend_tuple("BUILTINS")
    primitives = frontend_tuple("PRIMITIVES")
    ambient = {name for name in frontend_tuple("AMBIENT") if not name.startswith("__")}
    expected = {name for name in builtins | primitives | ambient if name.islower()}

    assert highlighted_words(repository["builtins"]["patterns"]) == expected
    # ``Ellipsis`` is a builtin but not a function, so it scopes as a constant.
    assert "Ellipsis" in highlighted_words(repository["constants"]["patterns"])


def test_the_grammar_highlights_the_ambient_types() -> None:
    repository = editor_grammar()["repository"]
    constants = highlighted_words(repository["constants"]["patterns"])
    highlighted: set[str] = set()
    for pattern in repository["types"]["patterns"]:
        scoped = highlighted_words([pattern])
        if "entity.name.type.vty" not in pattern["name"]:
            highlighted |= scoped
    ambient = frontend_tuple("AMBIENT") | frontend_tuple("TYPE_NAMES")

    assert {name for name in ambient if not name.islower()} - constants <= highlighted


def test_the_language_configuration_indents_verity_blocks_only() -> None:
    path = ROOT / "editors" / "vscode" / "language-configuration.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    repository = editor_grammar()["repository"]
    keywords = highlighted_words(repository["keywords"]["patterns"])
    keywords |= {
        word
        for word in highlighted_words(repository["declarations"]["patterns"])
        if word in ("def", "class")
    }

    rules = [
        config["indentationRules"]["increaseIndentPattern"],
        config["indentationRules"]["decreaseIndentPattern"],
    ]
    rules += [rule["beforeText"] for rule in config["onEnterRules"]]

    for rule in rules:
        assert set(re.findall(r"[a-z]{2,}", rule)) <= keywords, rule


def test_the_language_server_documents_every_frontend_name() -> None:
    from verity.lsp.server import BUILTINS, PRIMITIVES

    names: set[str] = set()
    for table in ("BUILTINS", "PRIMITIVES", "AMBIENT", "TYPE_NAMES"):
        names |= frontend_tuple(table)

    # Hover resolves a name from these two tables, so between them they have to
    # carry exactly the names the frontend injects -- no more, no less.
    assert set(BUILTINS) | set(PRIMITIVES) == names
    assert all(text.strip() for text in (*BUILTINS.values(), *PRIMITIVES.values()))


def test_the_editor_manifest_points_at_files_the_bundle_ships() -> None:
    editor = ROOT / "editors" / "vscode"
    manifest = editor_manifest()

    # ``vsce package`` fails on a missing path, and an installed extension that
    # points at nothing would lose its grammar or its icon theme silently.
    for relative in editor_relative_paths(manifest):
        assert (editor / relative).is_file(), relative


def test_the_packaged_extension_keeps_every_file_the_manifest_needs() -> None:
    editor = ROOT / "editors" / "vscode"
    manifest = editor_manifest()
    ignored = [
        line.strip()
        for line in (editor / ".vscodeignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]

    # An ignore rule that swallows the extension entry point (``src/**``) or the
    # grammar (``*.json``) would build a .vsix that installs and then does
    # nothing at all.
    for relative in editor_relative_paths(manifest):
        assert not any(fnmatch.fnmatch(relative, pattern) for pattern in ignored), (
            relative
        )


def luminance(color: str) -> float:
    """The relative luminance of a ``#RRGGBB`` colour, from 0 to 1 (WCAG)."""
    channels = [int(color[index : index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [
        channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4
        for channel in channels
    ]
    return sum(
        weight * channel
        for weight, channel in zip((0.2126, 0.7152, 0.0722), linear)
    )


def contrast(foreground: str, background: str) -> float:
    """The WCAG contrast ratio between two ``#RRGGBB`` colours."""
    lighter, darker = sorted(
        (luminance(foreground), luminance(background)), reverse=True
    )
    return (lighter + 0.05) / (darker + 0.05)


def test_the_themes_color_every_scope_the_grammar_emits() -> None:
    manifest = editor_manifest()
    scopes = editor_scopes(editor_grammar())
    verity_scopes = {scope for scope in scopes if scope.endswith(".vty")}
    contributions = manifest["contributes"]["themes"]

    # One dark and one light theme, so the pair covers both workbench kinds the
    # editor can be set to.
    assert {theme["uiTheme"] for theme in contributions} == {"vs", "vs-dark"}

    selectors: list[set[str]] = []
    for contribution in contributions:
        path = ROOT / "editors" / "vscode" / contribution["path"]
        document = json.loads(path.read_text(encoding="utf-8"))
        label = contribution["id"]
        dark = contribution["uiTheme"] == "vs-dark"

        # The manifest entry and the file have to agree, or the theme picker
        # lists one name while the editor applies another.
        assert document["name"] == contribution["label"], label
        assert document["type"] == ("dark" if dark else "light"), label
        assert (luminance(document["colors"]["editor.background"]) < 0.5) == dark, (
            label
        )

        for rule in document["tokenColors"]:
            settings = rule["settings"]
            foreground = settings["foreground"]
            assert re.fullmatch(r"#[0-9A-Fa-f]{6}", foreground), rule["name"]
            assert set(settings.get("fontStyle", "").split()) <= {
                "bold",
                "italic",
                "underline",
                "strikethrough",
            }, rule["name"]
            # A palette is only a theme if it stays readable: every token has to
            # clear WCAG AA against the background it is drawn on.
            assert contrast(foreground, document["colors"]["editor.background"]) >= (
                MINIMUM_CONTRAST
            ), (label, rule["name"], foreground)

        # A scope the grammar emits but the theme ignores falls back to the
        # editor default, so Verity would be highlighted like plain text there.
        found = theme_selectors(document)
        assert verity_scopes <= found, (label, sorted(verity_scopes - found))
        selectors.append(found)

    # The pair has to stay in step: a scope added to one theme and forgotten in
    # the other is a token that loses its colour in half the settings.
    assert selectors[0] == selectors[1]


def test_the_extension_registers_every_command_it_declares() -> None:
    manifest = editor_manifest()
    declared = {command["command"] for command in manifest["contributes"]["commands"]}
    source = (ROOT / "editors" / "vscode" / "src" / "extension.js").read_text(
        encoding="utf-8"
    )

    # A declared command nobody registers is a palette entry that only reports
    # "command not found".
    assert declared
    assert set(re.findall(r'registerCommand\(\s*"([^"]+)"', source)) == declared


def test_the_extension_maps_every_completion_kind_the_server_sends() -> None:
    from verity.lsp.server import COMPLETION_KINDS

    source = (ROOT / "editors" / "vscode" / "src" / "extension.js").read_text(
        encoding="utf-8"
    )

    # The protocol numbers completion kinds from one and VS Code numbers them
    # from zero, so the client keeps its own map.  A kind the server can send but
    # the map cannot name would arrive as a plain function icon, so every number
    # the server emits has to be in the map, and it has to name the same kind.
    mapped = {
        int(number): name
        for number, name in re.findall(
            r"\[(\d+), vscode\.CompletionItemKind\.(\w+)\]", source
        )
    }
    assert set(COMPLETION_KINDS.values()) <= set(mapped)
    for kind, number in COMPLETION_KINDS.items():
        assert mapped[number] == kind.capitalize(), kind


def test_the_extension_maps_every_symbol_kind_the_server_sends() -> None:
    from verity.lsp.server import SYMBOL_KINDS

    source = (ROOT / "editors" / "vscode" / "src" / "extension.js").read_text(
        encoding="utf-8"
    )

    # The outline's icons come from this table, and the protocol numbers symbol
    # kinds from one while VS Code numbers them from zero.  A kind the server can
    # send but the map cannot name would keep its position in the Outline view
    # and lose its icon, so the two tables have to agree name for name.
    mapped = {
        int(number): name
        for number, name in re.findall(
            r"\[(\d+), vscode\.SymbolKind\.(\w+)\]", source
        )
    }
    assert set(SYMBOL_KINDS.values()) == set(mapped)
    for kind, number in SYMBOL_KINDS.items():
        assert mapped[number] == kind.capitalize(), kind


def test_the_extension_activates_on_the_languages_it_contributes() -> None:
    manifest = editor_manifest()
    languages = [language["id"] for language in manifest["contributes"]["languages"]]

    # ``onLanguage:verity`` is the whole activation story: the server is spawned
    # when the first .vty buffer opens, not at startup.
    assert manifest["activationEvents"] == [
        "onLanguage:" + language for language in languages
    ]


def test_the_extension_version_matches_the_cli() -> None:
    from verity import __version__

    # The .vsix is named after this version and spawns the CLI it ships beside,
    # so a client that drifted from the server would be untraceable in a report.
    assert editor_manifest()["version"] == __version__


# ---------------------------------------------------------------------------
# Native status
# ---------------------------------------------------------------------------


#: The checked-in stage-zero unit: the driver's own C, which is what lets a C
#: compiler alone build the toolchain.
STAGE_ZERO = ROOT / "stage0" / "driver.c"

#: The driver's source as the unit names it, relative to the repository root.
STAGE_ZERO_SOURCE = "src/driver/driver.vty"

#: The banner the driver writes into every unit, naming the path it was given.
#: A unit rebuilt from the repository root starts with exactly this line.
STAGE_ZERO_BANNER = (
    b"/* Generated by the Verity driver from src/driver/driver.vty; "
    b"do not edit. */\n"
)


def test_the_stage_zero_unit_is_a_clean_translation_unit() -> None:
    """A BOM, a CR, or a trailing partial line makes the unit unrebuildable."""
    raw = STAGE_ZERO.read_bytes()

    assert raw.startswith(STAGE_ZERO_BANNER)
    assert b"\r" not in raw
    assert raw.endswith(b"\n")
    assert b'#include "verity_runtime.h"' in raw


def test_the_stage_zero_unit_is_what_the_driver_emits(
    driver: Path, tmp_path: Path
) -> None:
    """The checked-in unit has to be a fixpoint of the driver it builds.

    The banner records the path the driver was given, so the rebuild runs from
    the repository root on the relative source path -- exactly the comparison
    ``tools/selfhost.*`` makes.  A stale file would build a driver that does
    not match its own source, which is why this is a failure and not a warning.
    """
    regenerated = tmp_path / "driver.c"
    completed = subprocess.run(
        [str(driver), "compile", STAGE_ZERO_SOURCE, "-o", str(regenerated)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert regenerated.read_bytes() == STAGE_ZERO.read_bytes()


def test_the_driver_checks_its_own_source(driver: Path) -> None:
    status, output = verdict(driver, DRIVER_SOURCE)

    assert status == 0, output
    assert output.strip().endswith(": ok")


@pytest.mark.parametrize(("relative", "blocker"), sorted(NATIVE_PENDING.items()))
def test_pending_sources_still_report_their_blocker(
    driver: Path, relative: str, blocker: str
) -> None:
    status, output = verdict(driver, source_root() / relative)
    reported = re.search(r"error VRT901: (?P<message>.+)", output)

    assert status != 0, output
    assert reported is not None, output
    assert blocker in reported.group("message")


@pytest.mark.parametrize(("relative", "reported"), sorted(BACKEND_PENDING.items()))
def test_pending_sources_are_still_refused_by_the_seed(
    relative: str, reported: str, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    destination = tmp_path / "unit.c"

    status = main(
        [
            "compile",
            str(source_root() / relative),
            "--target",
            "c",
            "-o",
            str(destination),
        ]
    )

    assert status == EXIT_FAILURE
    assert reported in capsys.readouterr().err
    assert not destination.exists()


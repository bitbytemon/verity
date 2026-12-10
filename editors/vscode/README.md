# Verity for VS Code

Language support for Verity (`.vty`): verified diagnostics, hover, completion,
go-to-definition, the outline, find-all-references and formatting, all served by
`verity lsp`.

## Features

| Feature | What it does |
| --- | --- |
| Syntax highlighting | TextMate grammar for the Verity subset (`source.vty`). |
| Diagnostics | `verity.checker` diagnostics plus failed `@invariant` audits (code `VRT900`), refreshed on every keystroke. |
| Hover | Signatures the checker inferred, class fields and methods, parameters, annotated locals, `for` targets, `self`, docstrings from the source, and one-line reminders for builtins, primitives and keywords. |
| Completion | The names in scope: parameters, locals, `for` targets, class fields, the module's definitions, builtins, primitives and keywords. After a `.` it lists the members of the declared type — a class' fields and methods, or the methods and properties of `Option[T]` / `Result[T, E]`. |
| Go to definition | `F12` on a name jumps to its declaration: a `def`, a `class`, a module variable, a parameter, a local, a `for` target, or a field or method reached through `self`. |
| Outline | The Explorer's **Outline** view and `Ctrl+Shift+O` list the buffer the way the language nests it: functions and module variables at the top, each class' fields and methods under it, each with its icon and the signature `verity doc` prints. |
| Find all references | `Shift+F12` lists every use of the name at the cursor — the declaration included — using the same rules as go-to-definition, so a local's uses stop at its block and a member's stay with its class. |
| Formatting | Full-document formatting through `verity fmt`'s formatter, so `Shift+Alt+F` and `verity fmt` always agree. |
| File icon | The Verity mark for `.vty` files (icon theme `Verity File Icons`). |
| Themes | **Verity Emerald Dark** and **Verity Emerald Light**, which color every Verity scope. |

## Requirements

The extension is a client; it needs the CLI on `PATH`:

```console
pip install -e .
verity --version
```

If `verity` lives in a virtual environment, set `verity.lsp.executable` to the shim's
full path (or to `python` and `verity.lsp.args` to `["-m", "verity", "lsp"]`). The
extension logs the server's stderr to the **Verity** output channel;
`verity.restartServer` restarts it after a rebuild. Both commands are also in the
palette (**Verity: Restart Language Server**, **Verity: Show Language Server
Output**), and both the "cannot start" and "formatting failed" cases raise a
single warning that names the output channel, so a broken setup is never a
silent one.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `verity.lsp.executable` | `verity` | Command that starts the server. |
| `verity.lsp.args` | `["lsp"]` | Arguments that put it in stdio mode. |
| `verity.trace.server` | `off` | `messages`/`verbose` log the JSON-RPC traffic. |

## Themes

Two color themes ship with the extension, so the syntax stays emerald whether the
workbench is dark or light (pick either from *Preferences: Color Theme*):

| Theme | Workbench | Palette |
| --- | --- | --- |
| **Verity Emerald Dark** | `vs-dark` | Near-black green background (`#071711`) with an emerald-to-mint ramp: `def`/`class` in neon mint `#00E676`, function names `#7DF5B8`, control keywords `#34D399`, types and numbers in teal, decorators in gold, comments a dim moss italic. |
| **Verity Emerald Light** | `vs` | Off-white green page (`#F5FBF8`) with the same ramp darkened for contrast: keywords `#047857`, strings `#0F766E`, decorators `#A16207`, comments `#46715C`. |

Both themes color **every** scope `syntaxes/verity.tmLanguage.json` emits —
declarations, function and class names, ambient hooks, builtins, primitives,
word and symbolic operators, decorators, strings, escapes, numbers, comments —
and both also restyle the workbench (activity bar, side bar, tabs, status bar,
terminal and lists) to match, so the window around the editor is not the default
blue-grey. Every token colour also clears WCAG AA (a 4.5:1 contrast ratio)
against the theme's own `editor.background`, so neither palette is pretty at the
cost of being readable. `tests/test_repository.py` holds the pair in step: each
theme must name the label the manifest gives it, report a `type` that matches
its `uiTheme`, have an `editor.background` bright enough (or dark enough) for
that type, keep every token above the contrast floor, and cover every Verity scope
— a scope added to one theme and forgotten in the other fails the suite.

## Installing locally

There is no build step and no runtime dependency, but VS Code only installs a
`.vsix` or a marketplace id — `code --install-extension editors/vscode` answers
*Extension not found* — so bundle the folder and install the bundle (`vsce` is
the one step that needs network access):

```console
cd editors/vscode
npm run package                       # -> verity-0.1.0.vsix
code --install-extension verity-0.1.0.vsix --force
```

Then reload the window (**Developer: Reload Window**) and the extension appears
in the Extensions view with its emerald proof-graph icon, with **Verity Emerald Dark** /
**Verity Emerald Light** in *Preferences: Color Theme* and **Verity File Icons** in
*File Icon Theme*. Every `.vty` file should already show the mark next to its
name — the manifest gives the language its own icon, so no icon theme switch is
needed; if you still see the generic document sheet, the installed copy is
stale. `--force` is what makes a reinstall of the same version overwrite the
copy already in `~/.vscode/extensions/verity.verity-0.1.0`; without it the theme and
icon files added since the last install stay invisible, because the installed
tree is a copy, not a link back to this folder.

To skip that copy and load the sources straight from this directory — handy while
editing `src/extension.js` or a theme — start a dev host instead:

```console
code --extensionDevelopmentPath=editors/vscode
```

`*.vsix` is a build artefact that git ignores. `tests/test_repository.py` keeps
the bundle honest: every path `package.json` names — the entry point, the
grammar, the language configuration, the language's own light and dark icons,
both color themes, the icon theme and the marketplace icon — must exist,
`.vscodeignore` must not swallow one of them, every declared command must be
registered in `src/extension.js`, activation must be `onLanguage:verity`, and the
version must equal `verity --version`.

## Tests

`tests/test_extension.py` runs `tests/editor/extension-probe.js` under Node: the
probe replaces `require("vscode")` with a small mock, loads `src/extension.js`
unchanged and drives it against a real `verity lsp` — a buffer opened before the
handshake, an edit, a hover, a completion (including the members after a `.`), a
go-to-definition, the outline of a class (with its fields and methods as
children), find-all-references (with and without the declaration), a format
(twice, to prove idempotence), a format of a buffer the server has never seen,
and a restart onto a missing executable. It skips when Node is not installed,
like the native tests skip without a C compiler.

## Icon

The banner uses the connected-node proof-DAG mark. At editor-icon sizes, Verity
uses a simpler, bold `V` glyph in `#10B981` so it reads like a language icon next
to VS Code's built-in icons. Its canvas is transparent.

`icons/verity-icon.svg` is the hand-authored vector source and
`icons/verity-icon.png` (256 × 256, transparent) is the marketplace icon named
by the manifest.
`icons/verity.svg` is the slightly inset vector used for `.vty` files, while
`icons/verity-icon.svg` and its PNG export are the full-size extension badge. The
raster export script,
`design/icon-proposals/render-icons.js`, generates 16, 32, 180, and 256
pixel PNGs with Node's built-in modules; only the 256px image is required by
VS Code. Re-run it from the repository root with:

```console
node design/icon-proposals/render-icons.js
```

The eight concepts, side-by-side sizes, language-logo lineup, and selection
rationale are in the repository's `design/icon-proposals/index.html`; the
comparison uses simplified wordmark stand-ins, not third-party logo artwork.

`tests/test_repository.py` pins the extension badge, file icon and selected V
artwork to the same glyph, checks that the banner keeps its separate connected
mark, and validates generated PNG dimensions. Verity has no web application, favicon,
Apple-touch icon, or PWA manifest; the VS Code marketplace icon and editor file
icons are its only live icon surfaces.

The mark reaches a `.vty` file two ways, because VS Code resolves file icons in
two places:

- `contributes.languages[0].icon` — the `light` and `dark` pair in
  `package.json`, both naming `icons/verity.svg`. VS Code paints a language's own
  icon whenever the active file icon theme has nothing better than a generic
  sheet for that file, so `.vty` shows the mark under the stock *Seti* theme
  with nothing to configure. This is the reason a fresh install needs no icon
  theme switch; a stale install is what keeps the plain document sheet.
- **Verity File Icons** (`icons/verity-icon-theme.json`) — an icon theme mapping the
  `verity` file extension and the `verity` language id. It applies only once picked
  from *File Icon Theme*, and since it defines no icon for anything else, every
  other file falls back to VS Code's generic sheet rather than to *Seti*'s
  per-type icons: it is the opt-in choice for marking Verity files at the cost of
  the rest of the tree.

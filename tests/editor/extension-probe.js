"use strict";

/**
 * Drive the real VS Code extension against the real `verity lsp` server.
 *
 * The probe swaps `require("vscode")` for the mock in `vscode-mock.js`, loads
 * `editors/vscode/src/extension.js` unchanged, and then does what the editor
 * does: open a document before the handshake finishes, edit it, hover, complete,
 * jump to a definition, read the outline, find the references of a name, format,
 * format a buffer the server has never seen, and restart onto a missing
 * executable to prove the client fails fast instead of hanging.
 *
 * `tests/test_extension.py` runs this file under `node`; it prints one line per
 * check and exits non-zero when one fails.
 */

const Module = require("module");
const path = require("path");

const { vscode, state, config, FakeDocument, Position } = require("./vscode-mock");

const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "vscode") {
    return vscode;
  }
  return originalLoad.call(this, request, parent, isMain);
};

const root = path.resolve(__dirname, "..", "..");
process.env.PYTHONPATH = path.join(root, "seed");

// `PROBE_LSP_EXE=verity PROBE_LSP_ARGS=lsp PROBE_EXTENSION=<installed folder>` runs
// the same probe against what `vsce package` produced and VS Code installed.
const executable = process.env.PROBE_LSP_EXE || process.env.VERITY_PYTHON || "python";
const args = process.env.PROBE_LSP_ARGS
  ? process.env.PROBE_LSP_ARGS.split(" ")
  : ["-m", "verity.lsp"];
config.set("lsp.executable", executable);
config.set("lsp.args", args);

const extensionPath = process.env.PROBE_EXTENSION
  ? path.join(process.env.PROBE_EXTENSION, "src", "extension.js")
  : path.join(root, "editors", "vscode", "src", "extension.js");
const extension = require(extensionPath);

const results = [];
function check(name, condition, detail) {
  results.push({ name, ok: Boolean(condition), detail });
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(predicate, label, timeout = 10000) {
  const started = Date.now();
  while (Date.now() - started < timeout) {
    const value = predicate();
    if (value) {
      return value;
    }
    await sleep(20);
  }
  throw new Error(`timeout waiting for ${label}`);
}

const BROKEN = "def broken() -> int:\n    return missing_name\n";
const CLEAN =
  'def add(a: int, b: int) -> int:\n    """Add two numbers."""\n    return a + b\n\n\nvalue: int = add(1, 2)\n';
const UNFORMATTED =
  "def add(a: int, b: int) -> int:\n\treturn a + b\n\n\n\n\nvalue: int = add(1, 2)\n";
const MEMBERS =
  "class Point:\n    x: int\n\n    def norm(self) -> int:\n        return self.x\n";
const BROKEN_URI = "file:///probe/broken.vty";
const CLEAN_URI = "file:///probe/clean.vty";
const GHOST_URI = "file:///probe/ghost.vty";
const MEMBERS_URI = "file:///probe/members.vty";

function hoverText(hover) {
  if (!hover) {
    return "";
  }
  const entries = Array.isArray(hover.contents) ? hover.contents : [hover.contents];
  return entries.map((entry) => (entry && entry.value) || String(entry || "")).join("\n");
}

async function main() {
  const context = { subscriptions: [] };
  extension.activate(context);

  // A document opened while `initialize` is still in flight: the client has to
  // hold the notification back, then still publish the diagnostics.
  const broken = new FakeDocument(BROKEN_URI, BROKEN);
  state.documents.push(broken);
  state.openHandler(broken);

  const brokenDiagnostics = await waitFor(
    () => state.diagnostics.entries.get(BROKEN_URI),
    "diagnostics for a document opened before the handshake"
  );
  check(
    "didOpen before initialize still yields diagnostics",
    brokenDiagnostics.length > 0 &&
      brokenDiagnostics[0].severity === vscode.DiagnosticSeverity.Error &&
      String(brokenDiagnostics[0].code).startsWith("VRT"),
    brokenDiagnostics.map((item) => item.code).join(",")
  );

  // An edit replaces the buffer text and re-checks it.
  const fixed = new FakeDocument(BROKEN_URI, CLEAN, 2);
  state.documents[0] = fixed;
  state.changeHandler({ document: fixed });
  await waitFor(
    () => state.diagnostics.entries.get(BROKEN_URI).length === 0,
    "an empty diagnostic list after the fix"
  );
  check("didChange re-checks the buffer", true);

  // Hover on a parameter and on the `def` keyword of the second document.
  const parameter = hoverText(
    await state.hoverProvider.provideHover(fixed, new Position(2, 12))
  );
  check(
    "hover reports the parameter of add",
    parameter.includes("a: int") && parameter.includes("Parameter of `add`"),
    parameter.replace(/\n/g, " ")
  );

  const clean = new FakeDocument(CLEAN_URI, UNFORMATTED);
  state.documents.push(clean);
  state.openHandler(clean);
  await waitFor(
    () => state.diagnostics.entries.has(CLEAN_URI),
    "diagnostics for the second document"
  );

  const ghostHover = await state.hoverProvider.provideHover(
    new FakeDocument(GHOST_URI, CLEAN),
    new Position(0, 5)
  );
  check(
    "hover on an unknown document is empty, not an error",
    ghostHover === undefined &&
      !state.output.lines.some((line) => String(line).includes("hover failed")),
    state.output.lines.filter((line) => String(line).includes("hover")).join(" | ")
  );

  // Completion: the server decides what is in scope, the client converts it.
  check(
    "the client registers the '.' completion trigger",
    state.completionTriggers.includes("."),
    JSON.stringify(state.completionTriggers)
  );
  const items = await state.completionProvider.provideCompletionItems(
    fixed,
    new Position(2, 11)
  );
  const addItem = (items || []).find((item) => item.label === "add");
  check(
    "completion offers the module function with its signature",
    Boolean(addItem) &&
      addItem.kind === vscode.CompletionItemKind.Function &&
      addItem.detail === "def add(a: int, b: int) -> int:",
    addItem
      ? JSON.stringify({ kind: addItem.kind, detail: addItem.detail })
      : "no item"
  );

  // Definition: `add` inside the call jumps to the `def` line.
  const targets =
    (await state.definitionProvider.provideDefinition(fixed, new Position(5, 14))) ||
    [];
  const target = targets[0];
  check(
    "definition points at the def of the name under the cursor",
    Boolean(target) &&
      target.uri.toString() === fixed.uri.toString() &&
      target.range.start.line === 0 &&
      target.range.start.character === 4,
    target
      ? `${target.uri} ${target.range.start.line}:${target.range.start.character}`
      : "no location"
  );

  // A member completion goes through a real class: the client asks after the
  // dot, the server answers with the fields and methods of `Point`.
  const members = new FakeDocument(MEMBERS_URI, MEMBERS);
  state.documents.push(members);
  state.openHandler(members);
  await waitFor(
    () => state.diagnostics.entries.has(MEMBERS_URI),
    "diagnostics for the class document"
  );
  const memberItems = await state.completionProvider.provideCompletionItems(
    members,
    new Position(4, 20)
  );
  const memberLabels = (memberItems || []).map((item) => item.label);
  check(
    "completion after a dot offers the members of the class",
    memberLabels.includes("x") && memberLabels.includes("norm"),
    memberLabels.join(",")
  );
  const norm = (memberItems || []).find((item) => item.label === "norm");
  check(
    "a method keeps the method kind after the client renumbers it",
    Boolean(norm) && norm.kind === vscode.CompletionItemKind.Method,
    norm ? String(norm.kind) : "no item"
  );

  // The outline: the client converts the nested form the server sends, keeping
  // the class together with the fields and methods it owns.
  check(
    "the client registers the outline and reference providers",
    Boolean(state.documentSymbolProvider) && Boolean(state.referenceProvider),
    JSON.stringify({
      outline: Boolean(state.documentSymbolProvider),
      references: Boolean(state.referenceProvider),
    })
  );
  const outline =
    (await state.documentSymbolProvider.provideDocumentSymbols(members)) || [];
  const point = outline.find((symbol) => symbol.name === "Point");
  const children = (point && point.children) || [];
  const field = children.find((symbol) => symbol.name === "x");
  const method = children.find((symbol) => symbol.name === "norm");
  check(
    "the outline nests a class' fields and methods under it",
    outline.length === 1 &&
      Boolean(point) &&
      point.kind === vscode.SymbolKind.Class &&
      point.detail === "class Point:" &&
      children.length === 2 &&
      Boolean(field) &&
      field.kind === vscode.SymbolKind.Field &&
      Boolean(method) &&
      method.kind === vscode.SymbolKind.Method &&
      method.selectionRange.start.line === 3 &&
      method.selectionRange.start.character === 8,
    outline
      .map(
        (symbol) =>
          `${symbol.name}:${symbol.kind}[${symbol.children
            .map((child) => `${child.name}:${child.kind}`)
            .join(",")}]`
      )
      .join(" ")
  );

  // References: `add` is declared once and called once, and the client forwards
  // the editor's `includeDeclaration` instead of deciding for itself.
  const declared = await state.referenceProvider.provideReferences(
    fixed,
    new Position(5, 14),
    { includeDeclaration: true }
  );
  const uses = await state.referenceProvider.provideReferences(
    fixed,
    new Position(5, 14),
    { includeDeclaration: false }
  );
  const place = (location) =>
    `${location.range.start.line}:${location.range.start.character}`;
  check(
    "references find the declaration and the call site",
    Boolean(declared) &&
      declared.length === 2 &&
      place(declared[0]) === "0:4" &&
      place(declared[1]) === "5:13",
    (declared || []).map(place).join(" ")
  );
  check(
    "references honour includeDeclaration",
    Boolean(uses) && uses.length === 1 && place(uses[0]) === "5:13",
    (uses || []).map(place).join(" ")
  );
  const unreferenced = await state.referenceProvider.provideReferences(
    members,
    new Position(3, 5),
    { includeDeclaration: true }
  );
  check(
    "a name with no declaration has no references",
    unreferenced === undefined,
    JSON.stringify(unreferenced)
  );

  // Formatting honours the editor's indentation settings: two spaces per tab.
  const edits = await state.formattingProvider.provideDocumentFormattingEdits(
    clean,
    { tabSize: 2, insertSpaces: true }
  );
  const formatted = edits.length === 1 ? edits[0].newText : "";
  check(
    "formatting expands the tab and collapses the blank run",
    formatted ===
      "def add(a: int, b: int) -> int:\n  return a + b\n\n\nvalue: int = add(1, 2)\n",
    JSON.stringify(formatted)
  );
  // Apply the edit the way VS Code does -- with a didChange -- and ask again:
  // a formatter that is idempotent answers with nothing the second time.
  const settled = new FakeDocument(CLEAN_URI, formatted, 2);
  state.documents[1] = settled;
  state.changeHandler({ document: settled });
  const twice = await state.formattingProvider.provideDocumentFormattingEdits(
    settled,
    { tabSize: 2, insertSpaces: true }
  );
  check("formatting is idempotent", twice.length === 0, `${twice.length} edits`);

  // A formatting request for a buffer the server never opened fails loudly
  // instead of pretending the file was already formatted.
  const warningsBefore = state.warnings.length;
  const ghostEdits = await state.formattingProvider.provideDocumentFormattingEdits(
    new FakeDocument(GHOST_URI, CLEAN),
    { tabSize: 4, insertSpaces: true }
  );
  check(
    "formatting an unknown document reports the failure",
    ghostEdits.length === 0 && state.warnings.length === warningsBefore + 1,
    state.warnings[state.warnings.length - 1]
  );

  // Closing the buffer drops its diagnostics.
  state.closeHandler(fixed);
  check(
    "didClose drops the diagnostics",
    !state.diagnostics.entries.has(BROKEN_URI)
  );

  // A restart onto a missing executable must fail fast, not hang.
  config.set("lsp.executable", "definitely-not-a-verity-binary");
  const restart = state.commandHandlers.get("verity.restartServer");
  check("verity.restartServer is registered", typeof restart === "function");
  const startedAt = Date.now();
  await restart();
  const deadHover = await state.hoverProvider.provideHover(
    new FakeDocument(CLEAN_URI, CLEAN),
    new Position(0, 5)
  );
  const elapsed = Date.now() - startedAt;
  check(
    "a missing executable fails fast",
    deadHover === undefined && elapsed < 5000,
    `${elapsed}ms`
  );
  check(
    "the failure is reported to the user",
    state.warnings.some((text) => text.includes("cannot start")),
    state.warnings[state.warnings.length - 1]
  );

  await extension.deactivate();
  check("deactivate shuts the server down", true);
}

main()
  .catch((error) => {
    results.push({ name: "probe crashed", ok: false, detail: error.stack });
  })
  .then(() => {
    let failures = 0;
    for (const result of results) {
      if (!result.ok) {
        failures += 1;
      }
      console.log(
        `${result.ok ? "ok  " : "FAIL"} ${result.name}` +
          (result.detail ? `  [${String(result.detail).trim()}]` : "")
      );
    }
    console.log(`\n${results.length - failures}/${results.length} checks passed`);
    if (state.output) {
      console.log("\n--- output channel ---");
      for (const line of state.output.lines) {
        console.log(String(line).trimEnd());
      }
    }
    setTimeout(() => process.exit(failures ? 1 : 0), 400);
  });

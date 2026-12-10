"use strict";

/**
 * The slice of the `vscode` API `editors/vscode/src/extension.js` touches, so the
 * real extension can be driven from Node without a VS Code instance.
 */

const state = {
  output: null,
  diagnostics: null,
  hoverProvider: null,
  completionProvider: null,
  completionTriggers: [],
  definitionProvider: null,
  documentSymbolProvider: null,
  referenceProvider: null,
  formattingProvider: null,
  commandHandlers: new Map(),
  openHandler: null,
  changeHandler: null,
  closeHandler: null,
  configurationHandler: null,
  warnings: [],
  documents: [],
};

const config = new Map([
  ["lsp.executable", "verity"],
  ["lsp.args", ["lsp"]],
  ["trace.server", "off"],
]);

class Position {
  constructor(line, character) {
    this.line = line;
    this.character = character;
  }
}

class Range {
  constructor(startLine, startCharacter, endLine, endCharacter) {
    this.start = new Position(startLine, startCharacter);
    this.end = new Position(endLine, endCharacter);
  }
}

class Diagnostic {
  constructor(range, message, severity) {
    this.range = range;
    this.message = message;
    this.severity = severity;
  }
}

class MarkdownString {
  constructor(value) {
    this.value = value;
  }
}

class Hover {
  constructor(contents, range) {
    this.contents = contents;
    this.range = range;
  }
}

class TextEdit {
  constructor(range, newText) {
    this.range = range;
    this.newText = newText;
  }

  static replace(range, newText) {
    return new TextEdit(range, newText);
  }
}

/**
 * VS Code's `CompletionItemKind`, numbered from zero -- deliberately *not* the
 * protocol's numbering, so the probe can tell the client converted the value.
 */
const CompletionItemKind = {
  Text: 0,
  Method: 1,
  Function: 2,
  Constructor: 3,
  Field: 4,
  Variable: 5,
  Class: 6,
  Interface: 7,
  Module: 8,
  Property: 9,
  Unit: 10,
  Value: 11,
  Enum: 12,
  Keyword: 13,
  Snippet: 14,
  Color: 15,
  File: 16,
  Reference: 17,
  Folder: 18,
  EnumMember: 19,
  Constant: 20,
  Struct: 21,
  Event: 22,
  Operator: 23,
  TypeParameter: 24,
};

class CompletionItem {
  constructor(label, kind) {
    this.label = label;
    this.kind = kind;
    this.detail = undefined;
  }
}

class Location {
  constructor(uri, range) {
    this.uri = uri;
    this.range = range;
  }
}

/**
 * VS Code's `SymbolKind`, numbered from zero -- again one below the protocol's
 * numbering, so the probe can tell the client converted the outline's kinds.
 */
const SymbolKind = {
  File: 0,
  Module: 1,
  Namespace: 2,
  Package: 3,
  Class: 4,
  Method: 5,
  Property: 6,
  Field: 7,
  Constructor: 8,
  Enum: 9,
  Interface: 10,
  Function: 11,
  Variable: 12,
  Constant: 13,
  String: 14,
  Number: 15,
  Boolean: 16,
  Array: 17,
  Object: 18,
  Key: 19,
  Null: 20,
  EnumMember: 21,
  Struct: 22,
  Event: 23,
  Operator: 24,
  TypeParameter: 25,
};

/** The hierarchical outline node -- `children` is what makes the tree. */
class DocumentSymbol {
  constructor(name, detail, kind, range, selectionRange) {
    this.name = name;
    this.detail = detail;
    this.kind = kind;
    this.range = range;
    this.selectionRange = selectionRange;
    this.children = [];
  }
}

class Uri {
  constructor(value) {
    this.value = value;
  }

  static parse(value) {
    return new Uri(value);
  }

  static file(path) {
    return new Uri(`file:///${path.replace(/\\/g, "/")}`);
  }

  toString() {
    return this.value;
  }
}

class OutputChannel {
  constructor(name) {
    this.name = name;
    this.lines = [];
  }

  appendLine(line) {
    this.lines.push(line);
  }

  append(text) {
    this.lines.push(text);
  }

  show() {}

  dispose() {}
}

class DiagnosticCollection {
  constructor() {
    this.entries = new Map();
    this.cleared = 0;
  }

  set(uri, items) {
    this.entries.set(uri.toString(), items);
  }

  delete(uri) {
    this.entries.delete(uri.toString());
  }

  clear() {
    this.cleared += 1;
    this.entries.clear();
  }

  dispose() {}
}

const vscode = {
  Range,
  Position,
  Diagnostic,
  MarkdownString,
  Hover,
  TextEdit,
  CompletionItem,
  CompletionItemKind,
  DocumentSymbol,
  SymbolKind,
  Location,
  Uri,
  DiagnosticSeverity: { Error: 0, Warning: 1, Information: 2, Hint: 3 },
  window: {
    createOutputChannel(name) {
      state.output = new OutputChannel(name);
      return state.output;
    },
    showWarningMessage(text) {
      state.warnings.push(text);
      return Promise.resolve(undefined);
    },
    showInformationMessage(text) {
      state.warnings.push(text);
      return Promise.resolve(undefined);
    },
  },
  languages: {
    createDiagnosticCollection() {
      state.diagnostics = new DiagnosticCollection();
      return state.diagnostics;
    },
    registerHoverProvider(selector, provider) {
      state.hoverProvider = provider;
      return { dispose() {} };
    },
    registerCompletionItemProvider(selector, provider, ...triggers) {
      state.completionProvider = provider;
      state.completionTriggers = triggers;
      return { dispose() {} };
    },
    registerDefinitionProvider(selector, provider) {
      state.definitionProvider = provider;
      return { dispose() {} };
    },
    registerDocumentSymbolProvider(selector, provider) {
      state.documentSymbolProvider = provider;
      return { dispose() {} };
    },
    registerReferenceProvider(selector, provider) {
      state.referenceProvider = provider;
      return { dispose() {} };
    },
    registerDocumentFormattingEditProvider(selector, provider) {
      state.formattingProvider = provider;
      return { dispose() {} };
    },
  },
  commands: {
    registerCommand(name, handler) {
      state.commandHandlers.set(name, handler);
      return { dispose() {} };
    },
  },
  workspace: {
    get textDocuments() {
      return state.documents;
    },
    get workspaceFolders() {
      return [{ uri: Uri.file(process.cwd()), name: "probe" }];
    },
    getConfiguration() {
      return {
        get(key, fallback) {
          return config.has(key) ? config.get(key) : fallback;
        },
      };
    },
    onDidOpenTextDocument(handler) {
      state.openHandler = handler;
      return { dispose() {} };
    },
    onDidChangeTextDocument(handler) {
      state.changeHandler = handler;
      return { dispose() {} };
    },
    onDidCloseTextDocument(handler) {
      state.closeHandler = handler;
      return { dispose() {} };
    },
    onDidChangeConfiguration(handler) {
      state.configurationHandler = handler;
      return { dispose() {} };
    },
  },
};

/** A stand-in for `vscode.TextDocument`. */
class FakeDocument {
  constructor(uri, text, version = 1) {
    this.uri = Uri.parse(uri);
    this.languageId = "verity";
    this.version = version;
    this.text = text;
  }

  getText() {
    return this.text;
  }
}

module.exports = { vscode, state, config, FakeDocument, Uri, Position };

/**
 * VS Code client for the Verity language server.
 *
 * The extension is deliberately dependency free: it speaks the slice of the
 * Language Server Protocol that `verity lsp` implements -- initialize, document
 * sync, diagnostics, hover, completion, definition, outline, references and
 * formatting -- over the server's stdin/stdout, and maps the answers onto the
 * regular VS Code APIs.  There is no build step, so the folder can be installed
 * as-is.
 */
"use strict";

const cp = require("child_process");
const vscode = require("vscode");

const LANGUAGE_ID = "verity";
const RPC = "2.0";
const CLIENT_NAME = "vscode-verity";
const CLIENT_VERSION = "0.1.0";

/** Map LSP DiagnosticSeverity values onto VS Code's enum. */
const SEVERITIES = new Map([
  [1, vscode.DiagnosticSeverity.Error],
  [2, vscode.DiagnosticSeverity.Warning],
  [3, vscode.DiagnosticSeverity.Information],
  [4, vscode.DiagnosticSeverity.Hint],
]);

/**
 * Map an LSP `CompletionItemKind` onto VS Code's enum.
 *
 * The protocol numbers the kinds from one and VS Code from zero, so this is not
 * an identity mapping; an unknown kind falls back to `Function`.
 */
const COMPLETION_KINDS = new Map([
  [1, vscode.CompletionItemKind.Text],
  [2, vscode.CompletionItemKind.Method],
  [3, vscode.CompletionItemKind.Function],
  [4, vscode.CompletionItemKind.Constructor],
  [5, vscode.CompletionItemKind.Field],
  [6, vscode.CompletionItemKind.Variable],
  [7, vscode.CompletionItemKind.Class],
  [8, vscode.CompletionItemKind.Interface],
  [9, vscode.CompletionItemKind.Module],
  [10, vscode.CompletionItemKind.Property],
  [13, vscode.CompletionItemKind.Enum],
  [14, vscode.CompletionItemKind.Keyword],
  [21, vscode.CompletionItemKind.Constant],
]);

/**
 * Map an LSP `SymbolKind` onto VS Code's enum for the outline.
 *
 * Same off-by-one as the completion kinds: the protocol numbers its symbol
 * kinds from one and VS Code from zero, so every number the server can send has
 * to be converted.  A kind missing here would lose its icon -- and, worse, pick
 * up a neighbour's -- so the test suite pins this table to the server's.
 */
const SYMBOL_KINDS = new Map([
  [5, vscode.SymbolKind.Class],
  [6, vscode.SymbolKind.Method],
  [8, vscode.SymbolKind.Field],
  [12, vscode.SymbolKind.Function],
  [13, vscode.SymbolKind.Variable],
]);

/** Convert one LSP range into a VS Code range. */
function toRange(range) {
  return new vscode.Range(
    range.start.line,
    range.start.character,
    range.end.line,
    range.end.character
  );
}

/**
 * Convert one LSP `DocumentSymbol` into VS Code's hierarchical counterpart.
 *
 * The server answers with the nested form -- a class carries its fields and its
 * methods as children -- because the outline reads that way in the editor, and
 * passing it through instead of flattening it is what builds the tree.
 */
function toSymbol(symbol) {
  const node = new vscode.DocumentSymbol(
    symbol.name,
    symbol.detail || "",
    SYMBOL_KINDS.get(symbol.kind) ?? vscode.SymbolKind.Variable,
    toRange(symbol.range),
    toRange(symbol.selectionRange)
  );
  if (Array.isArray(symbol.children) && symbol.children.length) {
    node.children = symbol.children.map(toSymbol);
  }
  return node;
}

/** One JSON-RPC connection over a child process' stdio. */
class Connection {
  constructor(child, onMessage, log) {
    this.child = child;
    this.onMessage = onMessage;
    this.log = log;
    this.nextId = 1;
    this.pending = new Map();
    this.buffer = Buffer.alloc(0);
    this.dead = false;
    child.stdout.on("data", (chunk) => this.receive(chunk));
    child.on("exit", (code, signal) => {
      const reason = code === null ? signal : code;
      this.fail(new Error(`Verity language server exited (${reason})`));
    });
  }

  /**
   * Mark the connection dead and settle every outstanding request.
   *
   * Without this a request made while the process cannot be spawned (a wrong
   * `verity.lsp.executable`, a missing `verity`) would never settle, and the editor
   * would wait on a hover or a format forever instead of reporting the failure.
   */
  fail(error) {
    this.dead = true;
    for (const request of this.pending.values()) {
      request.reject(error);
    }
    this.pending.clear();
  }

  receive(chunk) {
    this.buffer = Buffer.concat([this.buffer, chunk]);
    for (;;) {
      const headerEnd = this.buffer.indexOf("\r\n\r\n");
      if (headerEnd < 0) {
        return;
      }
      const header = this.buffer.subarray(0, headerEnd).toString("ascii");
      const match = /Content-Length:\s*(\d+)/i.exec(header);
      if (!match) {
        this.log(`dropped malformed header: ${header}`);
        this.buffer = this.buffer.subarray(headerEnd + 4);
        continue;
      }
      const length = Number(match[1]);
      const start = headerEnd + 4;
      if (this.buffer.length < start + length) {
        return;
      }
      const body = this.buffer.subarray(start, start + length).toString("utf8");
      this.buffer = this.buffer.subarray(start + length);
      let message;
      try {
        message = JSON.parse(body);
      } catch (error) {
        this.log(`dropped invalid JSON: ${error.message}`);
        continue;
      }
      this.dispatch(message);
    }
  }

  dispatch(message) {
    if (message.method) {
      this.onMessage(message);
      return;
    }
    const request = this.pending.get(message.id);
    if (!request) {
      return;
    }
    this.pending.delete(message.id);
    if (message.error) {
      request.reject(new Error(message.error.message));
    } else {
      request.resolve(message.result);
    }
  }

  send(message) {
    if (this.dead || !this.child.stdin.writable) {
      return false;
    }
    const body = Buffer.from(JSON.stringify(message), "utf8");
    this.child.stdin.write(`Content-Length: ${body.length}\r\n\r\n`);
    this.child.stdin.write(body);
    return true;
  }

  notify(method, params) {
    this.send({ jsonrpc: RPC, method, params });
  }

  request(method, params) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const failure = new Error("Verity language server is not running");
      if (this.dead) {
        reject(failure);
        return;
      }
      this.pending.set(id, { resolve, reject });
      if (!this.send({ jsonrpc: RPC, id, method, params })) {
        this.pending.delete(id);
        reject(failure);
      }
    });
  }
}

/** One language server process plus the VS Code objects it feeds. */
class Session {
  constructor() {
    this.output = vscode.window.createOutputChannel("Verity");
    this.diagnostics = vscode.languages.createDiagnosticCollection(LANGUAGE_ID);
    this.connection = null;
    this.child = null;
    this.ready = null;
    this.initialized = false;
    this.opened = new Set();
    this.warned = false;
    this.formatWarned = false;
  }

  /** Start the server (again) and initialize it. */
  start() {
    const config = vscode.workspace.getConfiguration("verity");
    const executable = config.get("lsp.executable", "verity");
    const args = config.get("lsp.args", ["lsp"]);
    this.log(`starting ${executable} ${args.join(" ")}`);

    let child;
    try {
      child = cp.spawn(executable, args, {
        stdio: ["pipe", "pipe", "pipe"],
        windowsHide: true,
      });
    } catch (error) {
      this.reportStartupFailure(executable, error);
      return Promise.resolve();
    }

    this.child = child;
    this.initialized = false;
    this.formatWarned = false;
    this.opened.clear();
    child.stderr.on("data", (chunk) => this.output.append(chunk.toString()));

    const connection = new Connection(
      child,
      (message) => this.receive(message),
      (line) => this.log(line)
    );
    this.connection = connection;

    child.on("error", (error) => {
      // A spawn failure (ENOENT for a wrong `verity.lsp.executable`) never emits
      // `exit`, so the pending `initialize` has to be settled here or every
      // later hover and format request waits forever.
      connection.fail(error);
      this.forget(connection);
      this.reportStartupFailure(executable, error);
    });
    child.on("exit", (code) => {
      this.log(`server exited with ${code}`);
      this.forget(connection);
      this.diagnostics.clear();
    });

    this.ready = connection
      .request("initialize", this.initializeParams())
      .then((result) => {
        const capabilities = (result && result.capabilities) || {};
        this.log(
          `server ready: hover=${Boolean(capabilities.hoverProvider)} ` +
            `completion=${Boolean(capabilities.completionProvider)} ` +
            `definition=${Boolean(capabilities.definitionProvider)} ` +
            `outline=${Boolean(capabilities.documentSymbolProvider)} ` +
            `references=${Boolean(capabilities.referencesProvider)} ` +
            `formatting=${Boolean(capabilities.documentFormattingProvider)}`
        );
        this.initialized = true;
        connection.notify("initialized", {});
        for (const document of vscode.workspace.textDocuments) {
          this.open(document);
        }
      })
      .catch((error) => this.log(`initialize failed: ${error.message}`));
    return this.ready;
  }

  /** Drop the bookkeeping of a connection that can no longer answer. */
  forget(connection) {
    if (this.connection === connection) {
      this.connection = null;
      this.ready = null;
      this.initialized = false;
      this.opened.clear();
    }
  }

  initializeParams() {
    const folders = (vscode.workspace.workspaceFolders || []).map((folder) => ({
      uri: folder.uri.toString(),
      name: folder.name,
    }));
    return {
      processId: process.pid,
      clientInfo: { name: CLIENT_NAME, version: CLIENT_VERSION },
      rootUri: folders.length ? folders[0].uri : null,
      workspaceFolders: folders.length ? folders : null,
      capabilities: {
        textDocument: {
          synchronization: { dynamicRegistration: false },
          hover: { contentFormat: ["markdown"] },
          completion: {
            contextSupport: true,
            completionItem: {
              snippetSupport: false,
              documentationFormat: ["markdown"],
            },
          },
          definition: { linkSupport: false },
          documentSymbol: { hierarchicalDocumentSymbolSupport: true },
          references: { dynamicRegistration: false },
          formatting: { dynamicRegistration: false },
        },
        workspace: { workspaceFolders: true },
      },
    };
  }

  receive(message) {
    if (this.traceLevel() !== "off") {
      this.log(`<- ${JSON.stringify(message)}`);
    }
    if (message.method === "textDocument/publishDiagnostics") {
      this.publish(message.params);
    } else if (message.method === "window/showMessage") {
      const text = (message.params && message.params.message) || "";
      if (text) {
        vscode.window.showInformationMessage(text);
      }
    }
  }

  publish(params) {
    if (!params || !params.uri) {
      return;
    }
    const items = (params.diagnostics || []).map((item) => {
      const severity =
        SEVERITIES.get(item.severity) ?? vscode.DiagnosticSeverity.Error;
      const diagnostic = new vscode.Diagnostic(
        toRange(item.range),
        item.message,
        severity
      );
      diagnostic.source = item.source || "verity";
      if (item.code !== undefined && item.code !== null) {
        diagnostic.code = item.code;
      }
      return diagnostic;
    });
    this.diagnostics.set(vscode.Uri.parse(params.uri), items);
  }

  /**
   * Send a notification once the server has finished its handshake.
   *
   * `verity lsp` only accepts document traffic after `initialize`, and VS Code
   * opens documents as soon as the language id is known, often before the
   * process has answered.  Queueing on `ready` keeps the ordering correct
   * without dropping the first diagnostics of a freshly opened file.
   * @returns {boolean} false when no usable connection exists.
   */
  notify(method, params) {
    const connection = this.connection;
    if (!connection) {
      return false;
    }
    const send = () => {
      if (this.connection === connection && this.initialized) {
        connection.notify(method, params);
      }
    };
    if (this.initialized) {
      send();
    } else if (this.ready) {
      this.ready.then(send, send);
    }
    return true;
  }

  open(document) {
    if (document.languageId !== LANGUAGE_ID) {
      return;
    }
    const uri = document.uri.toString();
    if (this.opened.has(uri)) {
      return;
    }
    const accepted = this.notify("textDocument/didOpen", {
      textDocument: {
        uri,
        languageId: LANGUAGE_ID,
        version: document.version,
        text: document.getText(),
      },
    });
    if (accepted) {
      this.opened.add(uri);
    }
  }

  change(event) {
    const document = event.document;
    if (document.languageId !== LANGUAGE_ID) {
      return;
    }
    this.notify("textDocument/didChange", {
      textDocument: {
        uri: document.uri.toString(),
        version: document.version,
      },
      contentChanges: [{ text: document.getText() }],
    });
  }

  close(document) {
    if (document.languageId !== LANGUAGE_ID) {
      return;
    }
    const uri = document.uri.toString();
    this.opened.delete(uri);
    this.diagnostics.delete(document.uri);
    this.notify("textDocument/didClose", { textDocument: { uri } });
  }

  async hover(document, position) {
    const connection = await this.connected();
    if (!connection) {
      return undefined;
    }
    try {
      const result = await connection.request("textDocument/hover", {
        textDocument: { uri: document.uri.toString() },
        position: { line: position.line, character: position.character },
      });
      if (!result || !result.contents) {
        return undefined;
      }
      const entries = Array.isArray(result.contents)
        ? result.contents
        : [result.contents];
      const contents = entries
        .map((entry) =>
          typeof entry === "string" ? entry : entry && entry.value
        )
        .filter((value) => typeof value === "string" && value.length > 0)
        .map((value) => new vscode.MarkdownString(value));
      if (!contents.length) {
        return undefined;
      }
      return new vscode.Hover(
        contents,
        result.range ? toRange(result.range) : undefined
      );
    } catch (error) {
      this.log(`hover failed: ${error.message}`);
      return undefined;
    }
  }

  /**
   * Answer a completion request with the items the server offered.
   *
   * The server decides what is in scope, so the client only converts: an item
   * keeps its label, its detail line and its kind (renumbered for VS Code).
   * An empty answer stays empty rather than becoming an error popup, because a
   * cursor in a position with nothing to offer is not a failure.
   */
  async completion(document, position) {
    const connection = await this.connected();
    if (!connection) {
      return undefined;
    }
    try {
      const result = await connection.request("textDocument/completion", {
        textDocument: { uri: document.uri.toString() },
        position: { line: position.line, character: position.character },
      });
      const entries = Array.isArray(result) ? result : result && result.items;
      if (!Array.isArray(entries)) {
        return undefined;
      }
      return entries.map((entry) => {
        const item = new vscode.CompletionItem(
          entry.label,
          COMPLETION_KINDS.get(entry.kind) ?? vscode.CompletionItemKind.Function
        );
        if (entry.detail) {
          item.detail = entry.detail;
        }
        return item;
      });
    } catch (error) {
      this.log(`completion failed: ${error.message}`);
      return undefined;
    }
  }

  /**
   * Turn a definition answer into the locations VS Code can jump to.
   *
   * The server answers with one location in the same buffer -- Verity modules are
   * closed -- and `null` when a name has no declaration to point at.
   */
  async definition(document, position) {
    const connection = await this.connected();
    if (!connection) {
      return undefined;
    }
    try {
      const result = await connection.request("textDocument/definition", {
        textDocument: { uri: document.uri.toString() },
        position: { line: position.line, character: position.character },
      });
      const entries = Array.isArray(result) ? result : result ? [result] : [];
      const locations = entries
        .filter((entry) => entry && entry.uri && entry.range)
        .map(
          (entry) =>
            new vscode.Location(
              vscode.Uri.parse(entry.uri),
              toRange(entry.range)
            )
        );
      return locations.length ? locations : undefined;
    } catch (error) {
      this.log(`definition failed: ${error.message}`);
      return undefined;
    }
  }

  /**
   * Answer an outline request with the symbols the server found.
   *
   * The answer is the nested form: a class arrives with its fields and its
   * methods as children, and the tree is what the Outline view and breadcrumbs
   * read.  A buffer with nothing in it -- empty, or still being typed -- has an
   * empty outline, which is not a failure worth reporting.
   */
  async documentSymbol(document) {
    const connection = await this.connected();
    if (!connection) {
      return [];
    }
    try {
      const result = await connection.request("textDocument/documentSymbol", {
        textDocument: { uri: document.uri.toString() },
      });
      if (!Array.isArray(result)) {
        return [];
      }
      return result.filter((symbol) => symbol && symbol.name).map(toSymbol);
    } catch (error) {
      this.log(`outline failed: ${error.message}`);
      return [];
    }
  }

  /**
   * Answer a find-all-references request with the locations the server found.
   *
   * `context.includeDeclaration` is forwarded rather than assumed: Shift+F12
   * sets it, and the server -- which resolves a reference with exactly the
   * rules a definition uses -- decides whether the declaration belongs in the
   * answer.  `undefined` means "nothing found", which the editor shows as such.
   */
  async references(document, position, context) {
    const connection = await this.connected();
    if (!connection) {
      return undefined;
    }
    try {
      const result = await connection.request("textDocument/references", {
        textDocument: { uri: document.uri.toString() },
        position: { line: position.line, character: position.character },
        context: {
          includeDeclaration: !context || context.includeDeclaration !== false,
        },
      });
      const entries = Array.isArray(result) ? result : [];
      const locations = entries
        .filter((entry) => entry && entry.uri && entry.range)
        .map(
          (entry) =>
            new vscode.Location(
              vscode.Uri.parse(entry.uri),
              toRange(entry.range)
            )
        );
      return locations.length ? locations : undefined;
    } catch (error) {
      this.log(`references failed: ${error.message}`);
      return undefined;
    }
  }

  async formatting(document, options) {
    const connection = await this.connected();
    if (!connection) {
      return [];
    }
    try {
      const edits = await connection.request("textDocument/formatting", {
        textDocument: { uri: document.uri.toString() },
        options: {
          tabSize: options.tabSize,
          insertSpaces: options.insertSpaces,
        },
      });
      if (!Array.isArray(edits)) {
        return [];
      }
      return edits.map((edit) =>
        vscode.TextEdit.replace(toRange(edit.range), edit.newText)
      );
    } catch (error) {
      this.log(`formatting failed: ${error.message}`);
      if (!this.formatWarned) {
        this.formatWarned = true;
        vscode.window.showWarningMessage(
          `Verity: formatting failed (${error.message}). ` +
            "See the Verity output channel for the server log."
        );
      }
      return [];
    }
  }

  async connected() {
    if (!this.connection) {
      return null;
    }
    if (this.ready) {
      await this.ready;
    }
    // The handshake may have failed: the connection is then either gone or
    // never initialized, and a request on it would only time out.
    return this.initialized ? this.connection : null;
  }

  configurationChanged(event) {
    if (event.affectsConfiguration("verity.lsp")) {
      this.restart();
    }
  }

  async restart() {
    await this.stop();
    this.diagnostics.clear();
    await this.start();
  }

  async stop() {
    const connection = this.connection;
    const child = this.child;
    this.connection = null;
    this.child = null;
    this.ready = null;
    this.initialized = false;
    this.opened.clear();
    if (!connection) {
      return;
    }
    await connection.request("shutdown", {}).catch(() => undefined);
    connection.notify("exit", {});
    connection.fail(new Error("Verity language server stopped"));
    if (child && !child.killed) {
      setTimeout(() => child.kill(), 250);
    }
  }

  traceLevel() {
    return vscode.workspace.getConfiguration("verity").get("trace.server", "off");
  }

  log(line) {
    this.output.appendLine(`[verity] ${line}`);
  }

  reportStartupFailure(executable, error) {
    this.log(`cannot start '${executable}': ${error.message}`);
    if (this.warned) {
      return;
    }
    this.warned = true;
    vscode.window.showWarningMessage(
      `Verity: cannot start the language server '${executable}'. ` +
        "Install the CLI or set 'verity.lsp.executable' to its path."
    );
  }

  dispose() {
    this.stop().catch(() => undefined);
    this.diagnostics.dispose();
    this.output.dispose();
  }
}

let activeSession = null;

/**
 * Activate the extension: start the server and register every feature.
 * @param {vscode.ExtensionContext} context
 */
function activate(context) {
  const session = new Session();
  activeSession = session;
  context.subscriptions.push(session);

  // Every scheme: an unsaved `untitled:` buffer is checked just like a file.
  const selector = { language: LANGUAGE_ID };
  context.subscriptions.push(
    vscode.languages.registerHoverProvider(selector, {
      provideHover: (document, position) => session.hover(document, position),
    }),
    vscode.languages.registerCompletionItemProvider(
      selector,
      {
        provideCompletionItems: (document, position) =>
          session.completion(document, position),
      },
      "."
    ),
    vscode.languages.registerDefinitionProvider(selector, {
      provideDefinition: (document, position) =>
        session.definition(document, position),
    }),
    vscode.languages.registerDocumentSymbolProvider(selector, {
      provideDocumentSymbols: (document) => session.documentSymbol(document),
    }),
    vscode.languages.registerReferenceProvider(selector, {
      provideReferences: (document, position, context) =>
        session.references(document, position, context),
    }),
    vscode.languages.registerDocumentFormattingEditProvider(selector, {
      provideDocumentFormattingEdits: (document, options) =>
        session.formatting(document, options),
    }),
    vscode.workspace.onDidOpenTextDocument((document) => session.open(document)),
    vscode.workspace.onDidChangeTextDocument((event) => session.change(event)),
    vscode.workspace.onDidCloseTextDocument((document) =>
      session.close(document)
    ),
    vscode.workspace.onDidChangeConfiguration((event) =>
      session.configurationChanged(event)
    ),
    vscode.commands.registerCommand("verity.restartServer", () =>
      session.restart()
    ),
    vscode.commands.registerCommand("verity.showOutput", () =>
      session.output.show(true)
    )
  );

  session.start();
}

/** Deactivate the extension: shut the server down cleanly. */
function deactivate() {
  const session = activeSession;
  activeSession = null;
  return session ? session.stop() : undefined;
}

module.exports = { activate, deactivate };

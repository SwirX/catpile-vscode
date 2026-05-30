// client/extension.js - Catpile VSCode Extension

const vscode = require("vscode");
const { LanguageClient, TransportKind } = require("vscode-languageclient/node");
const path = require("path");
const { spawnSync } = require("child_process");

/** @type {LanguageClient | undefined} */
let client;
/** @type {vscode.OutputChannel} */
let output;

// ---------------------------------------------------------------------------
// Python resolution
// ---------------------------------------------------------------------------

function resolvePython() {
  const cfg = vscode.workspace.getConfiguration("catpile");
  const explicit = (cfg.get("pythonPath") || "").trim();

  // User set an explicit path - use it directly, no fallback
  if (explicit) {
    output.appendLine(`[catpile] pythonPath from settings: "${explicit}"`);
    return explicit;
  }

  // Try Python extension's selected interpreter
  try {
    const pyExt = vscode.extensions.getExtension("ms-python.python");
    if (pyExt && pyExt.isActive) {
      const execCmd = pyExt.exports?.settings?.getExecutionDetails?.()?.execCommand;
      if (Array.isArray(execCmd) && execCmd[0]) {
        output.appendLine(`[catpile] pythonPath from ms-python: "${execCmd[0]}"`);
        return execCmd[0];
      }
    }
  } catch (e) {
    output.appendLine(`[catpile] ms-python lookup failed: ${e}`);
  }

  // System fallback
  for (const c of ["python3", "python"]) {
    const r = spawnSync(c, ["--version"], { encoding: "utf8" });
    if (r.status === 0) {
      output.appendLine(`[catpile] pythonPath fallback: "${c}"`);
      return c;
    }
  }

  output.appendLine("[catpile] WARNING: could not find any python executable");
  return "python3";
}

function checkInstalled(python) {
  output.appendLine(`[catpile] checking: ${python} -c "import catpile"`);
  const r = spawnSync(python, ["-c", "import catpile; print(catpile.__file__)"], {
    encoding: "utf8",
    timeout: 10000,
  });
  output.appendLine(`[catpile] check stdout: ${r.stdout?.trim()}`);
  output.appendLine(`[catpile] check stderr: ${r.stderr?.trim()}`);
  output.appendLine(`[catpile] check status: ${r.status}  error: ${r.error}`);

  if (r.status === 0) return true;

  vscode.window
    .showWarningMessage(
      `Catpile not found in "${python}". LSP features unavailable. Run: pip install catpile`,
      "Open Settings"
    )
    .then((c) => {
      if (c === "Open Settings")
        vscode.commands.executeCommand("workbench.action.openSettings", "catpile.pythonPath");
    });
  return false;
}

// ---------------------------------------------------------------------------
// Client factory
// ---------------------------------------------------------------------------

function makeClient(context) {
  const python = resolvePython();
  if (!checkInstalled(python)) return null;

  const cfg = vscode.workspace.getConfiguration("catpile");
  const taste = cfg.get("taste", "indent");
  const scope = cfg.get("defaultScope", "local");
  const serverScript = context.asAbsolutePath(path.join("server", "run_lsp.py"));

  output.appendLine(`[catpile] server script : ${serverScript}`);
  output.appendLine(`[catpile] taste         : ${taste}`);
  output.appendLine(`[catpile] defaultScope  : ${scope}`);

  // Verify the server script actually exists
  const fs = require("fs");
  if (!fs.existsSync(serverScript)) {
    output.appendLine(`[catpile] ERROR: server script not found at ${serverScript}`);
    vscode.window.showErrorMessage(`Catpile: server script not found at ${serverScript}`);
    return null;
  }
  output.appendLine(`[catpile] server script exists: yes`);

  // Dry-run: spawn python with the script and --help to confirm it starts
  const dry = spawnSync(python, [serverScript, "--help"], { encoding: "utf8", timeout: 5000 });
  output.appendLine(`[catpile] dry-run status: ${dry.status}  error: ${dry.error}`);
  output.appendLine(`[catpile] dry-run stderr: ${dry.stderr?.trim()?.slice(0, 300)}`);

  /** @type {import("vscode-languageclient/node").ServerOptions} */
  const serverOptions = {
    run: {
      command: python,
      args: [serverScript, "--taste", taste, "--default-scope", scope],
      transport: TransportKind.stdio,
      options: { env: { ...process.env } },
    },
    debug: {
      command: python,
      args: [serverScript, "--taste", taste, "--default-scope", scope],
      transport: TransportKind.stdio,
      options: { env: { ...process.env } },
    },
  };

  /** @type {import("vscode-languageclient/node").LanguageClientOptions} */
  const clientOptions = {
    documentSelector: [{ scheme: "file", language: "catlang" }],
    synchronize: {
      fileEvents: [
        vscode.workspace.createFileSystemWatcher("**/*.cat"),
        vscode.workspace.createFileSystemWatcher("**/*.catui"),
      ],
    },
    outputChannel: output,
  };

  return new LanguageClient("catpile", "Catpile Language Server", serverOptions, clientOptions);
}

// ---------------------------------------------------------------------------
// Start / stop
// ---------------------------------------------------------------------------

async function startServer(context) {
  if (client) {
    try { await client.stop(); } catch (_) {}
    client = undefined;
  }

  output.appendLine("[catpile] ── starting server ──────────────────────────");
  const c = makeClient(context);
  if (!c) {
    output.appendLine("[catpile] makeClient returned null, aborting");
    return;
  }
  client = c;

  try {
    await client.start();
    output.appendLine("[catpile] server running ✓");
  } catch (err) {
    output.appendLine(`[catpile] client.start() threw: ${err}`);
    vscode.window.showErrorMessage(`Catpile LSP failed to start: ${err}`);
  }
}

// ---------------------------------------------------------------------------
// Activate / deactivate
// ---------------------------------------------------------------------------

async function activate(context) {
  output = vscode.window.createOutputChannel("Catpile");
  context.subscriptions.push(output);
  output.show(true); // reveal on activate so user sees it immediately

  context.subscriptions.push(
    vscode.commands.registerCommand("catpile.restartServer", async () => {
      output.appendLine("[catpile] restart requested");
      await startServer(context);
      vscode.window.showInformationMessage("Catpile: server restarted.");
    })
  );

  context.subscriptions.push(
    vscode.commands.registerCommand("catpile.showOutputChannel", () => output.show())
  );

  context.subscriptions.push(
    vscode.workspace.onDidChangeConfiguration(async (e) => {
      if (
        e.affectsConfiguration("catpile.taste") ||
        e.affectsConfiguration("catpile.defaultScope") ||
        e.affectsConfiguration("catpile.pythonPath")
      ) {
        output.appendLine("[catpile] config changed, restarting");
        await startServer(context);
      }
    })
  );

  await startServer(context);
}

async function deactivate() {
  if (client) await client.stop();
}

module.exports = { activate, deactivate };

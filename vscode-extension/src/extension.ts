import * as vscode from 'vscode';
import * as crypto from 'crypto';
import * as path from 'path';
import { BackendManager } from './backend/backendManager';
import { ConversationStore } from './run/conversationStore';
import { RunController } from './run/runController';
import { Logger } from './utils/logger';
import { AssistantViewProvider } from './views/assistantViewProvider';

let backend: BackendManager | undefined;

/** Returned from activate() for the extension-host integration tests. */
export interface KeystoneTestApi {
  backend: BackendManager;
  controller: RunController;
  provider: AssistantViewProvider;
}

/**
 * KeyStone: Claude Code and Codex, working together, in the sidebar.
 *
 * Activation wires four parts: the engine process (BackendManager), the
 * per-workspace history (ConversationStore), the run lifecycle
 * (RunController) and the sidebar webview (AssistantViewProvider).
 */
export function activate(context: vscode.ExtensionContext): KeystoneTestApi {
  Logger.initialize();
  Logger.info(`KeyStone ${context.extension.packageJSON.version ?? ''} activating`);

  backend = new BackendManager(context);
  const storagePath = context.storageUri?.fsPath;
  const folders = vscode.workspace.workspaceFolders;
  const projectKey = folders && folders[0] && (folders.length > 1 || vscode.workspace.workspaceFile)
    ? crypto.createHash('sha256').update(folders[0].uri.toString()).digest('hex')
    : null;
  const historyPath = storagePath && projectKey ? path.join(storagePath, projectKey) : storagePath;
  const store = new ConversationStore(historyPath ?? null, (m, e) => Logger.error(m, e));
  const controller = new RunController(backend, store);
  const provider = new AssistantViewProvider(context.extensionUri, controller, backend);

  context.subscriptions.push(
    backend,
    controller,
    provider,
    vscode.window.registerWebviewViewProvider(AssistantViewProvider.viewId, provider, {
      webviewOptions: { retainContextWhenHidden: true },
    }),
    vscode.commands.registerCommand('keystone.newConversation', () => {
      controller.newConversation();
      provider.reveal();
    }),
    vscode.commands.registerCommand('keystone.showHistory', () => {
      provider.reveal();
      provider.post({ type: 'showHistory', open: true });
    }),
    vscode.commands.registerCommand('keystone.stop', () => controller.stop()),
    vscode.commands.registerCommand('keystone.focus', () => {
      provider.reveal();
      provider.post({ type: 'focusComposer' });
    }),
    vscode.commands.registerCommand('keystone.showLogs', () => Logger.show()),
    vscode.commands.registerCommand('keystone.restartEngine', () => backend?.restart()),
    vscode.commands.registerCommand('keystone.refreshAgents', () => controller.refreshAgents(true)),
    vscode.commands.registerCommand('keystone.openSettings', () =>
      vscode.commands.executeCommand('workbench.action.openSettings', '@ext:keystone-ai.keystone-vscode-extension'),
    ),
    vscode.commands.registerCommand('keystone.connectClaude', () => controller.connectAgent('claude_code')),
    vscode.commands.registerCommand('keystone.connectCodex', () => controller.connectAgent('codex')),
  );

  void controller.initialize();
  return { backend, controller, provider };
}

export function deactivate(): void {
  // Closing the engine's stdin makes it cancel runs, stop agents and exit.
  backend?.dispose();
  backend = undefined;
}

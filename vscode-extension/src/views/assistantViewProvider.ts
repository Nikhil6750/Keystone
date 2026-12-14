import * as path from 'path';
import * as fs from 'fs/promises';
import * as vscode from 'vscode';
import { BackendManager } from '../backend/backendManager';
import { sanitizeReferences } from '../run/references';
import { RunController } from '../run/runController';
import { HostToWebview, WebviewToHost } from '../shared/protocol';
import { Logger } from '../utils/logger';
import { getWebviewHtml } from '../webview/getWebviewHtml';

const EXCLUDE_GLOB = '{**/node_modules/**,**/.git/**,**/.keystone/**,**/dist/**,**/build/**,**/.venv/**,**/__pycache__/**}';

/** The KeyStone sidebar: renders snapshots, forwards user intents. */
export class AssistantViewProvider implements vscode.WebviewViewProvider, vscode.Disposable {
  static readonly viewId = 'keystone.sidebarView';
  private view: vscode.WebviewView | null = null;
  private readonly disposables: vscode.Disposable[] = [];
  private pendingPost: NodeJS.Timeout | null = null;

  constructor(
    private readonly extensionUri: vscode.Uri,
    private readonly controller: RunController,
    private readonly backend: BackendManager,
  ) {
    this.disposables.push(controller.onDidChange(() => this.schedulePost()));
  }

  resolveWebviewView(view: vscode.WebviewView): void {
    this.view = view;
    view.webview.options = {
      enableScripts: true,
      localResourceRoots: [vscode.Uri.joinPath(this.extensionUri, 'webview', 'dist')],
    };
    view.webview.html = getWebviewHtml(view.webview, this.extensionUri);
    this.disposables.push(
      view.webview.onDidReceiveMessage((msg: WebviewToHost) => {
        this.handle(msg).catch((err) => Logger.error(`Webview message ${msg?.type} failed`, err));
      }),
      view.onDidChangeVisibility(() => {
        if (view.visible) {
          this.postSnapshot();
        }
      }),
      view.onDidDispose(() => {
        this.view = null;
      }),
    );
  }

  /** True once VS Code has resolved the sidebar webview. */
  get resolved(): boolean {
    return this.view !== null;
  }

  post(message: HostToWebview): void {
    void this.view?.webview.postMessage(message);
  }

  reveal(): void {
    void vscode.commands.executeCommand(`${AssistantViewProvider.viewId}.focus`);
  }

  private schedulePost(): void {
    if (this.pendingPost) {
      return;
    }
    // Coalesce bursts of engine events into one render (~20 fps max).
    this.pendingPost = setTimeout(() => {
      this.pendingPost = null;
      this.postSnapshot();
    }, 50);
  }

  postSnapshot(): void {
    if (this.view) {
      this.post({ type: 'snapshot', snapshot: this.controller.snapshot() });
    }
  }

  private async handle(msg: WebviewToHost): Promise<void> {
    if (!msg || typeof msg !== 'object' || typeof msg.type !== 'string') {
      return;
    }
    switch (msg.type) {
      case 'ready':
        this.postSnapshot();
        break;
      case 'send':
        if (typeof msg.text === 'string' && msg.text.length <= 4000) {
          await this.controller.send(msg.text, sanitizeReferences(msg.references));
        }
        break;
      case 'stop':
        await this.controller.stop();
        break;
      case 'newConversation':
        this.controller.newConversation();
        break;
      case 'openConversation':
        if (typeof msg.id === 'string') this.controller.openConversation(msg.id);
        break;
      case 'deleteConversation':
        if (typeof msg.id === 'string') this.controller.deleteConversation(msg.id);
        break;
      case 'connectAgent':
        if (msg.agent === 'claude_code' || msg.agent === 'codex') {
          this.controller.connectAgent(msg.agent);
        }
        break;
      case 'refreshAgents':
        await this.controller.refreshAgents(true);
        break;
      case 'retryEngine':
        await this.backend.restart();
        break;
      case 'openFile':
        await this.openWorkspaceFile(msg.path);
        break;
      case 'reviewChanges':
        await this.reviewChanges(msg.files);
        break;
      case 'retryFailed':
        if (typeof msg.runId === 'string') await this.controller.retryFailed(msg.runId);
        break;
      case 'applyPreservedBranch':
        if (typeof msg.branch === 'string') await this.controller.applyPreservedBranch(msg.branch);
        break;
      case 'workspaceAction':
        if (msg.action === 'init_git' || msg.action === 'initial_commit' || msg.action === 'open_root') {
          await this.controller.workspaceAction(msg.action);
        }
        break;
      case 'suggestReferences':
        this.post({
          type: 'referenceSuggestions',
          requestId: msg.requestId,
          items: await this.suggest(String(msg.query ?? '')),
        });
        break;
      case 'pickReferences':
        await this.pickReferences();
        break;
      case 'openSettings':
        await vscode.commands.executeCommand('workbench.action.openSettings', '@ext:keystone-ai.keystone-vscode-extension');
        break;
      case 'showLogs':
        Logger.show();
        break;
      default:
        break;
    }
  }

  /** Resolve a workspace-relative path, refusing anything outside the folder. */
  private async resolveInWorkspace(relative: string): Promise<vscode.Uri | null> {
    const root = this.controller.workspaceRoot();
    if (!root || typeof relative !== 'string' || path.isAbsolute(relative)) {
      return null;
    }
    const full = path.resolve(root, relative);
    const rel = path.relative(root, full);
    if (!rel || rel === '..' || rel.startsWith(`..${path.sep}`) || path.isAbsolute(rel)) {
      return null;
    }
    try {
      const [realRoot, realFile] = await Promise.all([fs.realpath(root), fs.realpath(full)]);
      const actual = path.relative(realRoot, realFile);
      if (!actual || actual === '..' || actual.startsWith(`..${path.sep}`) || path.isAbsolute(actual)) {
        return null;
      }
      return vscode.Uri.file(realFile);
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code === 'ENOENT') {
        // Git can show a deleted file's diff without opening a live path.
        const parent = await fs.realpath(path.dirname(full)).catch(() => null);
        const realRoot = await fs.realpath(root).catch(() => null);
        if (parent && realRoot) {
          const actual = path.relative(realRoot, parent);
          if (actual !== '..' && !actual.startsWith(`..${path.sep}`) && !path.isAbsolute(actual)) {
            return vscode.Uri.file(full);
          }
        }
      }
      return null;
    }
  }

  private async openWorkspaceFile(relative: string): Promise<void> {
    const uri = await this.resolveInWorkspace(relative);
    if (!uri) {
      return;
    }
    try {
      await vscode.window.showTextDocument(uri, { preview: true });
    } catch {
      void vscode.window.showWarningMessage(`Cannot open ${relative} (it may have been deleted).`);
    }
  }

  /** Show applied changes as diffs against HEAD via the built-in Git extension. */
  private async reviewChanges(files: string[]): Promise<void> {
    await vscode.commands.executeCommand('workbench.view.scm');
    const resolved = await Promise.all(
      (Array.isArray(files) ? files : []).slice(0, 10).map((f) => this.resolveInWorkspace(f)),
    );
    const uris = resolved.filter((u): u is vscode.Uri => u !== null);
    for (const uri of uris) {
      try {
        await vscode.commands.executeCommand('git.openChange', uri);
      } catch {
        await vscode.window.showTextDocument(uri, { preview: false }).then(undefined, () => undefined);
      }
    }
  }

  private async suggest(query: string): Promise<string[]> {
    const root = this.controller.workspaceRoot();
    if (!root) {
      return [];
    }
    const cleaned = query.replace(/[^A-Za-z0-9._\-/]/g, '').slice(0, 80);
    const pattern = cleaned ? `**/*${cleaned}*` : '**/*';
    const folder = vscode.workspace.getWorkspaceFolder(vscode.Uri.file(root));
    const include = folder ? new vscode.RelativePattern(folder, pattern) : pattern;
    const found = await vscode.workspace.findFiles(include, EXCLUDE_GLOB, 30);
    return found
      .map((u) => path.relative(root, u.fsPath).split(path.sep).join('/'))
      .filter((p) => p && !p.startsWith('..'))
      .sort((a, b) => a.length - b.length)
      .slice(0, 12);
  }

  private async pickReferences(): Promise<void> {
    const root = this.controller.workspaceRoot();
    if (!root) {
      return;
    }
    const picked = await vscode.window.showOpenDialog({
      canSelectFiles: true,
      canSelectFolders: true,
      canSelectMany: true,
      defaultUri: vscode.Uri.file(root),
      openLabel: 'Reference in KeyStone',
    });
    const items = (picked ?? [])
      .map((u) => path.relative(root, u.fsPath).split(path.sep).join('/'))
      .filter((p) => p && !p.startsWith('..') && !path.isAbsolute(p));
    if (items.length) {
      this.post({ type: 'referenceSuggestions', requestId: -1, items });
    }
  }

  dispose(): void {
    if (this.pendingPost) {
      clearTimeout(this.pendingPost);
    }
    for (const d of this.disposables) {
      d.dispose();
    }
  }
}

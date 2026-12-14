import * as path from 'path';
import * as vscode from 'vscode';
import { ApiError } from '../backend/apiClient';
import { BackendManager } from '../backend/backendManager';
import {
  AgentId,
  AgentInfo,
  AppSnapshot,
  ConversationMessage,
  RunMessage,
  RunView,
  WorkspaceInfo,
} from '../shared/protocol';
import { Logger } from '../utils/logger';
import { buildConversationContext, buildRetryGoal } from './contextBuilder';
import { ConversationStore, newId } from './conversationStore';
import { applyDetails, applyEvent, EngineEvent, initialRun, isTerminal, RunDetails } from './runState';

const LOGIN_COMMANDS: Record<AgentId, string> = {
  claude_code: 'claude auth login',
  codex: 'codex login',
};

interface ActiveRun {
  messageId: string;
  runId: string | null;
  stream: { close: () => void } | null;
  stopRequested: boolean;
  detailsTimer: NodeJS.Timeout | null;
  persistTimer: NodeJS.Timeout | null;
  pollTimer: NodeJS.Timeout | null;
}

interface WorkspacePreflight {
  ok: boolean;
  state: WorkspaceInfo['state'];
  message: string;
  root: string | null;
  branch: string | null;
  dirty_count: number;
  action: WorkspaceInfo['action'];
  repository_root?: string | null;
}

interface StartRunResponse {
  execution_id: string;
  agents: string[];
  single_agent: boolean;
  unavailable_agents: { id: string; label: string; detail: string }[];
}

function nowIso(): string {
  return new Date().toISOString();
}

/**
 * The extension host's single source of truth: engine, agents, workspace,
 * conversations and live runs. The webview only renders `snapshot()`.
 */
export class RunController implements vscode.Disposable {
  private agents: AgentInfo[] = [];
  private workspace: WorkspaceInfo = {
    state: 'unknown',
    name: null,
    message: 'Checking workspace...',
    branch: null,
    dirtyCount: 0,
    action: null,
  };
  private active: ActiveRun | null = null;
  private readonly changeEmitter = new vscode.EventEmitter<void>();
  readonly onDidChange = this.changeEmitter.event;
  private readonly disposables: vscode.Disposable[] = [];
  private refreshingAgents: Promise<void> | null = null;
  private readonly projectFolder = vscode.workspace.workspaceFolders?.[0]?.uri;

  constructor(
    private readonly backend: BackendManager,
    private readonly store: ConversationStore,
  ) {
    this.markInterruptedRuns();
    this.disposables.push(
      backend.onDidChange((info) => {
        if (info.state === 'ready') {
          void this.refreshAgents(false);
          void this.refreshWorkspace();
        } else if (info.state !== 'starting' || this.active) {
          this.handleEngineLoss();
        }
        this.changed();
      }),
      vscode.workspace.onDidChangeWorkspaceFolders(() => void this.refreshWorkspace()),
      vscode.workspace.onDidChangeConfiguration((e) => {
        if (e.affectsConfiguration('keystone')) {
          this.changed();
        }
      }),
      vscode.window.onDidCloseTerminal((terminal) => {
        if (terminal.name.startsWith('KeyStone: ')) {
          void this.refreshAgents(true);
        }
      }),
    );
  }

  // ------------------------------------------------------------------ state

  private changed(): void {
    this.changeEmitter.fire();
  }

  get busy(): boolean {
    return this.active !== null;
  }

  workspaceRoot(): string | null {
    return this.projectFolder && vscode.workspace.getWorkspaceFolder(this.projectFolder)
      ? this.projectFolder.fsPath
      : null;
  }

  snapshot(): AppSnapshot {
    const config = vscode.workspace.getConfiguration('keystone');
    return {
      engine: this.backend.state,
      agents: this.agents,
      workspace: this.workspace,
      conversation: this.store.conversation,
      history: this.store.list(),
      busy: this.busy,
      settings: {
        agentMode: config.get<'auto' | 'claude_code' | 'codex'>('agents', 'auto'),
        runChecks: config.get<boolean>('runProjectChecks', true),
      },
    };
  }

  async initialize(): Promise<void> {
    await this.refreshWorkspace();
    await this.backend.ensureStarted();
  }

  async refreshAgents(force: boolean): Promise<void> {
    if (!this.backend.ready) {
      return;
    }
    if (this.refreshingAgents) {
      return this.refreshingAgents;
    }
    this.refreshingAgents = (async () => {
      try {
        const res = await this.backend.api.request<{ agents: AgentInfo[] }>(
          'GET',
          `/api/v1/assistant/agents${force ? '?refresh=true' : ''}`,
          undefined,
          90_000,
        );
        this.agents = res.agents;
      } catch (err) {
        Logger.error('Could not read agent status', err);
      } finally {
        this.refreshingAgents = null;
        this.changed();
      }
    })();
    return this.refreshingAgents;
  }

  async refreshWorkspace(): Promise<WorkspacePreflight | null> {
    const root = this.workspaceRoot();
    if (!root) {
      this.workspace = {
        state: 'none',
        name: null,
        message: 'Open a project folder to start.',
        branch: null,
        dirtyCount: 0,
        action: null,
      };
      this.changed();
      return null;
    }
    const name = path.basename(root);
    if (!this.backend.ready) {
      this.workspace = { ...this.workspace, name };
      this.changed();
      return null;
    }
    try {
      const pre = await this.backend.api.request<WorkspacePreflight>('POST', '/api/v1/assistant/workspace/preflight', {
        workspace_root: root,
      });
      this.workspace = {
        state: pre.state,
        name,
        message: pre.message,
        branch: pre.branch,
        dirtyCount: pre.dirty_count,
        action: pre.action,
      };
      this.changed();
      return pre;
    } catch (err) {
      Logger.error('Workspace check failed', err);
      this.workspace = { ...this.workspace, name, state: 'unknown', message: errorText(err) };
      this.changed();
      return null;
    }
  }

  // ------------------------------------------------------------ messages

  private appendNotice(text: string, tone: 'info' | 'warning' | 'error'): void {
    this.store.append({ role: 'notice', id: newId(), tone, text, at: nowIso() });
    this.changed();
  }

  private runMessage(): RunMessage | null {
    if (!this.active) {
      return null;
    }
    const msg = this.store.conversation.messages.find((m) => m.id === this.active!.messageId);
    return msg && msg.role === 'run' ? msg : null;
  }

  private updateRun(mutator: (run: RunView) => void, persistNow = false): void {
    const msg = this.runMessage();
    if (!msg) {
      return;
    }
    mutator(msg.run);
    if (persistNow) {
      this.store.update(msg, true);
    } else {
      this.store.update(msg, false);
      this.schedulePersist();
    }
    this.changed();
  }

  private schedulePersist(): void {
    const active = this.active;
    if (!active || active.persistTimer) {
      return;
    }
    active.persistTimer = setTimeout(() => {
      active.persistTimer = null;
      this.store.save();
    }, 2000);
  }

  // ----------------------------------------------------------------- run

  /** Start a run. Ignored while another run is active (no duplicate submits). */
  async send(text: string, references: string[], goalOverride?: string): Promise<void> {
    const prompt = text.trim();
    if (!prompt || this.active) {
      return;
    }
    const context = buildConversationContext(this.store.conversation);
    this.store.append({ role: 'user', id: newId(), text: prompt, references, at: nowIso() });

    const run = initialRun();
    const runMessage: ConversationMessage = { role: 'run', id: newId(), run };
    this.store.append(runMessage);
    this.active = {
      messageId: runMessage.id,
      runId: null,
      stream: null,
      stopRequested: false,
      detailsTimer: null,
      persistTimer: null,
      pollTimer: null,
    };
    this.changed();

    try {
      await this.backend.ensureStarted();
      if (!this.backend.ready) {
        throw new ApiError(
          `The KeyStone engine is not running. ${this.backend.state.message}${this.backend.state.hint ? ` ${this.backend.state.hint}` : ''}`,
          0,
          'ENGINE_NOT_RUNNING',
          null,
        );
      }
      const root = this.workspaceRoot();
      if (!root) {
        throw new ApiError('Open a project folder first. KeyStone works on the folder open in VS Code.', 0, 'NO_WORKSPACE', null);
      }
      const pre = await this.refreshWorkspace();
      if (pre && !pre.ok) {
        throw new ApiError(pre.message, 409, 'WORKSPACE_NOT_READY', null);
      }
      if (this.workspaceRoot() !== root) {
        throw new ApiError('The project folder changed. Reopen it before sending a request.', 409, 'WORKSPACE_CHANGED', null);
      }
      if (this.active?.stopRequested) {
        throw new ApiError('Stopped before the run started.', 0, 'CANCELLED', null);
      }
      const config = vscode.workspace.getConfiguration('keystone');
      const mode = config.get<string>('agents', 'auto');
      const response = await this.backend.api.request<StartRunResponse>('POST', '/api/v1/assistant/runs', {
        goal: (goalOverride ?? prompt).slice(0, 4000),
        workspace_root: root,
        conversation_context: context,
        references,
        agents: mode === 'claude_code' || mode === 'codex' ? [mode] : null,
        run_checks: config.get<boolean>('runProjectChecks', true),
      });
      const active = this.active;
      if (!active) {
        return;
      }
      active.runId = response.execution_id;
      this.updateRun((r) => {
        r.id = response.execution_id;
        r.agents = response.agents;
        r.singleAgent = response.single_agent;
        r.phase = 'planning';
        if (response.single_agent) {
          const other = response.unavailable_agents[0];
          r.unavailableNote =
            mode === 'claude_code' || mode === 'codex'
              ? `Single-agent mode: restricted to ${response.agents.map(labelOf).join(', ')} in settings.`
              : `Single-agent mode: ${other ? `${other.label} is unavailable (${other.detail})` : 'only one agent is available'}. All tasks run on ${response.agents.map(labelOf).join(', ')}.`;
        }
      }, true);
      if (active.stopRequested) {
        await this.requestCancel(response.execution_id);
      }
      this.followRun(response.execution_id);
    } catch (err) {
      const cancelled = err instanceof ApiError && err.code === 'CANCELLED';
      this.updateRun((r) => {
        r.phase = 'finished';
        r.finishedAt = nowIso();
        r.verdict = cancelled ? 'cancelled' : 'blocked';
        r.errorMessage = errorText(err);
      }, true);
      if (err instanceof ApiError && err.code === 'NO_AGENT_AVAILABLE') {
        void this.refreshAgents(false);
      }
      this.finishActive();
    }
  }

  private followRun(runId: string): void {
    const active = this.active;
    if (!active) {
      return;
    }
    let stream: ReturnType<typeof this.backend.api.stream>;
    try {
      stream = this.backend.api.stream(`/api/v1/orchestrations/${encodeURIComponent(runId)}/events`, (_type, data) => {
        if (this.active !== active || !data || typeof data !== 'object') {
          return;
        }
        const event = data as EngineEvent;
        this.updateRun((r) => applyEvent(r, event));
        if (/^(step|task|workflow|planning|verification|execution)\./.test(event.event_type)) {
          this.scheduleDetails(event.event_type.startsWith('execution.') ? 0 : 400);
        }
      });
    } catch (err) {
      Logger.error('Could not open the run event stream; polling instead', err);
      this.startPolling();
      return;
    }
    active.stream = stream;
    stream.done.then(
      () => this.scheduleDetails(0),
      (err) => {
        Logger.warn(`Run event stream ended with an error: ${errorText(err)}`);
        this.startPolling();
      },
    );
  }

  private startPolling(): void {
    const active = this.active;
    if (!active || active.pollTimer) {
      return;
    }
    active.pollTimer = setInterval(() => this.scheduleDetails(0), 2000);
  }

  private scheduleDetails(delay: number): void {
    const active = this.active;
    if (!active || !active.runId) {
      return;
    }
    if (active.detailsTimer) {
      if (delay > 0) {
        return;
      }
      clearTimeout(active.detailsTimer);
    }
    active.detailsTimer = setTimeout(() => {
      active.detailsTimer = null;
      void this.fetchDetails(active);
    }, delay);
  }

  private async fetchDetails(active: ActiveRun): Promise<void> {
    if (this.active !== active || !active.runId) {
      return;
    }
    try {
      const details = await this.backend.api.request<RunDetails>(
        'GET',
        `/api/v1/assistant/runs/${encodeURIComponent(active.runId)}`,
      );
      if (this.active !== active) {
        return;
      }
      const terminal = isTerminal(details);
      this.updateRun((r) => applyDetails(r, details), terminal);
      if (terminal) {
        this.finishActive();
        void this.refreshWorkspace();
        void this.refreshAgents(false);
      } else if (!active.stream && !active.pollTimer) {
        this.startPolling();
      }
    } catch (err) {
      Logger.warn(`Could not read run details: ${errorText(err)}`);
      if (err instanceof ApiError && err.status === 404) {
        this.updateRun((r) => {
          r.phase = 'finished';
          r.finishedAt = nowIso();
          r.verdict = 'failed';
          r.errorMessage = 'The engine no longer knows this run (it was restarted).';
        }, true);
        this.finishActive();
      } else if (!active.pollTimer) {
        this.startPolling();
      }
    }
  }

  private finishActive(): void {
    const active = this.active;
    if (!active) {
      return;
    }
    active.stream?.close();
    for (const timer of [active.detailsTimer, active.persistTimer]) {
      if (timer) {
        clearTimeout(timer);
      }
    }
    if (active.pollTimer) {
      clearInterval(active.pollTimer);
    }
    this.active = null;
    this.store.save();
    this.changed();
  }

  async stop(): Promise<void> {
    const active = this.active;
    if (!active) {
      return;
    }
    active.stopRequested = true;
    this.updateRun((r) => {
      r.activity.push({ at: nowIso(), text: 'Stopping: cancelling running agents...', taskKey: null, tone: 'warning' });
    });
    if (active.runId) {
      await this.requestCancel(active.runId);
      // The engine reports the terminal state through the stream/details.
      this.scheduleDetails(0);
    }
  }

  private async requestCancel(runId: string): Promise<void> {
    try {
      await this.backend.api.request('POST', `/api/v1/assistant/runs/${encodeURIComponent(runId)}/cancel`, {});
    } catch (err) {
      Logger.error('Cancel request failed', err);
      if (this.active?.runId !== runId) return;
      this.active.stopRequested = false;
      this.updateRun((r) => {
        r.activity.push({
          at: nowIso(),
          text: 'The engine did not confirm the stop request. You can try Stop again.',
          taskKey: null,
          tone: 'warning',
        });
      }, true);
      this.startPolling();
    }
  }

  private handleEngineLoss(): void {
    if (!this.active || this.backend.ready) {
      return;
    }
    this.updateRun((r) => {
      r.phase = 'finished';
      r.finishedAt = nowIso();
      r.verdict = 'failed';
      r.errorMessage =
        'The KeyStone engine stopped during this run, so it was interrupted. Your files were not changed by it; agent work may remain on a keystone/ branch.';
      for (const task of r.tasks) {
        if (!['completed', 'failed', 'skipped', 'cancelled'].includes(task.state)) {
          task.state = 'cancelled';
        }
      }
    }, true);
    this.finishActive();
  }

  /** Runs left unfinished by a previous window/extension session. */
  private markInterruptedRuns(): void {
    let touched = false;
    for (const message of this.store.conversation.messages) {
      if (message.role === 'run' && message.run.phase !== 'finished') {
        message.run.phase = 'finished';
        message.run.verdict = 'failed';
        message.run.finishedAt = message.run.finishedAt ?? nowIso();
        message.run.errorMessage = 'This run was interrupted when VS Code or the extension reloaded.';
        for (const task of message.run.tasks) {
          if (!['completed', 'failed', 'skipped', 'cancelled'].includes(task.state)) {
            task.state = 'cancelled';
          }
        }
        touched = true;
      }
    }
    if (touched) {
      this.store.save();
    }
  }

  // ------------------------------------------------------------- actions

  newConversation(): void {
    if (this.active) {
      void vscode.window.showInformationMessage('Stop the current run before starting a new conversation.');
      return;
    }
    this.store.startNew();
    this.changed();
  }

  openConversation(id: string): void {
    if (this.active) {
      void vscode.window.showInformationMessage('Stop the current run before switching conversations.');
      return;
    }
    if (this.store.open(id)) {
      this.markInterruptedRuns();
      this.changed();
    }
  }

  deleteConversation(id: string): void {
    if (this.active && this.store.conversation.id === id) {
      return;
    }
    this.store.delete(id);
    this.changed();
  }

  async retryFailed(runMessageId: string): Promise<void> {
    const messages = this.store.conversation.messages;
    const index = messages.findIndex((m) => m.role === 'run' && (m.run.id === runMessageId || m.id === runMessageId));
    if (index < 0) {
      return;
    }
    const runMsg = messages[index] as RunMessage;
    const prompt = [...messages.slice(0, index)].reverse().find((m) => m.role === 'user');
    const original = prompt && prompt.role === 'user' ? prompt.text : '';
    const references = prompt && prompt.role === 'user' ? prompt.references : [];
    await this.send('Retry the work that did not complete', references, buildRetryGoal(original, runMsg.run));
  }

  connectAgent(agent: AgentId): void {
    const info = this.agents.find((a) => a.id === agent);
    const label = info?.label ?? agent;
    if (info && !info.installed) {
      const terminal = vscode.window.createTerminal({ name: `KeyStone: install ${label}` });
      terminal.show();
      // Typed but not executed: installing software is the user's decision.
      terminal.sendText(info.install_hint ?? '', false);
      void vscode.window.showInformationMessage(
        `${label} is not installed. The install command is typed in the terminal; press Enter to run it, then sign in.`,
      );
      return;
    }
    const terminal = vscode.window.createTerminal({ name: `KeyStone: sign in to ${label}` });
    terminal.show();
    terminal.sendText(LOGIN_COMMANDS[agent], true);
    void vscode.window.showInformationMessage(
      `Complete the ${label} sign-in in the terminal. KeyStone rechecks automatically when you close that terminal.`,
    );
  }

  async workspaceAction(action: 'init_git' | 'initial_commit' | 'open_root'): Promise<void> {
    const root = this.workspaceRoot();
    if (!root) {
      return;
    }
    if (action === 'open_root') {
      const pre = await this.refreshWorkspace();
      const repoRoot = pre?.repository_root;
      if (repoRoot) {
        await vscode.commands.executeCommand('vscode.openFolder', vscode.Uri.file(repoRoot), { forceNewWindow: false });
      }
      return;
    }
    const isInit = action === 'init_git';
    const commitLabel = isInit ? 'Initialize and commit current files' : 'Create initial commit';
    const choices = isInit ? ['Initialize repository', commitLabel] : [commitLabel];
    const pick = await vscode.window.showWarningMessage(
      isInit
        ? `KeyStone isolates each agent in its own git worktree, so "${path.basename(root)}" must be a git repository. Initialize one now?`
        : `This repository has no commits yet. KeyStone needs one commit as a starting point. Commit the current files now?`,
      { modal: true, detail: 'This changes your project folder. Nothing is pushed anywhere.' },
      ...choices,
    );
    if (!pick) {
      return;
    }
    try {
      const status = await this.backend.api.request<{ ok: boolean; message: string }>('POST', '/api/v1/assistant/workspace/init', {
        workspace_root: root,
        initial_commit: pick === commitLabel,
      });
      this.appendNotice(status.message, status.ok ? 'info' : 'warning');
    } catch (err) {
      this.appendNotice(errorText(err), 'error');
    }
    await this.refreshWorkspace();
  }

  async applyPreservedBranch(branch: string): Promise<void> {
    const root = this.workspaceRoot();
    if (!root) {
      return;
    }
    const pick = await vscode.window.showWarningMessage(
      `Apply the unverified changes from ${branch} to your working tree?`,
      {
        modal: true,
        detail: 'These changes did not pass verification. They are applied as uncommitted edits you can review and undo; nothing is committed.',
      },
      'Apply changes',
    );
    if (pick !== 'Apply changes') {
      return;
    }
    try {
      const result = await this.backend.api.request<{ ok: boolean; message: string }>(
        'POST',
        '/api/v1/assistant/workspace/apply-branch',
        { workspace_root: root, branch },
      );
      this.appendNotice(result.message, result.ok ? 'info' : 'error');
      if (result.ok) {
        await vscode.commands.executeCommand('workbench.view.scm');
      }
    } catch (err) {
      this.appendNotice(errorText(err), 'error');
    }
  }

  dispose(): void {
    if (this.active) {
      this.active.stream?.close();
      this.finishActive();
    }
    for (const d of this.disposables) {
      d.dispose();
    }
    this.changeEmitter.dispose();
  }
}

function labelOf(id: string): string {
  return id === 'claude_code' ? 'Claude Code' : id === 'codex' ? 'Codex' : id;
}

export function errorText(err: unknown): string {
  if (err instanceof Error) {
    return err.message;
  }
  return String(err);
}

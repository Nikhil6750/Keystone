/**
 * Message protocol between the KeyStone extension host and its webview.
 *
 * This file is type-only and imported by both sides (the webview build
 * resolves it through a relative import), so the two can never drift.
 * The extension host owns every piece of state; the webview renders the
 * snapshots it receives and posts user intents back.
 */

export type AgentId = 'claude_code' | 'codex';

export type AgentState = 'ready' | 'signed_out' | 'not_installed' | 'limited' | 'error' | 'unknown';

export interface AgentInfo {
  id: AgentId;
  label: string;
  state: AgentState;
  detail: string;
  installed: boolean;
  version: string | null;
  authenticated: boolean | null;
  execution_verified?: boolean;
  action: 'install' | 'sign_in' | 'retry' | null;
  install_hint: string | null;
}

export type EngineState = 'starting' | 'ready' | 'error' | 'stopped';

export interface EngineInfo {
  state: EngineState;
  message: string;
  /** Recovery hint shown with an error, e.g. "Install Python 3.12+". */
  hint?: string;
}

export type WorkspaceState =
  | 'ready'
  | 'none'
  | 'not_found'
  | 'git_missing'
  | 'not_git'
  | 'not_root'
  | 'no_commits'
  | 'busy'
  | 'unknown';

export interface WorkspaceInfo {
  state: WorkspaceState;
  name: string | null;
  message: string;
  branch: string | null;
  dirtyCount: number;
  action: 'init_git' | 'initial_commit' | 'open_root' | null;
}

/** Real task states, derived only from backend workflow state and events. */
export type TaskState =
  | 'queued'
  | 'waiting'
  | 'running'
  | 'reviewing'
  | 'completed'
  | 'failed'
  | 'skipped'
  | 'cancelled';

export interface TaskView {
  key: string;
  title: string;
  kind: string | null;
  agent: string | null;
  plannedAgent: string | null;
  agents: string[];
  state: TaskState;
  waitingReason: string | null;
  dependsOn: string[];
  plannedFiles: string[];
  filesChanged: string[];
  instructions: string | null;
  acceptanceCriteria: string[];
  summary: string | null;
  error: string | null;
  attempts: number;
  rerouted: boolean;
}

export interface CheckView {
  name: string;
  command: string;
  status: string;
  exitCode: number | null;
  durationSeconds: number;
  outputTail: string;
}

export type RunPhase =
  | 'starting'
  | 'planning'
  | 'executing'
  | 'integrating'
  | 'verifying'
  | 'repairing'
  | 'finished';

/** completed = delivered and verified; partial = delivered with caveats. */
export type RunVerdict = 'completed' | 'partial' | 'failed' | 'cancelled' | 'blocked';

export interface ActivityEntry {
  at: string;
  text: string;
  taskKey: string | null;
  tone: 'info' | 'success' | 'warning' | 'error';
}

export interface RunView {
  id: string | null;
  phase: RunPhase;
  verdict: RunVerdict | null;
  startedAt: string;
  finishedAt: string | null;
  planner: string | null;
  agents: string[];
  singleAgent: boolean;
  unavailableNote: string | null;
  tasks: TaskView[];
  activity: ActivityEntry[];
  checks: CheckView[];
  filesApplied: string[];
  repairFiles: string[];
  preservedBranch: string | null;
  warnings: string[];
  errorMessage: string | null;
  issueCodes: string[];
  agentsUsed: string[];
}

export interface UserMessage {
  role: 'user';
  id: string;
  text: string;
  references: string[];
  at: string;
}

export interface RunMessage {
  role: 'run';
  id: string;
  run: RunView;
}

export interface NoticeMessage {
  role: 'notice';
  id: string;
  tone: 'info' | 'warning' | 'error';
  text: string;
  at: string;
}

export type ConversationMessage = UserMessage | RunMessage | NoticeMessage;

export interface ConversationSummary {
  id: string;
  title: string;
  updatedAt: string;
  messageCount: number;
}

export interface Conversation {
  id: string;
  title: string;
  createdAt: string;
  updatedAt: string;
  messages: ConversationMessage[];
}

export interface AppSnapshot {
  engine: EngineInfo;
  agents: AgentInfo[];
  workspace: WorkspaceInfo;
  conversation: Conversation;
  history: ConversationSummary[];
  busy: boolean;
  settings: { agentMode: 'auto' | 'claude_code' | 'codex'; runChecks: boolean };
}

// ---------------------------------------------------------------- messages

export type HostToWebview =
  | { type: 'snapshot'; snapshot: AppSnapshot }
  | { type: 'referenceSuggestions'; requestId: number; items: string[] }
  | { type: 'focusComposer' }
  | { type: 'showHistory'; open: boolean };

export type WebviewToHost =
  | { type: 'ready' }
  | { type: 'send'; text: string; references: string[] }
  | { type: 'stop' }
  | { type: 'newConversation' }
  | { type: 'openConversation'; id: string }
  | { type: 'deleteConversation'; id: string }
  | { type: 'connectAgent'; agent: AgentId }
  | { type: 'refreshAgents' }
  | { type: 'retryEngine' }
  | { type: 'openFile'; path: string }
  | { type: 'reviewChanges'; files: string[] }
  | { type: 'retryFailed'; runId: string }
  | { type: 'applyPreservedBranch'; branch: string }
  | { type: 'workspaceAction'; action: 'init_git' | 'initial_commit' | 'open_root' }
  | { type: 'suggestReferences'; requestId: number; query: string }
  | { type: 'pickReferences' }
  | { type: 'openSettings' }
  | { type: 'showLogs' };

import type { AgentInfo, AppSnapshot, RunView, TaskView } from '@shared/protocol';

export function agent(id: 'claude_code' | 'codex', state: AgentInfo['state'] = 'ready'): AgentInfo {
  return {
    id,
    label: id === 'claude_code' ? 'Claude Code' : 'Codex',
    state,
    detail: state === 'ready' ? 'Signed in (v1.0.0)' : 'Not signed in. Run the sign-in command.',
    installed: state !== 'not_installed',
    version: '1.0.0',
    authenticated: state === 'ready',
    action: state === 'signed_out' ? 'sign_in' : state === 'not_installed' ? 'install' : null,
    install_hint: 'npm install -g example',
  };
}

export function task(key: string, overrides: Partial<TaskView> = {}): TaskView {
  return {
    key,
    title: `Task ${key}`,
    kind: 'implement',
    agent: 'claude_code',
    plannedAgent: 'claude_code',
    agents: ['claude_code'],
    state: 'queued',
    waitingReason: null,
    dependsOn: [],
    plannedFiles: [],
    filesChanged: [],
    instructions: null,
    acceptanceCriteria: [],
    summary: null,
    error: null,
    attempts: 0,
    rerouted: false,
    ...overrides,
  };
}

export function run(overrides: Partial<RunView> = {}): RunView {
  return {
    id: 'run1',
    phase: 'executing',
    verdict: null,
    startedAt: '2026-01-01T00:00:00.000Z',
    finishedAt: null,
    planner: 'claude_code',
    agents: ['claude_code', 'codex'],
    singleAgent: false,
    unavailableNote: null,
    tasks: [],
    activity: [],
    checks: [],
    filesApplied: [],
    repairFiles: [],
    preservedBranch: null,
    warnings: [],
    errorMessage: null,
    issueCodes: [],
    agentsUsed: [],
    ...overrides,
  };
}

export function snapshot(overrides: Partial<AppSnapshot> = {}): AppSnapshot {
  return {
    engine: { state: 'ready', message: 'Engine running.' },
    agents: [agent('claude_code'), agent('codex')],
    workspace: { state: 'ready', name: 'demo', message: 'Ready.', branch: 'main', dirtyCount: 0, action: null },
    conversation: { id: 'c1', title: 'New conversation', createdAt: '', updatedAt: '', messages: [] },
    history: [],
    busy: false,
    settings: { agentMode: 'auto', runChecks: true },
    ...overrides,
  };
}

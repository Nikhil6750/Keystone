/**
 * Pure state transitions for one KeyStone run, built only from real engine
 * facts: SSE orchestration events and the `/assistant/runs/{id}` details.
 * No timers, no invented progress. Kept free of `vscode` imports so it can
 * be unit-tested directly.
 */
import { ActivityEntry, CheckView, RunVerdict, RunView, TaskState, TaskView } from '../shared/protocol';

export interface EngineEvent {
  event_type: string;
  timestamp?: string;
  phase?: string | null;
  status?: string | null;
  task_key?: string | null;
  agent_id?: string | null;
  message?: string | null;
  reason_category?: string | null;
  previous_agent_id?: string | null;
  new_agent_id?: string | null;
  verification_status?: string | null;
  safe_issue_codes?: string[];
}

export interface RunTaskDetails {
  key: string;
  title: string;
  agent: string | null;
  status: string;
  depends_on: string[];
  planned_files: string[];
  instructions: string | null;
  acceptance_criteria: string[];
  kind: string | null;
  planned_agent: string | null;
  attempts: number;
  agents: string[];
  summary?: string | null;
  error?: string | null;
  files_changed: string[];
}

export interface RunDetails {
  execution_id: string;
  job_status: string;
  error_summary: string | null;
  planner: string | null;
  tasks: RunTaskDetails[];
  outcome?: string;
  agents_used?: string[];
  warnings?: (string | null)[];
  issue_codes?: string[];
  files_applied?: string[];
  preserved_branch?: string | null;
  repair_files?: string[];
  checks?: {
    name: string;
    command: string;
    status: string;
    exit_code: number | null;
    duration_seconds: number;
    output_tail: string;
  }[];
}

export const AGENT_LABELS: Record<string, string> = {
  claude_code: 'Claude Code',
  codex: 'Codex',
  keystone: 'KeyStone',
};

export function agentLabel(id: string | null | undefined): string {
  if (!id) {
    return 'an agent';
  }
  return AGENT_LABELS[id] ?? id;
}

export function initialRun(startedAt: string = new Date().toISOString()): RunView {
  return {
    id: null,
    phase: 'starting',
    verdict: null,
    startedAt,
    finishedAt: null,
    planner: null,
    agents: [],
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
  };
}

function activity(run: RunView, text: string, tone: ActivityEntry['tone'] = 'info', taskKey: string | null = null, at?: string): void {
  run.activity.push({ at: at ?? new Date().toISOString(), text, taskKey, tone });
}

function findTask(run: RunView, key: string | null | undefined): TaskView | undefined {
  return key ? run.tasks.find((t) => t.key === key) : undefined;
}

function ensureTask(run: RunView, key: string, agent: string | null | undefined): TaskView {
  let task = findTask(run, key);
  if (!task) {
    task = {
      key,
      title: key,
      kind: null,
      agent: agent ?? null,
      plannedAgent: agent ?? null,
      agents: agent ? [agent] : [],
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
    };
    run.tasks.push(task);
  }
  return task;
}

const TERMINAL_TASK_STATES: TaskState[] = ['completed', 'failed', 'skipped', 'cancelled'];

function taskName(run: RunView, key: string | null | undefined): string {
  const task = findTask(run, key);
  return task && task.title !== task.key ? `"${task.title}"` : key ?? 'task';
}

/** Apply one orchestration event (mutates and returns `run`). */
export function applyEvent(run: RunView, event: EngineEvent): RunView {
  const at = event.timestamp;
  const key = event.task_key ?? null;
  switch (event.event_type) {
    case 'execution.started':
      run.phase = 'planning';
      break;
    case 'planning.started':
    case 'manager.started':
      if (run.phase === 'starting') {
        run.phase = 'planning';
      }
      break;
    case 'planning.completed':
      run.planner = event.status ?? run.planner;
      break;
    case 'workflow.created':
    case 'workflow.started':
      if (run.phase === 'planning' || run.phase === 'starting') {
        run.phase = 'executing';
      }
      break;
    case 'task.waiting': {
      if (key === 'repair') {
        break;
      }
      const task = ensureTask(run, key ?? '?', event.agent_id);
      if (TERMINAL_TASK_STATES.includes(task.state) || task.state === 'running' || task.state === 'reviewing') {
        break;
      }
      task.state = event.reason_category === 'concurrency_limit' ? 'queued' : 'waiting';
      task.waitingReason =
        event.reason_category === 'dependency'
          ? 'Waiting for dependency'
          : event.reason_category === 'agent_busy'
            ? `Waiting for ${agentLabel(event.agent_id)} to finish another task`
            : event.reason_category === 'concurrency_limit'
              ? 'Queued'
              : 'Waiting';
      break;
    }
    case 'step.started': {
      if (key === 'repair') {
        run.phase = 'repairing';
        activity(run, `${agentLabel(event.agent_id)} is fixing the failing project checks`, 'info', null, at);
        break;
      }
      run.phase = run.phase === 'planning' || run.phase === 'starting' ? 'executing' : run.phase;
      const task = ensureTask(run, key ?? '?', event.agent_id);
      task.state = task.kind === 'review' ? 'reviewing' : 'running';
      task.waitingReason = null;
      if (event.agent_id) {
        task.agent = event.agent_id;
        if (!task.agents.includes(event.agent_id)) {
          task.agents.push(event.agent_id);
        }
      }
      activity(run, `${agentLabel(event.agent_id)} started ${taskName(run, key)}`, 'info', key, at);
      break;
    }
    case 'step.completed': {
      if (key === 'repair') {
        activity(run, `${agentLabel(event.agent_id)} finished the repair`, 'success', null, at);
        break;
      }
      const task = ensureTask(run, key ?? '?', event.agent_id);
      task.state = 'completed';
      task.waitingReason = null;
      activity(run, `${agentLabel(event.agent_id ?? task.agent)} completed ${taskName(run, key)}`, 'success', key, at);
      break;
    }
    case 'step.failed': {
      if (key === 'repair') {
        activity(run, `Repair attempt failed${event.message ? `: ${event.message}` : ''}`, 'error', null, at);
        break;
      }
      const task = ensureTask(run, key ?? '?', event.agent_id);
      if (event.reason_category === 'cancelled') {
        task.state = 'cancelled';
      } else if (event.status === 'skipped') {
        task.state = 'skipped';
      } else {
        task.state = 'failed';
      }
      task.waitingReason = null;
      if (event.message) {
        task.error = event.message;
      }
      const verb = task.state === 'failed' ? 'failed' : task.state === 'cancelled' ? 'was cancelled' : 'was skipped';
      activity(
        run,
        `${taskName(run, key)} ${verb}${event.message && task.state === 'failed' ? `: ${event.message}` : ''}`,
        task.state === 'failed' ? 'error' : 'warning',
        key,
        at,
      );
      break;
    }
    case 'task.rerouted': {
      const task = ensureTask(run, key ?? '?', event.new_agent_id);
      task.rerouted = true;
      if (event.new_agent_id) {
        task.agent = event.new_agent_id;
      }
      activity(
        run,
        `Reassigned ${taskName(run, key)} from ${agentLabel(event.previous_agent_id)} to ${agentLabel(event.new_agent_id)}${
          event.reason_category ? ` (${event.reason_category.replace(/_/g, ' ')})` : ''
        }`,
        'warning',
        key,
        at,
      );
      break;
    }
    case 'agent.health_changed':
      activity(
        run,
        `${agentLabel(event.agent_id)} became unavailable${event.status ? ` (${event.status.replace(/_/g, ' ').toLowerCase()})` : ''}`,
        'warning',
        key,
        at,
      );
      break;
    case 'verification.started':
      if (event.phase === 'integration') {
        run.phase = 'verifying';
        activity(run, `Running project checks: ${event.message ?? ''}`.trim(), 'info', null, at);
      } else {
        run.phase = 'integrating';
        activity(run, 'Integrating and verifying task results', 'info', null, at);
      }
      break;
    case 'verification.completed':
      if (event.phase === 'integration') {
        const status = event.verification_status;
        activity(
          run,
          status === 'passed'
            ? 'Project checks passed'
            : status === 'not_run'
              ? 'No project checks could be run'
              : `Project checks failed${event.message ? `: ${event.message}` : ''}`,
          status === 'passed' ? 'success' : status === 'not_run' ? 'warning' : 'error',
          null,
          at,
        );
      }
      break;
    case 'recovery.started':
      activity(run, 'Retrying failed work', 'warning', key, at);
      break;
    case 'recovery.exhausted':
      activity(run, 'Retries exhausted', 'error', key, at);
      break;
    case 'integration.conflict':
      activity(
        run,
        event.message ? capitalize(event.message) : 'Integration conflict',
        'error',
        key,
        at,
      );
      break;
    case 'integration.completed':
      if (event.status === 'merged' && event.message) {
        activity(run, capitalize(event.message), 'success', null, at);
      }
      break;
    case 'execution.completed':
    case 'execution.failed':
    case 'execution.cancelled':
      run.phase = 'finished';
      break;
    default:
      break;
  }
  return run;
}

function capitalize(text: string): string {
  return text ? text[0].toUpperCase() + text.slice(1) : text;
}

function stateFromStatus(status: string, kind: string | null, current: TaskState): TaskState {
  switch (status) {
    case 'running':
    case 'retrying':
      return kind === 'review' ? 'reviewing' : 'running';
    case 'succeeded':
      return 'completed';
    case 'failed':
    case 'compensating':
    case 'compensated':
      return 'failed';
    case 'skipped':
      return current === 'cancelled' ? 'cancelled' : 'skipped';
    case 'cancelled':
      return 'cancelled';
    case 'pending':
    default:
      // Pending in the database: keep a live "waiting"/"queued" from events.
      return current === 'waiting' || current === 'queued' ? current : 'queued';
  }
}

/** Merge authoritative run details (tasks, final result). Mutates `run`. */
export function applyDetails(run: RunView, details: RunDetails): RunView {
  run.planner = details.planner ?? run.planner;
  const order: TaskView[] = [];
  for (const row of details.tasks) {
    const task = ensureTask(run, row.key, row.agent);
    task.title = row.title || row.key;
    task.kind = row.kind;
    task.plannedAgent = row.planned_agent ?? task.plannedAgent;
    task.agent = row.agent ?? task.agent;
    for (const agent of row.agents) {
      if (!task.agents.includes(agent)) {
        task.agents.push(agent);
      }
    }
    task.rerouted = task.rerouted || task.agents.length > 1;
    task.dependsOn = row.depends_on;
    task.plannedFiles = row.planned_files;
    task.instructions = row.instructions;
    task.acceptanceCriteria = row.acceptance_criteria;
    task.attempts = row.attempts;
    task.summary = row.summary ?? task.summary;
    task.error = row.error ?? (row.status === 'succeeded' ? null : task.error);
    task.filesChanged = row.files_changed;
    task.state = stateFromStatus(row.status, row.kind, task.state);
    if (!['waiting', 'queued'].includes(task.state)) {
      task.waitingReason = null;
    }
    order.push(task);
  }
  // Keep plan order; tasks only seen through events (none normally) go last.
  run.tasks = [...order, ...run.tasks.filter((t) => !order.includes(t))];
  if (run.tasks.length > 0 && (run.phase === 'starting' || run.phase === 'planning')) {
    run.phase = 'executing';
  }

  const terminal = ['completed', 'failed', 'cancelled'].includes(details.job_status);
  if (!terminal) {
    return run;
  }
  run.phase = 'finished';
  run.finishedAt = run.finishedAt ?? new Date().toISOString();
  run.agentsUsed = details.agents_used ?? run.agentsUsed;
  run.filesApplied = details.files_applied ?? [];
  run.repairFiles = details.repair_files ?? [];
  run.preservedBranch = details.preserved_branch ?? null;
  run.warnings = (details.warnings ?? []).filter((w): w is string => !!w);
  run.issueCodes = details.issue_codes ?? [];
  run.checks = (details.checks ?? []).map(
    (c): CheckView => ({
      name: c.name,
      command: c.command,
      status: c.status,
      exitCode: c.exit_code,
      durationSeconds: c.duration_seconds,
      outputTail: c.output_tail,
    }),
  );
  if (details.job_status === 'cancelled' || details.outcome === 'cancelled') {
    for (const task of run.tasks) {
      // The engine records an agent process killed by Stop as a failed
      // attempt whose error says it was cancelled: show it as Cancelled. A
      // task that genuinely failed before Stop keeps its Failed state.
      const killedByStop = task.state === 'failed' && /cancel/i.test(task.error ?? '');
      if (!TERMINAL_TASK_STATES.includes(task.state) || killedByStop) {
        task.state = 'cancelled';
        if (killedByStop) {
          task.error = null;
        }
      }
    }
  }
  run.verdict = verdictFor(details, run);
  run.errorMessage = run.verdict === 'completed' ? null : failureMessage(details, run);
  return run;
}

export function verdictFor(details: RunDetails, run: RunView): RunVerdict {
  if (details.job_status === 'cancelled' || details.outcome === 'cancelled') {
    return 'cancelled';
  }
  if (details.outcome === 'verified_success') {
    return 'completed';
  }
  const codes = details.issue_codes ?? [];
  if (
    details.outcome === 'no_eligible_route' ||
    details.outcome === 'human_review_required' ||
    codes.includes('ISOLATION_UNAVAILABLE')
  ) {
    return 'blocked';
  }
  const anyCompleted = run.tasks.some((t) => t.state === 'completed');
  if (anyCompleted && (details.preserved_branch || codes.includes('INTEGRATION_CHECKS_FAILED'))) {
    return 'partial';
  }
  return 'failed';
}

const ISSUE_MESSAGES: Record<string, string> = {
  INTEGRATION_CHECKS_FAILED: 'The combined changes did not pass the project checks, even after one repair attempt.',
  FINAL_INTEGRATION_FAILED:
    'The results could not be applied because files they touch were changed in your workspace during the run.',
  REQUIRED_TASKS_UNRESOLVED: 'Some required tasks did not complete.',
  ISOLATION_UNAVAILABLE: 'KeyStone could not create isolated workspaces for the agents.',
};

function failureMessage(details: RunDetails, run: RunView): string {
  if (run.verdict === 'cancelled') {
    return 'Stopped. Unfinished tasks were cancelled; your files were not changed by this run.';
  }
  for (const code of details.issue_codes ?? []) {
    if (ISSUE_MESSAGES[code]) {
      return ISSUE_MESSAGES[code];
    }
  }
  const failed = run.tasks.find((t) => t.state === 'failed' && t.error);
  if (failed) {
    return `${failed.title}: ${failed.error}`;
  }
  return details.error_summary ?? 'The run did not complete.';
}

/** Whether a details payload is terminal. */
export function isTerminal(details: RunDetails): boolean {
  return ['completed', 'failed', 'cancelled'].includes(details.job_status);
}

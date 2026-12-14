import type { RunView, TaskState, TaskView } from '@shared/protocol';

export const AGENT_LABELS: Record<string, string> = {
  claude_code: 'Claude Code',
  codex: 'Codex',
  keystone: 'KeyStone',
};

export function agentLabel(id: string | null | undefined): string {
  if (!id) {
    return 'Unassigned';
  }
  return AGENT_LABELS[id] ?? id;
}

const NUMBER_WORDS = ['zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten'];

export function countWord(n: number): string {
  return n >= 0 && n < NUMBER_WORDS.length ? NUMBER_WORDS[n] : String(n);
}

export function plural(n: number, word: string, pluralWord = `${word}s`): string {
  return `${n} ${n === 1 ? word : pluralWord}`;
}

export const TASK_STATE_LABEL: Record<TaskState, string> = {
  queued: 'Queued',
  waiting: 'Waiting',
  running: 'Running',
  reviewing: 'Reviewing',
  completed: 'Completed',
  failed: 'Failed',
  skipped: 'Skipped',
  cancelled: 'Cancelled',
};

export function taskStateLabel(task: TaskView): string {
  if (task.state === 'waiting' && task.waitingReason) {
    return task.waitingReason;
  }
  return TASK_STATE_LABEL[task.state];
}

export function isActiveState(state: TaskState): boolean {
  return state === 'running' || state === 'reviewing';
}

/** The agent a task is (or will be) executed by. */
export function taskAgent(task: TaskView): string {
  return task.agent ?? task.plannedAgent ?? 'unassigned';
}

/** Tasks grouped by executing agent, in first-appearance order. */
export function groupByAgent(tasks: TaskView[]): { agent: string; tasks: TaskView[] }[] {
  const groups: { agent: string; tasks: TaskView[] }[] = [];
  for (const task of tasks) {
    const agent = taskAgent(task);
    let group = groups.find((g) => g.agent === agent);
    if (!group) {
      group = { agent, tasks: [] };
      groups.push(group);
    }
    group.tasks.push(task);
  }
  return groups;
}

export function planIntro(run: RunView): string {
  const n = run.tasks.length;
  if (n === 0) {
    return '';
  }
  if (n === 1) {
    return 'This is a focused change, so I kept it as one task.';
  }
  return `I have divided this request into ${countWord(n)} tasks.`;
}

export function phaseLabel(run: RunView): string {
  switch (run.phase) {
    case 'starting':
      return 'Starting...';
    case 'planning':
      return 'Planning the work...';
    case 'executing': {
      const active = run.tasks.filter((t) => isActiveState(t.state)).length;
      return active > 0 ? `Working: ${plural(active, 'task')} running` : 'Working...';
    }
    case 'integrating':
      return 'Integrating results...';
    case 'verifying':
      return 'Running project checks...';
    case 'repairing':
      return 'Repairing failing checks...';
    case 'finished':
    default:
      return verdictLabel(run);
  }
}

export function verdictLabel(run: RunView): string {
  switch (run.verdict) {
    case 'completed':
      return run.checks.some((c) => c.status === 'passed') ? 'Completed and verified' : 'Completed';
    case 'partial':
      return 'Partially completed';
    case 'failed':
      return 'Failed';
    case 'cancelled':
      return 'Stopped';
    case 'blocked':
      return 'Could not start';
    default:
      return 'Finished';
  }
}

export function duration(startIso: string, endIso: string | null): string {
  const start = Date.parse(startIso);
  const end = endIso ? Date.parse(endIso) : Date.now();
  if (Number.isNaN(start) || Number.isNaN(end) || end < start) {
    return '';
  }
  const seconds = Math.round((end - start) / 1000);
  if (seconds < 60) {
    return `${seconds}s`;
  }
  const minutes = Math.floor(seconds / 60);
  return `${minutes}m ${seconds % 60}s`;
}

export function timeOfDay(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

export function relativeDate(iso: string, now: number = Date.now()): string {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) {
    return '';
  }
  const minutes = Math.round((now - t) / 60000);
  if (minutes < 1) {
    return 'just now';
  }
  if (minutes < 60) {
    return `${minutes}m ago`;
  }
  const hours = Math.round(minutes / 60);
  if (hours < 24) {
    return `${hours}h ago`;
  }
  return new Date(t).toLocaleDateString();
}

/** Short summary text: first paragraph, bounded. */
export function shortSummary(text: string | null, max = 280): string | null {
  if (!text) {
    return null;
  }
  const first = text.trim().split(/\n\s*\n/)[0].replace(/\s+/g, ' ');
  return first.length > max ? `${first.slice(0, max - 1)}…` : first;
}

export function workPerAgent(run: RunView): string {
  const counts = new Map<string, number>();
  for (const task of run.tasks) {
    if (task.state === 'completed') {
      const agent = taskAgent(task);
      counts.set(agent, (counts.get(agent) ?? 0) + 1);
    }
  }
  return [...counts.entries()].map(([agent, n]) => `${agentLabel(agent)}: ${plural(n, 'task')}`).join(' · ');
}

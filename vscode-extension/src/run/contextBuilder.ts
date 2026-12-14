/**
 * Builds the bounded follow-up context sent with a new prompt: earlier
 * prompts and what each run actually did. Treated as data by the engine.
 * Pure; no `vscode` import.
 */
import { Conversation, RunView } from '../shared/protocol';
import { agentLabel } from './runState';

export const MAX_CONTEXT_CHARS = 8000;

function describeRun(run: RunView): string {
  const lines: string[] = [];
  lines.push(`Result: ${run.verdict ?? 'unfinished'}${run.errorMessage ? ` - ${run.errorMessage}` : ''}`);
  for (const task of run.tasks) {
    const files = task.filesChanged.length ? ` [files: ${task.filesChanged.slice(0, 12).join(', ')}]` : '';
    lines.push(`- ${task.title} (${agentLabel(task.agent)}, ${task.state})${files}`);
    if (task.state === 'failed' && task.error) {
      lines.push(`  error: ${task.error.slice(0, 300)}`);
    }
  }
  if (run.filesApplied.length) {
    lines.push(`Files applied to the workspace: ${run.filesApplied.slice(0, 30).join(', ')}`);
  }
  const failedChecks = run.checks.filter((c) => c.status === 'failed' || c.status === 'error');
  if (failedChecks.length) {
    lines.push(`Failing checks: ${failedChecks.map((c) => c.command).join('; ')}`);
  }
  if (run.preservedBranch) {
    lines.push(`Unapplied work preserved on branch ${run.preservedBranch}`);
  }
  return lines.join('\n');
}

/** Most recent exchanges first-trimmed so the newest always fit. */
export function buildConversationContext(conversation: Conversation, maxChars = MAX_CONTEXT_CHARS): string | null {
  const blocks: string[] = [];
  let pendingPrompt: string | null = null;
  for (const message of conversation.messages) {
    if (message.role === 'user') {
      if (pendingPrompt !== null) {
        blocks.push(`Request: ${pendingPrompt}`);
      }
      pendingPrompt = message.text;
    } else if (message.role === 'run') {
      blocks.push(`Request: ${pendingPrompt ?? '(unknown)'}\n${describeRun(message.run)}`);
      pendingPrompt = null;
    }
  }
  if (blocks.length === 0) {
    return null;
  }
  const kept: string[] = [];
  let size = 0;
  for (let i = blocks.length - 1; i >= 0; i--) {
    const block = blocks[i];
    if (size + block.length + 2 > maxChars) {
      if (kept.length === 0) {
        kept.unshift(block.slice(0, maxChars));
      }
      break;
    }
    kept.unshift(block);
    size += block.length + 2;
  }
  return kept.join('\n\n');
}

/** A retry prompt that re-runs only what failed last time. */
export function buildRetryGoal(originalPrompt: string, run: RunView): string {
  const failed = run.tasks.filter((t) => t.state !== 'completed');
  const list = failed
    .map((t) => `- ${t.title}${t.error ? ` (previous error: ${t.error.slice(0, 200)})` : ''}`)
    .join('\n');
  const goal = `Finish the remaining work from my previous request.\n\nOriginal request: ${originalPrompt}\n\nNot completed last time:\n${list || '- (see previous result)'}`;
  return goal.slice(0, 4000);
}

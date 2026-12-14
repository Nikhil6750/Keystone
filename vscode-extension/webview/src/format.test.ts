import { describe, expect, it } from 'vitest';
import { duration, groupByAgent, phaseLabel, planIntro, shortSummary, taskStateLabel, workPerAgent } from './format';
import { stageState } from './components/RunCard';
import { run, task } from './test/fixtures';

describe('format helpers', () => {
  it('describes the plan size in words', () => {
    expect(planIntro(run({ tasks: [task('T1')] }))).toMatch(/one task/);
    expect(planIntro(run({ tasks: [task('T1'), task('T2'), task('T3'), task('T4')] }))).toBe(
      'I have divided this request into four tasks.',
    );
    expect(planIntro(run())).toBe('');
  });

  it('groups tasks by the agent executing them, falling back to the planned agent', () => {
    const groups = groupByAgent([
      task('T1', { agent: 'claude_code' }),
      task('T2', { agent: null, plannedAgent: 'codex' }),
      task('T3', { agent: 'claude_code' }),
    ]);
    expect(groups.map((g) => [g.agent, g.tasks.map((t) => t.key)])).toEqual([
      ['claude_code', ['T1', 'T3']],
      ['codex', ['T2']],
    ]);
  });

  it('labels phases and verdicts from real state only', () => {
    expect(phaseLabel(run({ phase: 'planning' }))).toBe('Planning the work...');
    expect(phaseLabel(run({ phase: 'executing', tasks: [task('T1', { state: 'running' }), task('T2', { state: 'reviewing' })] }))).toBe(
      'Working: 2 tasks running',
    );
    expect(phaseLabel(run({ phase: 'finished', verdict: 'completed' }))).toBe('Completed');
    expect(
      phaseLabel(
        run({
          phase: 'finished',
          verdict: 'completed',
          checks: [{ name: 't', command: 'npm test', status: 'passed', exitCode: 0, durationSeconds: 1, outputTail: '' }],
        }),
      ),
    ).toBe('Completed and verified');
    expect(phaseLabel(run({ phase: 'finished', verdict: 'cancelled' }))).toBe('Stopped');
  });

  it('uses the waiting reason as the task label', () => {
    expect(taskStateLabel(task('T1', { state: 'waiting', waitingReason: 'Waiting for dependency' }))).toBe('Waiting for dependency');
    expect(taskStateLabel(task('T1', { state: 'failed' }))).toBe('Failed');
  });

  it('counts completed work per agent', () => {
    expect(
      workPerAgent(
        run({
          tasks: [
            task('T1', { state: 'completed' }),
            task('T2', { state: 'completed', agent: 'codex' }),
            task('T3', { state: 'failed', agent: 'codex' }),
          ],
        }),
      ),
    ).toBe('Claude Code: 1 task · Codex: 1 task');
  });

  it('formats durations and summaries', () => {
    expect(duration('2026-01-01T00:00:00Z', '2026-01-01T00:00:42Z')).toBe('42s');
    expect(duration('2026-01-01T00:00:00Z', '2026-01-01T00:02:03Z')).toBe('2m 3s');
    expect(shortSummary('First paragraph.\n\nSecond.')).toBe('First paragraph.');
    expect(shortSummary('x'.repeat(400))!.length).toBe(280);
  });

  it('derives KeyStone stage states without inventing progress', () => {
    expect(stageState(run({ phase: 'executing' }), 'integrate')).toBe('queued');
    expect(stageState(run({ phase: 'integrating' }), 'integrate')).toBe('running');
    expect(stageState(run({ phase: 'verifying' }), 'integrate')).toBe('completed');
    expect(stageState(run({ phase: 'verifying' }), 'verify')).toBe('running');
    const failedChecks = run({
      phase: 'finished',
      verdict: 'partial',
      checks: [{ name: 't', command: 'npm test', status: 'failed', exitCode: 1, durationSeconds: 1, outputTail: '' }],
    });
    expect(stageState(failedChecks, 'integrate')).toBe('completed');
    expect(stageState(failedChecks, 'verify')).toBe('failed');
    expect(stageState(run({ phase: 'finished', verdict: 'failed', issueCodes: ['FINAL_INTEGRATION_FAILED'] }), 'integrate')).toBe('failed');
    expect(stageState(run({ phase: 'finished', verdict: 'cancelled' }), 'verify')).toBe('cancelled');
  });
});

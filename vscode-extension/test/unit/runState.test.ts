import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { applyDetails, applyEvent, initialRun, RunDetails, RunTaskDetails, verdictFor } from '../../src/run/runState';

function row(key: string, overrides: Partial<RunTaskDetails> = {}): RunTaskDetails {
  return {
    key,
    title: `Task ${key}`,
    agent: 'claude_code',
    status: 'pending',
    depends_on: [],
    planned_files: [],
    instructions: null,
    acceptance_criteria: [],
    kind: 'implement',
    planned_agent: 'claude_code',
    attempts: 0,
    agents: ['claude_code'],
    files_changed: [],
    ...overrides,
  };
}

function details(overrides: Partial<RunDetails> = {}): RunDetails {
  return { execution_id: 'e1', job_status: 'running', error_summary: null, planner: 'claude_code', tasks: [], ...overrides };
}

describe('runState.applyEvent', () => {
  it('moves through planning and execution phases from real events', () => {
    const run = initialRun();
    applyEvent(run, { event_type: 'execution.started' });
    assert.equal(run.phase, 'planning');
    applyEvent(run, { event_type: 'planning.completed', status: 'codex' });
    assert.equal(run.planner, 'codex');
    applyEvent(run, { event_type: 'workflow.created' });
    assert.equal(run.phase, 'executing');
  });

  it('tracks waiting, running, completed and failed tasks', () => {
    const run = initialRun();
    applyDetails(run, details({ tasks: [row('T1'), row('T2', { agent: 'codex', depends_on: ['T1'] })] }));
    applyEvent(run, { event_type: 'task.waiting', task_key: 'T2', agent_id: 'codex', reason_category: 'dependency' });
    assert.equal(run.tasks[1].state, 'waiting');
    assert.equal(run.tasks[1].waitingReason, 'Waiting for dependency');
    applyEvent(run, { event_type: 'step.started', task_key: 'T1', agent_id: 'claude_code' });
    assert.equal(run.tasks[0].state, 'running');
    applyEvent(run, { event_type: 'step.completed', task_key: 'T1', agent_id: 'claude_code' });
    assert.equal(run.tasks[0].state, 'completed');
    applyEvent(run, { event_type: 'step.failed', task_key: 'T2', agent_id: 'codex', message: 'tests failed' });
    assert.equal(run.tasks[1].state, 'failed');
    assert.equal(run.tasks[1].error, 'tests failed');
    assert.ok(run.activity.some((a) => a.tone === 'error' && a.text.includes('tests failed')));
  });

  it('marks review tasks as reviewing and cancelled steps as cancelled', () => {
    const run = initialRun();
    applyDetails(run, details({ tasks: [row('T1', { kind: 'review' }), row('T2')] }));
    applyEvent(run, { event_type: 'step.started', task_key: 'T1', agent_id: 'codex' });
    assert.equal(run.tasks[0].state, 'reviewing');
    applyEvent(run, { event_type: 'step.failed', task_key: 'T2', reason_category: 'cancelled', status: 'cancelled' });
    assert.equal(run.tasks[1].state, 'cancelled');
  });

  it('records reroutes and the integration/verification phases', () => {
    const run = initialRun();
    applyDetails(run, details({ tasks: [row('T1', { agent: 'codex' })] }));
    applyEvent(run, {
      event_type: 'task.rerouted',
      task_key: 'T1',
      previous_agent_id: 'codex',
      new_agent_id: 'claude_code',
      reason_category: 'quota_limited',
    });
    assert.equal(run.tasks[0].agent, 'claude_code');
    assert.equal(run.tasks[0].rerouted, true);
    assert.match(run.activity.at(-1)!.text, /Reassigned "Task T1" from Codex to Claude Code \(quota limited\)/);
    applyEvent(run, { event_type: 'verification.started' });
    assert.equal(run.phase, 'integrating');
    applyEvent(run, { event_type: 'verification.started', phase: 'integration', message: 'test, build' });
    assert.equal(run.phase, 'verifying');
    applyEvent(run, { event_type: 'step.started', task_key: 'repair', agent_id: 'codex' });
    assert.equal(run.phase, 'repairing');
    assert.equal(run.tasks.length, 1, 'the repair pass is not shown as a plan task');
  });

  it('does not regress a running task back to waiting', () => {
    const run = initialRun();
    applyDetails(run, details({ tasks: [row('T1')] }));
    applyEvent(run, { event_type: 'step.started', task_key: 'T1', agent_id: 'claude_code' });
    applyEvent(run, { event_type: 'task.waiting', task_key: 'T1', reason_category: 'agent_busy' });
    assert.equal(run.tasks[0].state, 'running');
  });
});

describe('runState.applyDetails', () => {
  it('produces a verified completion with files and checks', () => {
    const run = initialRun();
    applyDetails(
      run,
      details({
        job_status: 'completed',
        outcome: 'verified_success',
        tasks: [row('T1', { status: 'succeeded', files_changed: ['a.ts'], summary: 'did it' })],
        files_applied: ['a.ts'],
        checks: [{ name: 'test', command: 'npm run test', status: 'passed', exit_code: 0, duration_seconds: 1.2, output_tail: '' }],
        warnings: ['note', null],
      }),
    );
    assert.equal(run.phase, 'finished');
    assert.equal(run.verdict, 'completed');
    assert.equal(run.errorMessage, null);
    assert.deepEqual(run.filesApplied, ['a.ts']);
    assert.equal(run.checks[0].command, 'npm run test');
    assert.deepEqual(run.warnings, ['note']);
    assert.equal(run.tasks[0].summary, 'did it');
  });

  it('distinguishes partial, blocked, failed and cancelled results', () => {
    const partial = initialRun();
    applyDetails(
      partial,
      details({
        job_status: 'completed',
        outcome: 'verification_failed',
        issue_codes: ['INTEGRATION_CHECKS_FAILED'],
        preserved_branch: 'keystone/x/candidate',
        tasks: [row('T1', { status: 'succeeded' })],
      }),
    );
    assert.equal(partial.verdict, 'partial');
    assert.match(partial.errorMessage!, /project checks/);

    const blocked = initialRun();
    applyDetails(blocked, details({ job_status: 'completed', outcome: 'no_eligible_route', tasks: [] }));
    assert.equal(blocked.verdict, 'blocked');

    const failed = initialRun();
    applyDetails(
      failed,
      details({ job_status: 'completed', outcome: 'runtime_failure', tasks: [row('T1', { status: 'failed', error: 'boom' })] }),
    );
    assert.equal(failed.verdict, 'failed');
    assert.equal(failed.errorMessage, 'Task T1: boom');

    const cancelled = initialRun();
    applyDetails(
      cancelled,
      details({ job_status: 'cancelled', outcome: 'cancelled', tasks: [row('T1', { status: 'pending' }), row('T2', { status: 'succeeded' })] }),
    );
    assert.equal(cancelled.verdict, 'cancelled');
    assert.equal(cancelled.tasks[0].state, 'cancelled');
    assert.equal(cancelled.tasks[1].state, 'completed');

    // Seen in a real run: the agent killed by Stop is reported as a failed
    // attempt "execution was cancelled". It must read Cancelled, while a task
    // that failed for its own reason before Stop stays Failed.
    const stopped = initialRun();
    applyDetails(
      stopped,
      details({
        job_status: 'cancelled',
        outcome: 'cancelled',
        tasks: [row('T1', { status: 'failed', error: 'execution was cancelled' }), row('T2', { status: 'failed', error: 'boom' })],
      }),
    );
    assert.equal(stopped.tasks[0].state, 'cancelled');
    assert.equal(stopped.tasks[0].error, null);
    assert.equal(stopped.tasks[1].state, 'failed');
  });

  it('never reports success for a run whose engine outcome was not verified', () => {
    const run = initialRun();
    const d = details({ job_status: 'completed', outcome: 'recovery_exhausted', tasks: [row('T1', { status: 'succeeded' })] });
    applyDetails(run, d);
    assert.notEqual(verdictFor(d, run), 'completed');
  });

  it('keeps live waiting state while the database still says pending', () => {
    const run = initialRun();
    applyDetails(run, details({ tasks: [row('T1')] }));
    applyEvent(run, { event_type: 'task.waiting', task_key: 'T1', reason_category: 'dependency' });
    applyDetails(run, details({ tasks: [row('T1')] }));
    assert.equal(run.tasks[0].state, 'waiting');
    applyDetails(run, details({ tasks: [row('T1', { status: 'running' })] }));
    assert.equal(run.tasks[0].state, 'running');
    assert.equal(run.tasks[0].waitingReason, null);
  });

  it('merges recovery attempts by a different agent', () => {
    const run = initialRun();
    applyDetails(run, details({ tasks: [row('T1', { agent: 'claude_code', agents: ['codex', 'claude_code'], status: 'succeeded' })] }));
    assert.equal(run.tasks[0].rerouted, true);
    assert.deepEqual(run.tasks[0].agents, ['claude_code', 'codex']);
  });
});

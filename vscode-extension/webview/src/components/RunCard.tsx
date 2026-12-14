import { useState } from 'react';
import {
  AlertTriangle,
  Ban,
  Check,
  ChevronRight,
  Circle,
  CircleDashed,
  Clock,
  FileText,
  MinusCircle,
  X,
} from 'lucide-react';
import type { RunView, TaskState, TaskView } from '@shared/protocol';
import {
  agentLabel,
  duration,
  groupByAgent,
  isActiveState,
  phaseLabel,
  planIntro,
  shortSummary,
  taskStateLabel,
  timeOfDay,
  workPerAgent,
} from '../format';
import { post } from '../host';

function StateIcon({ state }: { state: TaskState }) {
  switch (state) {
    case 'running':
    case 'reviewing':
      return <span className="spinner small" aria-hidden="true" />;
    case 'completed':
      return <Check size={14} className="icon-ok" aria-hidden="true" />;
    case 'failed':
      return <X size={14} className="icon-error" aria-hidden="true" />;
    case 'cancelled':
      return <Ban size={13} className="icon-muted" aria-hidden="true" />;
    case 'skipped':
      return <MinusCircle size={13} className="icon-muted" aria-hidden="true" />;
    case 'waiting':
      return <Clock size={13} className="icon-muted" aria-hidden="true" />;
    case 'queued':
    default:
      return <Circle size={12} className="icon-muted" aria-hidden="true" />;
  }
}

function FileLink({ path }: { path: string }) {
  return (
    <button type="button" className="file-link" title={`Open ${path}`} aria-label={`Open ${path}`} onClick={() => post({ type: 'openFile', path })}>
      <FileText size={12} aria-hidden="true" />
      {path}
    </button>
  );
}

function TaskRow({ task, allTasks }: { task: TaskView; allTasks: TaskView[] }) {
  const [open, setOpen] = useState(false);
  const deps = task.dependsOn
    .map((key) => allTasks.find((t) => t.key === key)?.title ?? key)
    .filter(Boolean);
  return (
    <li className={`task state-${task.state}`}>
      <button type="button" className="task-row" aria-expanded={open} onClick={() => setOpen(!open)}>
        <ChevronRight size={12} className={`chevron${open ? ' open' : ''}`} aria-hidden="true" />
        <StateIcon state={task.state} />
        <span className="task-title">{task.title}</span>
        <span className={`task-state${isActiveState(task.state) ? ' active' : ''}`}>{taskStateLabel(task)}</span>
      </button>
      {open && (
        <div className="task-details">
          {task.instructions && <p className="task-instructions">{task.instructions}</p>}
          {task.acceptanceCriteria.length > 0 && (
            <div>
              <div className="label">Done when</div>
              <ul className="criteria">
                {task.acceptanceCriteria.map((c, i) => (
                  <li key={i}>{c}</li>
                ))}
              </ul>
            </div>
          )}
          {deps.length > 0 && (
            <div>
              <span className="label">After: </span>
              {deps.join(', ')}
            </div>
          )}
          {task.rerouted && (
            <div className="muted">Reassigned during the run ({task.agents.map(agentLabel).join(' → ')}).</div>
          )}
          {task.attempts > 1 && <div className="muted">{task.attempts} attempts</div>}
          {task.filesChanged.length > 0 ? (
            <div>
              <div className="label">Files changed</div>
              <div className="file-list">
                {task.filesChanged.map((f) => (
                  <FileLink key={f} path={f} />
                ))}
              </div>
            </div>
          ) : task.plannedFiles.length > 0 ? (
            <div>
              <div className="label">Planned files</div>
              <div className="muted">{task.plannedFiles.join(', ')}</div>
            </div>
          ) : null}
          {task.summary && (
            <div>
              <div className="label">{agentLabel(task.agent)} reported</div>
              <p className="task-summary">{task.summary}</p>
            </div>
          )}
          {task.error && <div className="task-error">{task.error}</div>}
        </div>
      )}
    </li>
  );
}

export function stageState(run: RunView, stage: 'integrate' | 'verify'): TaskState {
  const checksFailed = run.checks.some((c) => c.status === 'failed' || c.status === 'error');
  if (run.phase === 'finished') {
    if (stage === 'integrate') {
      if (run.issueCodes.includes('FINAL_INTEGRATION_FAILED')) {
        return 'failed';
      }
      if (run.verdict === 'completed' || run.filesApplied.length > 0 || run.checks.length > 0) {
        return 'completed';
      }
      return run.verdict === 'cancelled' ? 'cancelled' : 'skipped';
    }
    if (checksFailed) {
      return 'failed';
    }
    if (run.verdict === 'completed') {
      return 'completed';
    }
    return run.verdict === 'cancelled' ? 'cancelled' : 'skipped';
  }
  if (stage === 'integrate') {
    if (run.phase === 'integrating') {
      return 'running';
    }
    return run.phase === 'verifying' || run.phase === 'repairing' ? 'completed' : 'queued';
  }
  return run.phase === 'verifying' || run.phase === 'repairing' ? 'running' : 'queued';
}

function KeystoneStages({ run }: { run: RunView }) {
  const stages: { key: 'integrate' | 'verify'; title: string }[] = [
    { key: 'integrate', title: 'Integrate results' },
    { key: 'verify', title: 'Verify the combined result' },
  ];
  return (
    <div className="agent-group">
      <div className="agent-group-header keystone">KeyStone</div>
      <ul className="task-list">
        {stages.map((s) => {
          const state = stageState(run, s.key);
          return (
            <li key={s.key} className={`task state-${state}`}>
              <div className="task-row static">
                <span className="chevron-spacer" />
                <StateIcon state={state} />
                <span className="task-title">{s.title}</span>
                <span className={`task-state${isActiveState(state) ? ' active' : ''}`}>
                  {state === 'queued' ? 'Pending' : taskStateLabel({ state, waitingReason: null } as TaskView)}
                </span>
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function Activity({ run }: { run: RunView }) {
  if (run.activity.length === 0) {
    return null;
  }
  return (
    <details className="activity">
      <summary>Activity ({run.activity.length})</summary>
      <ol>
        {run.activity.map((entry, i) => (
          <li key={i} className={`tone-${entry.tone}`}>
            <span className="muted time">{timeOfDay(entry.at)}</span> {entry.text}
          </li>
        ))}
      </ol>
    </details>
  );
}

function Summary({ run }: { run: RunView }) {
  const completed = run.tasks.filter((t) => t.state === 'completed');
  const unfinished = run.tasks.filter((t) => t.state !== 'completed');
  const failedChecks = run.checks.filter((c) => c.status === 'failed' || c.status === 'error');
  const perAgent = workPerAgent(run);
  return (
    <div className="summary">
      {run.errorMessage && <div className={`summary-error verdict-${run.verdict}`}>{run.errorMessage}</div>}

      {completed.length > 0 && (
        <section>
          <div className="label">What was done{perAgent ? <span className="muted"> — {perAgent}</span> : null}</div>
          <ul className="done-list">
            {completed.map((t) => (
              <li key={t.key}>
                <strong>{t.title}</strong> <span className="muted">({agentLabel(t.agent)})</span>
                {shortSummary(t.summary) && <div className="muted">{shortSummary(t.summary)}</div>}
              </li>
            ))}
          </ul>
        </section>
      )}

      {run.filesApplied.length > 0 && (
        <section>
          <div className="label">Files changed in your workspace ({run.filesApplied.length})</div>
          <div className="file-list">
            {run.filesApplied.slice(0, 40).map((f) => (
              <FileLink key={f} path={f} />
            ))}
            {run.filesApplied.length > 40 && <span className="muted">and {run.filesApplied.length - 40} more</span>}
          </div>
        </section>
      )}

      {run.phase === 'finished' && run.verdict !== 'blocked' && (
        <section>
          <div className="label">Verification</div>
          {run.checks.length === 0 ? (
            <div className="muted">
              {run.verdict === 'completed'
                ? 'Each task was checked for real file changes and a clean merge. No project test, lint or build scripts were found to run.'
                : 'Project checks did not run.'}
            </div>
          ) : (
            <ul className="checks">
              {run.checks.map((c) => (
                <li key={c.name + c.command} className={`check status-${c.status}`}>
                  {c.status === 'passed' ? (
                    <Check size={13} className="icon-ok" />
                  ) : c.status === 'failed' || c.status === 'error' ? (
                    <X size={13} className="icon-error" />
                  ) : (
                    <CircleDashed size={13} className="icon-muted" />
                  )}
                  <code>{c.command}</code>
                  <span className="muted">
                    {c.status === 'skipped' ? 'skipped' : c.status}
                    {c.durationSeconds ? ` · ${c.durationSeconds.toFixed(1)}s` : ''}
                  </span>
                  {(c.status === 'failed' || c.status === 'error' || c.status === 'skipped') && c.outputTail && (
                    <details className="check-output">
                      <summary>Output</summary>
                      <pre>{c.outputTail}</pre>
                    </details>
                  )}
                </li>
              ))}
            </ul>
          )}
          {run.repairFiles.length > 0 && (
            <div className="muted">A repair pass changed: {run.repairFiles.join(', ')}</div>
          )}
        </section>
      )}

      {(unfinished.length > 0 || run.warnings.length > 0 || failedChecks.length > 0) && run.verdict !== 'completed' && (
        <section>
          <div className="label">Remaining issues</div>
          <ul className="issues">
            {unfinished.map((t) => (
              <li key={t.key}>
                <AlertTriangle size={12} className="icon-warn" /> {t.title}: {taskStateLabel(t).toLowerCase()}
                {t.error ? ` — ${t.error}` : ''}
              </li>
            ))}
            {run.warnings.slice(0, 5).map((w, i) => (
              <li key={`w${i}`} className="muted">
                {w}
              </li>
            ))}
          </ul>
        </section>
      )}
      {run.verdict === 'completed' && run.warnings.length > 0 && (
        <details className="activity">
          <summary>Notes ({run.warnings.length})</summary>
          <ul>
            {run.warnings.map((w, i) => (
              <li key={i} className="muted">
                {w}
              </li>
            ))}
          </ul>
        </details>
      )}
      {run.preservedBranch && (
        <div className="muted">
          The unapplied work is kept on branch <code>{run.preservedBranch}</code>; your files were not changed.
        </div>
      )}
    </div>
  );
}

function Actions({ run, busy }: { run: RunView; busy: boolean }) {
  if (run.phase !== 'finished') {
    return null;
  }
  const canRetry = run.verdict === 'failed' || run.verdict === 'partial' || run.verdict === 'cancelled';
  return (
    <div className="run-actions">
      {run.filesApplied.length > 0 && (
        <button type="button" className="btn primary" onClick={() => post({ type: 'reviewChanges', files: run.filesApplied })}>
          Review changes
        </button>
      )}
      {canRetry && run.id && run.tasks.length > 0 && (
        <button type="button" className="btn" disabled={busy} onClick={() => post({ type: 'retryFailed', runId: run.id! })}>
          Retry failed tasks
        </button>
      )}
      {run.preservedBranch && (
        <button
          type="button"
          className="btn"
          disabled={busy}
          onClick={() => post({ type: 'applyPreservedBranch', branch: run.preservedBranch! })}
        >
          Apply unverified changes…
        </button>
      )}
    </div>
  );
}

export function RunCard({ run, busy }: { run: RunView; busy: boolean }) {
  const active = run.phase !== 'finished';
  const groups = groupByAgent(run.tasks);
  const intro = planIntro(run);
  return (
    <div className={`run${active ? ' active' : ''} verdict-${run.verdict ?? 'none'}`} aria-live="polite">
      <div className="run-status">
        {active ? <span className="spinner" aria-hidden="true" /> : <VerdictIcon run={run} />}
        <span className="run-status-text">{phaseLabel(run)}</span>
        <span className="muted run-time">{duration(run.startedAt, run.finishedAt)}</span>
      </div>

      {run.unavailableNote && <div className="note warning">{run.unavailableNote}</div>}

      {run.tasks.length > 0 && (
        <div className="plan">
          <p className="plan-intro">
            {intro}
            {run.planner && run.planner !== 'keystone' && (
              <span className="muted"> Planned by {agentLabel(run.planner)}.</span>
            )}
          </p>
          {groups.map((group) => (
            <div key={group.agent} className="agent-group">
              <div className={`agent-group-header agent-${group.agent}`}>{agentLabel(group.agent)}</div>
              <ul className="task-list">
                {group.tasks.map((task) => (
                  <TaskRow key={task.key} task={task} allTasks={run.tasks} />
                ))}
              </ul>
            </div>
          ))}
          <KeystoneStages run={run} />
        </div>
      )}

      <Activity run={run} />
      {run.phase === 'finished' && <Summary run={run} />}
      <Actions run={run} busy={busy} />
    </div>
  );
}

function VerdictIcon({ run }: { run: RunView }) {
  switch (run.verdict) {
    case 'completed':
      return <Check size={15} className="icon-ok" aria-hidden="true" />;
    case 'partial':
      return <AlertTriangle size={14} className="icon-warn" aria-hidden="true" />;
    case 'cancelled':
      return <Ban size={14} className="icon-muted" aria-hidden="true" />;
    default:
      return <X size={15} className="icon-error" aria-hidden="true" />;
  }
}

import type { EngineInfo, WorkspaceInfo } from '@shared/protocol';
import { post } from '../host';

export function EngineBanner({ engine }: { engine: EngineInfo }) {
  if (engine.state === 'ready') {
    return null;
  }
  if (engine.state === 'starting' || engine.state === 'stopped') {
    return (
      <div className="banner info" role="status">
        <span className="spinner" aria-hidden="true" />
        <span>{engine.message}</span>
      </div>
    );
  }
  return (
    <div className="banner error" role="alert">
      <div>
        <strong>The KeyStone engine is not running.</strong> {engine.message}
        {engine.hint ? <div className="muted">{engine.hint}</div> : null}
      </div>
      <div className="banner-actions">
        <button type="button" className="btn primary" onClick={() => post({ type: 'retryEngine' })}>
          Retry
        </button>
        <button type="button" className="btn" onClick={() => post({ type: 'showLogs' })}>
          Show log
        </button>
      </div>
    </div>
  );
}

const ACTION_LABEL: Record<NonNullable<WorkspaceInfo['action']>, string> = {
  init_git: 'Initialize Git…',
  initial_commit: 'Create initial commit…',
  open_root: 'Open repository root',
};

export function WorkspaceBanner({ workspace }: { workspace: WorkspaceInfo }) {
  if (workspace.state === 'ready' || workspace.state === 'unknown') {
    return null;
  }
  return (
    <div className="banner warning" role="status">
      <div>{workspace.message}</div>
      {workspace.action && (
        <div className="banner-actions">
          <button
            type="button"
            className="btn primary"
            onClick={() => post({ type: 'workspaceAction', action: workspace.action! })}
          >
            {ACTION_LABEL[workspace.action]}
          </button>
        </div>
      )}
    </div>
  );
}

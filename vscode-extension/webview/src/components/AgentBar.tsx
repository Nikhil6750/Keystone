import { useState } from 'react';
import { RefreshCw } from 'lucide-react';
import type { AgentInfo, WorkspaceInfo } from '@shared/protocol';
import { post } from '../host';

const STATE_TEXT: Record<AgentInfo['state'], string> = {
  ready: 'Signed in',
  signed_out: 'Signed out',
  not_installed: 'Not installed',
  limited: 'Usage limited',
  error: 'Unavailable',
  unknown: 'Checking',
};

function statusText(agent: AgentInfo): string {
  return agent.state === 'ready' && agent.execution_verified ? 'Ready' : STATE_TEXT[agent.state];
}

interface Props {
  agents: AgentInfo[];
  workspace: WorkspaceInfo;
  engineReady: boolean;
}

/** Compact Claude Code / Codex indicators; click one for details and its action. */
export function AgentBar({ agents, workspace, engineReady }: Props) {
  const [openId, setOpenId] = useState<string | null>(null);
  const open = agents.find((a) => a.id === openId) ?? null;
  const list: AgentInfo[] =
    agents.length > 0
      ? agents
      : (['claude_code', 'codex'] as const).map((id) => ({
          id,
          label: id === 'claude_code' ? 'Claude Code' : 'Codex',
          state: 'unknown',
          detail: engineReady ? 'Checking...' : 'Waiting for the engine...',
          installed: false,
          version: null,
          authenticated: null,
          action: null,
          install_hint: null,
        }));

  return (
    <div className="agent-bar">
      <div className="agent-bar-row">
        {list.map((agent) => (
          <button
            key={agent.id}
            type="button"
            className={`agent-pill state-${agent.state}${openId === agent.id ? ' open' : ''}`}
            title={`${agent.label}: ${statusText(agent)}. ${agent.detail}`}
            aria-expanded={openId === agent.id}
            aria-label={`${agent.label}: ${statusText(agent)}`}
            onClick={() => setOpenId(openId === agent.id ? null : agent.id)}
          >
            <span className="dot" aria-hidden="true" />
            {agent.label}
          </button>
        ))}
        {workspace.name && (
          <span className="workspace-label" title={workspace.message}>
            {workspace.name}
            {workspace.branch ? <span className="muted"> · {workspace.branch}</span> : null}
          </span>
        )}
      </div>
      {open && (
        <div className="agent-detail" role="region" aria-label={`${open.label} status`}>
          <div className="agent-detail-text">
            <strong>{open.label}</strong> — {statusText(open)}
            <div className="muted">{open.detail}</div>
          </div>
          <div className="agent-detail-actions">
            {open.action === 'sign_in' && (
              <button type="button" className="btn primary" onClick={() => post({ type: 'connectAgent', agent: open.id })}>
                Sign in
              </button>
            )}
            {open.action === 'install' && (
              <button type="button" className="btn primary" onClick={() => post({ type: 'connectAgent', agent: open.id })}>
                Install
              </button>
            )}
            <button type="button" className="btn icon" title="Recheck" aria-label="Recheck agents" onClick={() => post({ type: 'refreshAgents' })}>
              <RefreshCw size={13} />
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

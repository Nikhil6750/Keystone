import { useEffect, useRef, useState } from 'react';
import type { AppSnapshot, ConversationMessage } from '@shared/protocol';
import { AgentBar } from './components/AgentBar';
import { EngineBanner, WorkspaceBanner } from './components/Banners';
import { Composer, ComposerHandle } from './components/Composer';
import { HistoryPanel } from './components/HistoryPanel';
import { RunCard } from './components/RunCard';
import { onHostMessage, post } from './host';
import './styles.css';

function EmptyState() {
  return (
    <div className="empty">
      <h1>KeyStone</h1>
      <p className="tagline">Claude Code and Codex, working together.</p>
      <p className="prompt">What would you like to build?</p>
    </div>
  );
}

function Message({ message, busy }: { message: ConversationMessage; busy: boolean }) {
  if (message.role === 'user') {
    return (
      <div className="msg user">
        <div className="bubble">{message.text}</div>
        {message.references.length > 0 && (
          <div className="msg-refs">
            {message.references.map((r) => (
              <button key={r} type="button" className="file-link" onClick={() => post({ type: 'openFile', path: r })}>
                @{r}
              </button>
            ))}
          </div>
        )}
      </div>
    );
  }
  if (message.role === 'notice') {
    return <div className={`note ${message.tone}`}>{message.text}</div>;
  }
  return <RunCard run={message.run} busy={busy} />;
}

function disabledReason(snapshot: AppSnapshot): string | null {
  if (snapshot.workspace.state === 'none') {
    return 'Open a project folder to start';
  }
  if (snapshot.engine.state === 'error') {
    return 'The KeyStone engine is not running';
  }
  if (snapshot.agents.length > 0 && !snapshot.agents.some((a) => a.state === 'ready')) {
    return 'Open an agent status for details';
  }
  return null;
}

export default function App() {
  const [snapshot, setSnapshot] = useState<AppSnapshot | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const composer = useRef<ComposerHandle>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const stickToBottom = useRef(true);

  useEffect(() => {
    const off = onHostMessage((message) => {
      switch (message.type) {
        case 'snapshot':
          setSnapshot(message.snapshot);
          break;
        case 'referenceSuggestions':
          if (message.requestId === -1) {
            composer.current?.addReferences(message.items);
          } else {
            composer.current?.showSuggestions(message.requestId, message.items);
          }
          break;
        case 'focusComposer':
          composer.current?.focus();
          break;
        case 'showHistory':
          setHistoryOpen(message.open);
          break;
      }
    });
    post({ type: 'ready' });
    return off;
  }, []);

  // Follow new output unless the user scrolled up to read.
  useEffect(() => {
    const el = scroller.current;
    if (el && stickToBottom.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [snapshot]);

  if (!snapshot) {
    return (
      <div className="app loading">
        <span className="spinner" aria-hidden="true" /> Loading KeyStone…
      </div>
    );
  }

  const messages = snapshot.conversation.messages;
  return (
    <div className="app">
      <AgentBar agents={snapshot.agents} workspace={snapshot.workspace} engineReady={snapshot.engine.state === 'ready'} />
      <EngineBanner engine={snapshot.engine} />
      <WorkspaceBanner workspace={snapshot.workspace} />
      {historyOpen && (
        <HistoryPanel
          history={snapshot.history}
          currentId={snapshot.conversation.id}
          busy={snapshot.busy}
          onClose={() => setHistoryOpen(false)}
        />
      )}
      <div
        className="messages"
        ref={scroller}
        onScroll={(e) => {
          const el = e.currentTarget;
          stickToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
        }}
      >
        {messages.length === 0 ? (
          <EmptyState />
        ) : (
          messages.map((m) => <Message key={m.id} message={m} busy={snapshot.busy} />)
        )}
      </div>
      <Composer ref={composer} busy={snapshot.busy} disabledReason={disabledReason(snapshot)} hasMessages={messages.length > 0} />
    </div>
  );
}

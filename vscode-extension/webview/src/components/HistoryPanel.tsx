import { Trash2, X } from 'lucide-react';
import type { ConversationSummary } from '@shared/protocol';
import { relativeDate } from '../format';
import { post } from '../host';

interface Props {
  history: ConversationSummary[];
  currentId: string;
  busy: boolean;
  onClose: () => void;
}

export function HistoryPanel({ history, currentId, busy, onClose }: Props) {
  return (
    <div className="history" role="dialog" aria-label="Conversation history">
      <div className="history-header">
        <span>History</span>
        <button type="button" className="btn icon" aria-label="Close history" onClick={onClose}>
          <X size={14} />
        </button>
      </div>
      {history.length === 0 ? (
        <div className="history-empty muted">No previous conversations in this workspace.</div>
      ) : (
        <ul className="history-list">
          {history.map((item) => (
            <li key={item.id} className={item.id === currentId ? 'current' : ''}>
              <button
                type="button"
                className="history-item"
                disabled={busy}
                onClick={() => {
                  post({ type: 'openConversation', id: item.id });
                  onClose();
                }}
              >
                <span className="history-title">{item.title}</span>
                <span className="muted">{relativeDate(item.updatedAt)}</span>
              </button>
              <button
                type="button"
                className="btn icon"
                aria-label={`Delete conversation ${item.title}`}
                disabled={busy && item.id === currentId}
                onClick={() => post({ type: 'deleteConversation', id: item.id })}
              >
                <Trash2 size={13} />
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

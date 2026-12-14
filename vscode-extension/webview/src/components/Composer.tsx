import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { ArrowUp, AtSign, Square, X } from 'lucide-react';
import { loadDraft, post, saveDraft } from '../host';

export interface ComposerHandle {
  focus: () => void;
  addReferences: (items: string[]) => void;
  showSuggestions: (requestId: number, items: string[]) => void;
}

interface Props {
  busy: boolean;
  disabledReason: string | null;
  hasMessages: boolean;
}

const MENTION_RE = /(^|\s)@([\w./-]*)$/;

/**
 * Multiline prompt input. Enter sends, Shift+Enter adds a newline, "@"
 * references a workspace file. While a run is active the send button
 * becomes Stop; a second submit is impossible until the run ends.
 */
export const Composer = forwardRef<ComposerHandle, Props>(function Composer({ busy, disabledReason, hasMessages }, ref) {
  const initial = useRef(loadDraft());
  const [text, setText] = useState(initial.current.text);
  const [references, setReferences] = useState<string[]>(initial.current.references);
  const [suggestions, setSuggestions] = useState<string[]>([]);
  const [highlight, setHighlight] = useState(0);
  const [submitting, setSubmitting] = useState(false);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const requestSeq = useRef(0);
  const composing = useRef(false);

  useEffect(() => {
    saveDraft({ text, references });
  }, [text, references]);

  // The host flips `busy` once the run is registered; release the local lock then.
  useEffect(() => {
    if (busy) {
      setSubmitting(false);
    }
  }, [busy]);
  useEffect(() => {
    if (!submitting) {
      return;
    }
    const timer = setTimeout(() => setSubmitting(false), 5000);
    return () => clearTimeout(timer);
  }, [submitting]);

  useEffect(() => {
    const el = textarea.current;
    if (el) {
      el.style.height = 'auto';
      el.style.height = `${Math.min(el.scrollHeight, 220)}px`;
    }
  }, [text]);

  const addReferences = (items: string[]) => {
    setReferences((current) => [...current, ...items.filter((i) => !current.includes(i))].slice(0, 50));
  };

  useImperativeHandle(ref, () => ({
    focus: () => textarea.current?.focus(),
    addReferences,
    showSuggestions: (requestId: number, items: string[]) => {
      if (requestId === requestSeq.current) {
        setSuggestions(items);
        setHighlight(0);
      }
    },
  }));

  const mentionQuery = (value: string, caret: number): string | null => {
    const match = MENTION_RE.exec(value.slice(0, caret));
    return match ? match[2] : null;
  };

  const onChange = (value: string, caret: number) => {
    setText(value);
    const query = mentionQuery(value, caret);
    if (query === null) {
      setSuggestions([]);
      return;
    }
    requestSeq.current += 1;
    post({ type: 'suggestReferences', requestId: requestSeq.current, query });
  };

  const pickSuggestion = (item: string) => {
    const el = textarea.current;
    const caret = el?.selectionStart ?? text.length;
    const before = text.slice(0, caret).replace(MENTION_RE, (_m, lead: string) => lead);
    const next = before + text.slice(caret);
    setText(next);
    addReferences([item]);
    setSuggestions([]);
    requestAnimationFrame(() => {
      el?.focus();
      el?.setSelectionRange(before.length, before.length);
    });
  };

  const canSend = !busy && !submitting && !disabledReason && text.trim().length > 0;

  const send = () => {
    if (!canSend) {
      return;
    }
    setSubmitting(true);
    post({ type: 'send', text: text.trim(), references });
    setText('');
    setReferences([]);
    setSuggestions([]);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (suggestions.length > 0) {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        const delta = event.key === 'ArrowDown' ? 1 : -1;
        setHighlight((h) => (h + delta + suggestions.length) % suggestions.length);
        return;
      }
      if (event.key === 'Enter' || event.key === 'Tab') {
        event.preventDefault();
        pickSuggestion(suggestions[highlight]);
        return;
      }
      if (event.key === 'Escape') {
        event.preventDefault();
        setSuggestions([]);
        return;
      }
    }
    if (event.key === 'Enter' && !event.shiftKey && !composing.current && !event.nativeEvent.isComposing) {
      event.preventDefault();
      send();
    }
  };

  const placeholder = disabledReason
    ? disabledReason
    : busy
      ? 'Working…'
      : hasMessages
        ? 'Ask a follow-up or describe the next change'
        : 'Describe what you want to build or change';

  return (
    <div className="composer">
      {suggestions.length > 0 && (
        <ul className="suggestions" role="listbox" aria-label="Workspace files">
          {suggestions.map((item, i) => (
            <li
              key={item}
              role="option"
              aria-selected={i === highlight}
              className={i === highlight ? 'highlight' : ''}
              onMouseDown={(e) => {
                e.preventDefault();
                pickSuggestion(item);
              }}
            >
              {item}
            </li>
          ))}
        </ul>
      )}
      {references.length > 0 && (
        <div className="chips" aria-label="Referenced files">
          {references.map((r) => (
            <span key={r} className="chip" title={r}>
              {r}
              <button
                type="button"
                aria-label={`Remove ${r}`}
                onClick={() => setReferences(references.filter((x) => x !== r))}
              >
                <X size={11} />
              </button>
            </span>
          ))}
        </div>
      )}
      <div className="composer-box">
        <textarea
          ref={textarea}
          rows={1}
          value={text}
          placeholder={placeholder}
          aria-label="Message KeyStone"
          onChange={(e) => onChange(e.target.value, e.target.selectionStart)}
          onKeyDown={onKeyDown}
          onCompositionStart={() => (composing.current = true)}
          onCompositionEnd={() => (composing.current = false)}
        />
        <div className="composer-actions">
          <button
            type="button"
            className="btn icon"
            title="Reference files or folders"
            aria-label="Reference files or folders"
            onClick={() => post({ type: 'pickReferences' })}
          >
            <AtSign size={14} />
          </button>
          {busy ? (
            <button type="button" className="btn stop" title="Stop" aria-label="Stop" onClick={() => post({ type: 'stop' })}>
              <Square size={12} fill="currentColor" />
            </button>
          ) : (
            <button
              type="button"
              className="btn send"
              title="Send (Enter)"
              aria-label="Send"
              disabled={!canSend}
              onClick={send}
            >
              <ArrowUp size={15} />
            </button>
          )}
        </div>
      </div>
    </div>
  );
});

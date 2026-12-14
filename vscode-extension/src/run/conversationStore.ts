import * as crypto from 'crypto';
import * as fs from 'fs';
import * as path from 'path';
import { Conversation, ConversationMessage, ConversationSummary } from '../shared/protocol';

const MAX_CONVERSATIONS = 50;
const MAX_ACTIVITY_PER_RUN = 300;

export function newId(): string {
  return crypto.randomBytes(8).toString('hex');
}

function now(): string {
  return new Date().toISOString();
}

export function emptyConversation(): Conversation {
  const at = now();
  return { id: newId(), title: 'New conversation', createdAt: at, updatedAt: at, messages: [] };
}

function titleFrom(text: string): string {
  const line = text.replace(/\s+/g, ' ').trim();
  return line.length > 60 ? `${line.slice(0, 57)}...` : line || 'New conversation';
}

/**
 * Local, per-workspace conversation history: one JSON file per
 * conversation under the extension's workspace storage. Nothing is sent
 * anywhere. With no folder open, history lives in memory only.
 */
export class ConversationStore {
  private readonly dir: string | null;
  private current: Conversation;
  private memory = new Map<string, Conversation>();

  constructor(
    storageDir: string | null,
    private readonly onError: (message: string, error: unknown) => void = () => undefined,
  ) {
    this.dir = storageDir ? path.join(storageDir, 'conversations') : null;
    if (this.dir) {
      fs.mkdirSync(this.dir, { recursive: true });
    }
    const latest = this.list()[0];
    this.current = (latest && this.load(latest.id)) || emptyConversation();
  }

  get conversation(): Conversation {
    return this.current;
  }

  private file(id: string): string | null {
    if (!this.dir || !/^[a-f0-9]{16}$/.test(id)) {
      return null;
    }
    return path.join(this.dir, `${id}.json`);
  }

  load(id: string): Conversation | null {
    const file = this.file(id);
    if (!file) {
      return this.memory.get(id) ?? null;
    }
    try {
      const parsed = JSON.parse(fs.readFileSync(file, 'utf8')) as Conversation;
      if (parsed && parsed.id === id && Array.isArray(parsed.messages)) {
        return parsed;
      }
    } catch {
      // missing or corrupt: treated as absent
    }
    return null;
  }

  list(): ConversationSummary[] {
    const items: Conversation[] = [];
    if (this.dir) {
      for (const name of safeReaddir(this.dir)) {
        const match = /^([a-f0-9]{16})\.json$/.exec(name);
        const conv = match ? this.load(match[1]) : null;
        if (conv) {
          items.push(conv);
        }
      }
    } else {
      items.push(...this.memory.values());
    }
    return items
      .filter((c) => c.messages.length > 0)
      .sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))
      .map((c) => ({ id: c.id, title: c.title, updatedAt: c.updatedAt, messageCount: c.messages.length }));
  }

  startNew(): Conversation {
    this.current = emptyConversation();
    return this.current;
  }

  open(id: string): Conversation | null {
    const conv = this.load(id);
    if (conv) {
      this.current = conv;
    }
    return conv;
  }

  delete(id: string): void {
    const file = this.file(id);
    if (file && fs.existsSync(file)) {
      fs.rmSync(file, { force: true });
    }
    this.memory.delete(id);
    if (this.current.id === id) {
      this.current = emptyConversation();
    }
  }

  append(message: ConversationMessage): void {
    if (this.current.messages.length === 0 && message.role === 'user') {
      this.current.title = titleFrom(message.text);
    }
    this.current.messages.push(message);
    this.save();
  }

  /** Replace a message by id (run messages are updated as the run advances). */
  update(message: ConversationMessage, persist = true): void {
    const index = this.current.messages.findIndex((m) => m.id === message.id);
    if (index >= 0) {
      this.current.messages[index] = message;
    }
    if (persist) {
      this.save();
    }
  }

  save(): void {
    this.current.updatedAt = now();
    for (const m of this.current.messages) {
      if (m.role === 'run' && m.run.activity.length > MAX_ACTIVITY_PER_RUN) {
        m.run.activity = m.run.activity.slice(-MAX_ACTIVITY_PER_RUN);
      }
    }
    const file = this.file(this.current.id);
    if (!file) {
      this.memory.set(this.current.id, this.current);
      return;
    }
    try {
      const tmp = `${file}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(this.current), 'utf8');
      fs.renameSync(tmp, file);
      this.prune();
    } catch (err) {
      this.onError('Could not save conversation history', err);
    }
  }

  private prune(): void {
    const all = this.list();
    for (const old of all.slice(MAX_CONVERSATIONS)) {
      const file = this.file(old.id);
      if (file) {
        fs.rmSync(file, { force: true });
      }
    }
  }
}

function safeReaddir(dir: string): string[] {
  try {
    return fs.readdirSync(dir);
  } catch {
    return [];
  }
}

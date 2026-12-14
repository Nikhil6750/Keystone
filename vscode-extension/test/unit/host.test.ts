import assert from 'node:assert/strict';
import * as fs from 'node:fs';
import * as http from 'node:http';
import * as os from 'node:os';
import * as path from 'node:path';
import { after, before, describe, it } from 'node:test';
import { ApiClient, ApiError, SseParser } from '../../src/backend/apiClient';
import { isSupportedVersion, parsePythonVersion } from '../../src/backend/pythonLocator';
import { buildConversationContext, buildRetryGoal } from '../../src/run/contextBuilder';
import { ConversationStore } from '../../src/run/conversationStore';
import { sanitizeReferences } from '../../src/run/references';
import { initialRun } from '../../src/run/runState';
import { Conversation } from '../../src/shared/protocol';

describe('SseParser', () => {
  it('parses framed events across chunk boundaries, ignoring comments', () => {
    const events: [string, unknown][] = [];
    const parser = new SseParser((type, data) => events.push([type, data]));
    parser.push('id: 1\nevent: step.started\ndata: {"task_key":');
    parser.push('"T1"}\n\n: heartbeat\n\n');
    parser.push('event: execution.completed\r\ndata: {"x":1}\r\n\r\n');
    assert.deepEqual(events, [
      ['step.started', { task_key: 'T1' }],
      ['execution.completed', { x: 1 }],
    ]);
  });
});

describe('pythonLocator', () => {
  it('parses versions and enforces the 3.12 minimum', () => {
    assert.deepEqual(parsePythonVersion('Python 3.13.3'), [3, 13, 3]);
    assert.equal(parsePythonVersion('not python'), null);
    assert.equal(isSupportedVersion([3, 12, 0]), true);
    assert.equal(isSupportedVersion([3, 11, 9]), false);
    assert.equal(isSupportedVersion([4, 0, 0]), true);
    assert.equal(isSupportedVersion(null), false);
  });
});

describe('sanitizeReferences', () => {
  it('keeps only unique relative in-workspace paths', () => {
    assert.deepEqual(
      sanitizeReferences(['src/a.ts', 'src\\b.ts', '../x', '/etc/passwd', 'C:/Windows', 'src/a.ts', 3, ' ', 'a/../../b']),
      ['src/a.ts', 'src/b.ts'],
    );
    assert.deepEqual(sanitizeReferences('nope'), []);
  });
});

describe('contextBuilder', () => {
  const conversation = (): Conversation => {
    const run = initialRun();
    run.verdict = 'partial';
    run.errorMessage = 'Checks failed.';
    run.tasks = [
      {
        key: 'T1', title: 'Add login form', kind: 'implement', agent: 'claude_code', plannedAgent: 'claude_code',
        agents: ['claude_code'], state: 'completed', waitingReason: null, dependsOn: [], plannedFiles: [],
        filesChanged: ['src/Login.tsx'], instructions: null, acceptanceCriteria: [], summary: null, error: null,
        attempts: 1, rerouted: false,
      },
      {
        key: 'T2', title: 'Add login tests', kind: 'test', agent: 'codex', plannedAgent: 'codex',
        agents: ['codex'], state: 'failed', waitingReason: null, dependsOn: ['T1'], plannedFiles: [],
        filesChanged: [], instructions: null, acceptanceCriteria: [], summary: null, error: 'assertion failed',
        attempts: 2, rerouted: false,
      },
    ];
    return {
      id: 'a'.repeat(16), title: 't', createdAt: '', updatedAt: '',
      messages: [
        { role: 'user', id: 'u1', text: 'Add a login page', references: [], at: '' },
        { role: 'run', id: 'r1', run },
      ],
    };
  };

  it('summarizes earlier requests and what actually happened', () => {
    const text = buildConversationContext(conversation())!;
    assert.match(text, /Request: Add a login page/);
    assert.match(text, /Add login form \(Claude Code, completed\) \[files: src\/Login.tsx\]/);
    assert.match(text, /error: assertion failed/);
    assert.equal(buildConversationContext({ ...conversation(), messages: [] }), null);
  });

  it('bounds the context and keeps the newest exchange', () => {
    const conv = conversation();
    for (let i = 0; i < 50; i++) {
      conv.messages.push({ role: 'user', id: `u${i}x`, text: `request ${i} ${'x'.repeat(300)}`, references: [], at: '' });
      conv.messages.push({ role: 'run', id: `r${i}x`, run: initialRun() });
    }
    const text = buildConversationContext(conv, 2000)!;
    assert.ok(text.length <= 2000);
    assert.match(text, /request 49/);
  });

  it('builds a retry goal naming only unfinished tasks', () => {
    const run = (conversation().messages[1] as { run: ReturnType<typeof initialRun> }).run;
    const goal = buildRetryGoal('Add a login page', run);
    assert.match(goal, /Original request: Add a login page/);
    assert.match(goal, /- Add login tests \(previous error: assertion failed\)/);
    assert.doesNotMatch(goal, /- Add login form/);
  });
});

describe('ConversationStore', () => {
  it('persists conversations per workspace and restores the latest', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ks-store-'));
    try {
      const store = new ConversationStore(dir);
      store.append({ role: 'user', id: 'u1', text: 'Build a todo app with tests', references: ['src'], at: '' });
      const firstId = store.conversation.id;
      assert.equal(store.conversation.title, 'Build a todo app with tests');
      store.startNew();
      store.append({ role: 'user', id: 'u2', text: 'Second', references: [], at: '' });

      const reopened = new ConversationStore(dir);
      assert.equal(reopened.list().length, 2);
      assert.equal(reopened.conversation.messages[0].id, 'u2');
      assert.ok(reopened.open(firstId));
      assert.equal(reopened.conversation.messages[0].id, 'u1');
      reopened.delete(firstId);
      assert.equal(reopened.list().length, 1);
      assert.equal(reopened.conversation.messages.length, 0, 'deleting the open conversation starts a new one');
      assert.equal(reopened.load('../../etc'), null, 'ids are validated before touching the disk');
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('works in memory when no folder is open', () => {
    const store = new ConversationStore(null);
    store.append({ role: 'user', id: 'u1', text: 'hello', references: [], at: '' });
    assert.equal(store.list().length, 1);
  });
});

describe('ApiClient', () => {
  let server: http.Server;
  let port = 0;
  const seen: { auth?: string; body?: string }[] = [];

  before(async () => {
    server = http.createServer((req, res) => {
      let body = '';
      req.on('data', (c) => (body += c));
      req.on('end', () => {
        seen.push({ auth: req.headers.authorization, body });
        if (req.url === '/ok') {
          res.writeHead(200, { 'Content-Type': 'application/json' });
          res.end('{"value":42}');
        } else if (req.url === '/conflict') {
          res.writeHead(409, { 'Content-Type': 'application/json' });
          res.end('{"error":{"code":"NO_AGENT_AVAILABLE","message":"Neither agent is ready."}}');
        } else if (req.url === '/events') {
          res.writeHead(200, { 'Content-Type': 'text/event-stream' });
          res.write('event: step.started\ndata: {"task_key":"T1"}\n\n');
          res.end('event: execution.completed\ndata: {}\n\n');
        } else {
          res.writeHead(500);
          res.end('oops');
        }
      });
    });
    await new Promise<void>((r) => server.listen(0, '127.0.0.1', r));
    port = (server.address() as { port: number }).port;
  });

  after(() => new Promise<void>((r) => server.close(() => r())));

  it('sends the bearer token and JSON body', async () => {
    const client = new ApiClient(() => ({ port, token: 'tok123' }));
    const res = await client.request<{ value: number }>('POST', '/ok', { a: 1 });
    assert.equal(res.value, 42);
    assert.equal(seen.at(-1)!.auth, 'Bearer tok123');
    assert.equal(seen.at(-1)!.body, '{"a":1}');
  });

  it('surfaces the engine error envelope', async () => {
    const client = new ApiClient(() => ({ port, token: 't' }));
    await assert.rejects(client.request('POST', '/conflict', {}), (err: unknown) => {
      assert.ok(err instanceof ApiError);
      assert.equal(err.code, 'NO_AGENT_AVAILABLE');
      assert.equal(err.status, 409);
      assert.equal(err.message, 'Neither agent is ready.');
      return true;
    });
  });

  it('streams server-sent events', async () => {
    const client = new ApiClient(() => ({ port, token: 't' }));
    const types: string[] = [];
    await client.stream('/events', (type) => types.push(type)).done;
    assert.deepEqual(types, ['step.started', 'execution.completed']);
  });

  it('fails clearly when the engine is not running', async () => {
    const client = new ApiClient(() => null);
    await assert.rejects(client.request('GET', '/ok'), /not running/);
  });
});

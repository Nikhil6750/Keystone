import * as http from 'http';

export interface ApiEndpoint {
  port: number;
  token: string;
}

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
    public readonly code: string,
    public readonly body: unknown,
  ) {
    super(message);
  }
}

/** Parsed `{"error": {"code", "message"}}` envelope, or FastAPI `detail`. */
function errorFromBody(status: number, raw: string): ApiError {
  let body: unknown = raw;
  let code = `HTTP_${status}`;
  let message = `Request failed (${status}).`;
  try {
    body = JSON.parse(raw);
    const env = body as { error?: { code?: string; message?: string }; detail?: unknown };
    if (env.error && typeof env.error === 'object') {
      code = env.error.code ?? code;
      message = env.error.message ?? message;
    } else if (typeof env.detail === 'string') {
      message = env.detail;
    } else if (env.detail && typeof env.detail === 'object') {
      const d = env.detail as { message?: string; code?: string };
      message = d.message ?? message;
      code = d.code ?? code;
    }
  } catch {
    // non-JSON body: keep the generic message
  }
  return new ApiError(message, status, code, body);
}

/**
 * Minimal loopback HTTP client for the local KeyStone engine. Every request
 * carries the per-process bearer token; nothing ever leaves 127.0.0.1.
 */
export class ApiClient {
  constructor(private readonly endpoint: () => ApiEndpoint | null) {}

  private require(): ApiEndpoint {
    const ep = this.endpoint();
    if (!ep) {
      throw new ApiError('The KeyStone engine is not running.', 0, 'ENGINE_NOT_RUNNING', null);
    }
    return ep;
  }

  request<T>(method: 'GET' | 'POST', path: string, body?: unknown, timeoutMs = 60000): Promise<T> {
    let ep: ApiEndpoint;
    try {
      ep = this.require();
    } catch (err) {
      return Promise.reject(err);
    }
    const payload = body === undefined ? undefined : Buffer.from(JSON.stringify(body), 'utf8');
    return new Promise<T>((resolve, reject) => {
      const req = http.request(
        {
          host: '127.0.0.1',
          port: ep.port,
          method,
          path,
          headers: {
            Authorization: `Bearer ${ep.token}`,
            Accept: 'application/json',
            ...(payload ? { 'Content-Type': 'application/json', 'Content-Length': payload.length } : {}),
          },
          timeout: timeoutMs,
        },
        (res) => {
          const chunks: Buffer[] = [];
          res.on('data', (c: Buffer) => chunks.push(c));
          res.on('end', () => {
            const raw = Buffer.concat(chunks).toString('utf8');
            const status = res.statusCode ?? 0;
            if (status < 200 || status >= 300) {
              reject(errorFromBody(status, raw));
              return;
            }
            try {
              resolve((raw ? JSON.parse(raw) : {}) as T);
            } catch {
              reject(new ApiError('The engine returned an invalid response.', status, 'INVALID_RESPONSE', raw));
            }
          });
          res.on('error', reject);
        },
      );
      req.on('timeout', () => req.destroy(new ApiError('The engine did not respond in time.', 0, 'TIMEOUT', null)));
      req.on('error', (err) =>
        reject(err instanceof ApiError ? err : new ApiError(`Cannot reach the KeyStone engine: ${err.message}`, 0, 'UNREACHABLE', null)),
      );
      if (payload) {
        req.write(payload);
      }
      req.end();
    });
  }

  /**
   * Subscribe to a Server-Sent Events stream. Resolves when the stream ends
   * (normally after the terminal event); rejects on a transport error.
   * Returns a handle whose `close()` aborts the stream.
   */
  stream(path: string, onEvent: (type: string, data: unknown) => void): { done: Promise<void>; close: () => void } {
    const ep = this.require();
    let request: http.ClientRequest | undefined;
    let closed = false;
    const done = new Promise<void>((resolve, reject) => {
      request = http.request(
        {
          host: '127.0.0.1',
          port: ep.port,
          method: 'GET',
          path,
          headers: { Authorization: `Bearer ${ep.token}`, Accept: 'text/event-stream' },
        },
        (res) => {
          if ((res.statusCode ?? 0) !== 200) {
            const chunks: Buffer[] = [];
            res.on('data', (c: Buffer) => chunks.push(c));
            res.on('end', () => reject(errorFromBody(res.statusCode ?? 0, Buffer.concat(chunks).toString('utf8'))));
            return;
          }
          res.setEncoding('utf8');
          const parser = new SseParser(onEvent);
          res.on('data', (chunk: string) => parser.push(chunk));
          res.on('end', () => resolve());
          res.on('error', (err) => (closed ? resolve() : reject(err)));
        },
      );
      request.on('error', (err) => (closed ? resolve() : reject(err)));
      request.end();
    });
    return {
      done,
      close: () => {
        closed = true;
        request?.destroy();
      },
    };
  }
}

/** Incremental `text/event-stream` parser (event + data fields only). */
export class SseParser {
  private buffer = '';

  constructor(private readonly onEvent: (type: string, data: unknown) => void) {}

  push(chunk: string): void {
    this.buffer += chunk.replace(/\r\n/g, '\n');
    let index: number;
    while ((index = this.buffer.indexOf('\n\n')) >= 0) {
      const block = this.buffer.slice(0, index);
      this.buffer = this.buffer.slice(index + 2);
      this.dispatch(block);
    }
  }

  private dispatch(block: string): void {
    let type = 'message';
    const data: string[] = [];
    for (const line of block.split('\n')) {
      if (!line || line.startsWith(':')) {
        continue;
      }
      const colon = line.indexOf(':');
      const field = colon < 0 ? line : line.slice(0, colon);
      const value = colon < 0 ? '' : line.slice(colon + 1).replace(/^ /, '');
      if (field === 'event') {
        type = value;
      } else if (field === 'data') {
        data.push(value);
      }
    }
    if (data.length === 0) {
      return;
    }
    const text = data.join('\n');
    let parsed: unknown = text;
    try {
      parsed = JSON.parse(text);
    } catch {
      // keep raw text
    }
    this.onEvent(type, parsed);
  }
}

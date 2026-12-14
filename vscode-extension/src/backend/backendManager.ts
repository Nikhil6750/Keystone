import { ChildProcessWithoutNullStreams, execFile, spawn } from 'child_process';
import * as crypto from 'crypto';
import * as fs from 'fs';
import * as path from 'path';
import * as vscode from 'vscode';
import { EngineInfo } from '../shared/protocol';
import { Logger } from '../utils/logger';
import { ApiClient, ApiEndpoint } from './apiClient';
import { findPython, systemPythonCandidates, venvPython } from './pythonLocator';

const READY_PREFIX = 'KEYSTONE_READY ';
const ERROR_PREFIX = 'KEYSTONE_ERROR ';
const START_TIMEOUT_MS = 90_000;
const MAX_RESTARTS = 3;
const RESTART_WINDOW_MS = 5 * 60_000;

interface Layout {
  /** Directory containing the backend `app` package. */
  backendDir: string;
  /** Interpreter used to run it (resolved lazily for the bundled layout). */
  python: string | null;
  kind: 'configured' | 'development' | 'bundled';
  requirements: string | null;
}

class StartupError extends Error {
  constructor(message: string, public readonly hint?: string) {
    super(message);
  }
}

function execFileAsync(command: string, args: string[], options: { cwd?: string; timeout: number }): Promise<{ stdout: string; stderr: string }> {
  return new Promise((resolve, reject) => {
    execFile(command, args, { ...options, windowsHide: true, maxBuffer: 16 * 1024 * 1024 }, (error, stdout, stderr) => {
      if (error) {
        reject(Object.assign(error, { stdout, stderr }));
        return;
      }
      resolve({ stdout, stderr });
    });
  });
}

/**
 * Owns the local KeyStone engine process for this VS Code window.
 *
 * - Exactly one process per window; never a shared global port.
 * - The OS picks a free loopback port (`--port 0`), so port conflicts are
 *   impossible; the engine reports it on stdout.
 * - A random bearer token, passed through the environment, guards every
 *   request.
 * - The engine's stdin is a pipe owned by this extension host: if VS Code
 *   closes or the extension host dies, the pipe closes and the engine (and
 *   every agent process it started) shuts down by itself.
 */
export class BackendManager implements vscode.Disposable {
  private child: ChildProcessWithoutNullStreams | null = null;
  private endpoint: ApiEndpoint | null = null;
  private info: EngineInfo = { state: 'stopped', message: 'Not started.' };
  private starting: Promise<void> | null = null;
  private disposed = false;
  private restartTimes: number[] = [];
  private readonly changeEmitter = new vscode.EventEmitter<EngineInfo>();
  readonly onDidChange = this.changeEmitter.event;
  readonly api: ApiClient;

  constructor(private readonly context: vscode.ExtensionContext) {
    this.api = new ApiClient(() => this.endpoint);
  }

  get state(): EngineInfo {
    return this.info;
  }

  /** Engine process id while it runs (diagnostics and tests). */
  get pid(): number | null {
    return this.child?.pid ?? null;
  }

  get ready(): boolean {
    return this.info.state === 'ready' && this.endpoint !== null;
  }

  private set(info: EngineInfo): void {
    this.info = info;
    this.changeEmitter.fire(info);
  }

  /** Start (or join an in-progress start). Never throws; reports via state. */
  ensureStarted(): Promise<void> {
    if (this.ready) {
      return Promise.resolve();
    }
    if (!this.starting) {
      this.starting = this.start().finally(() => {
        this.starting = null;
      });
    }
    return this.starting;
  }

  async restart(): Promise<void> {
    this.restartTimes = [];
    await this.stop();
    await this.ensureStarted();
  }

  private async start(): Promise<void> {
    if (this.disposed) {
      return;
    }
    this.set({ state: 'starting', message: 'Starting the KeyStone engine...' });
    try {
      const layout = this.resolveLayout();
      const python = await this.ensureInterpreter(layout);
      if (this.disposed) return;
      await this.launch(layout, python);
      this.set({ state: 'ready', message: 'Engine running.' });
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      const hint = err instanceof StartupError ? err.hint : undefined;
      Logger.error(`Engine failed to start: ${message}`);
      await this.stop();
      this.set({ state: 'error', message, hint });
    }
  }

  private resolveLayout(): Layout {
    const config = vscode.workspace.getConfiguration('keystone');
    const configuredPython = (config.get<string>('pythonPath') ?? '').trim();
    const extensionDir = this.context.extensionUri.fsPath;
    const bundled = path.join(extensionDir, 'backend');
    const development = path.join(extensionDir, '..', 'backend');
    const hasServer = (dir: string) => fs.existsSync(path.join(dir, 'app', 'server.py'));

    if (configuredPython) {
      const backendDir = hasServer(bundled) ? bundled : hasServer(development) ? development : null;
      if (!backendDir) {
        throw new StartupError('KeyStone engine files are missing from this installation.', 'Reinstall the KeyStone extension.');
      }
      return { backendDir, python: configuredPython, kind: 'configured', requirements: null };
    }
    // A source checkout (extension run from the repository): use its own venv.
    if (hasServer(development)) {
      const devPython = venvPython(path.join(development, '.venv'));
      if (fs.existsSync(devPython)) {
        return { backendDir: development, python: devPython, kind: 'development', requirements: null };
      }
    }
    if (hasServer(bundled)) {
      return {
        backendDir: bundled,
        python: null,
        kind: 'bundled',
        requirements: path.join(bundled, 'requirements.txt'),
      };
    }
    if (hasServer(development)) {
      throw new StartupError(
        'The KeyStone backend checkout has no virtual environment.',
        'Run "uv sync" (or "python -m venv .venv" and install the backend) in the backend folder.',
      );
    }
    throw new StartupError('KeyStone engine files are missing from this installation.', 'Reinstall the KeyStone extension.');
  }

  /**
   * For the bundled layout, create (once) a private virtual environment in
   * the extension's global storage and install the pinned requirements.
   */
  private async ensureInterpreter(layout: Layout): Promise<string> {
    if (layout.python) {
      return layout.python;
    }
    const requirements = layout.requirements!;
    const reqText = fs.readFileSync(requirements, 'utf8');
    const digest = crypto.createHash('sha256').update(reqText).digest('hex').slice(0, 16);
    const storage = this.context.globalStorageUri.fsPath;
    const envDir = path.join(storage, `engine-env-${digest}`);
    const marker = path.join(envDir, '.keystone-requirements');
    const python = venvPython(envDir);
    const installed = (): boolean =>
      fs.existsSync(python) && fs.existsSync(marker) && fs.readFileSync(marker, 'utf8').trim() === digest;
    if (installed()) {
      return python;
    }

    this.set({ state: 'starting', message: 'Setting up the KeyStone engine (first run, about a minute)...' });
    fs.mkdirSync(storage, { recursive: true });
    const lock = `${envDir}.installing`;
    const deadline = Date.now() + 14 * 60_000;
    while (true) {
      if (this.disposed) {
        throw new StartupError('The KeyStone window was closed during engine setup.');
      }
      if (installed()) return python;
      try {
        fs.writeFileSync(lock, String(process.pid), { flag: 'wx' });
        break;
      } catch (err) {
        if ((err as NodeJS.ErrnoException).code !== 'EEXIST') throw err;
      }
      try {
        const owner = fs.readFileSync(lock, 'utf8');
        const pid = Number(owner);
        if (Number.isSafeInteger(pid) && pid > 0) {
          try {
            process.kill(pid, 0);
          } catch (err) {
            if ((err as NodeJS.ErrnoException).code === 'ESRCH' && fs.readFileSync(lock, 'utf8') === owner) {
              fs.unlinkSync(lock);
              continue;
            }
          }
        }
      } catch (err) {
        if ((err as NodeJS.ErrnoException).code !== 'ENOENT') throw err;
      }
      if (Date.now() >= deadline) {
        throw new StartupError('Timed out waiting for another VS Code window to set up KeyStone.');
      }
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
    try {
      if (!installed()) await this.installInterpreter(storage, envDir, python, requirements);
      fs.writeFileSync(marker, digest, 'utf8');
      return python;
    } finally {
      fs.rmSync(lock, { force: true });
    }
  }

  private async installInterpreter(storage: string, envDir: string, python: string, requirements: string): Promise<void> {
    const system = await findPython(systemPythonCandidates());
    if (!system) {
      throw new StartupError(
        'KeyStone needs Python 3.12 or newer, and none was found.',
        'Install Python 3.12+ from python.org (enable "Add to PATH"), then choose Retry.',
      );
    }
    Logger.info(`Creating engine environment with Python ${system.version} at ${envDir}`);
    fs.mkdirSync(storage, { recursive: true });
    if (fs.existsSync(envDir)) {
      fs.rmSync(envDir, { recursive: true, force: true });
    }
    try {
      await execFileAsync(system.command, [...system.args, '-m', 'venv', envDir], { timeout: 180_000 });
      this.set({ state: 'starting', message: 'Installing engine dependencies (first run)...' });
      const result = await execFileAsync(
        python,
        ['-m', 'pip', 'install', '--disable-pip-version-check', '--no-input', '-r', requirements],
        { timeout: 600_000 },
      );
      Logger.info(result.stdout.split('\n').slice(-3).join('\n'));
    } catch (err) {
      const stderr = (err as { stderr?: string }).stderr ?? '';
      Logger.error(`Engine environment setup failed: ${stderr}`, err);
      throw new StartupError(
        'Could not install the KeyStone engine dependencies.',
        'Check your network connection, then choose Retry. Details are in the KeyStone output log.',
      );
    }
  }

  private launch(layout: Layout, python: string): Promise<void> {
    const token = crypto.randomBytes(32).toString('hex');
    const model = vscode.workspace.getConfiguration('keystone').get<string>('codexModel', '').trim();
    const stateDir = path.join((this.context.storageUri ?? this.context.globalStorageUri).fsPath, 'engine');
    fs.mkdirSync(stateDir, { recursive: true });
    Logger.info(`Starting engine (${layout.kind}) from ${layout.backendDir}`);

    const child = spawn(python, ['-m', 'app.server', '--port', '0', '--state-dir', stateDir], {
      cwd: layout.backendDir,
      env: {
        ...process.env,
        ...(model ? { KEYSTONE_CODEX_MODEL: model } : {}),
        KEYSTONE_API_TOKEN: token,
        PYTHONUNBUFFERED: '1',
        PYTHONIOENCODING: 'utf-8',
        PYTHONDONTWRITEBYTECODE: layout.kind === 'bundled' ? '1' : process.env.PYTHONDONTWRITEBYTECODE ?? '',
      },
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
    });
    this.child = child;

    return new Promise<void>((resolve, reject) => {
      let settled = false;
      const finish = (error?: Error) => {
        if (settled) {
          return;
        }
        settled = true;
        clearTimeout(timer);
        error ? reject(error) : resolve();
      };
      const timer = setTimeout(
        () => finish(new StartupError('The KeyStone engine did not start within 90 seconds.', 'Open the KeyStone log for details, then choose Retry.')),
        START_TIMEOUT_MS,
      );

      let stdoutBuffer = '';
      child.stdout.setEncoding('utf8');
      child.stdout.on('data', (chunk: string) => {
        stdoutBuffer += chunk;
        let index: number;
        while ((index = stdoutBuffer.indexOf('\n')) >= 0) {
          const line = stdoutBuffer.slice(0, index).trim();
          stdoutBuffer = stdoutBuffer.slice(index + 1);
          if (line.startsWith(READY_PREFIX)) {
            try {
              const parsed = JSON.parse(line.slice(READY_PREFIX.length)) as { port: number };
              this.endpoint = { port: parsed.port, token };
              Logger.info(`Engine listening on 127.0.0.1:${parsed.port}`);
              this.verifyHealth().then(() => finish(), (err) => finish(err));
            } catch (err) {
              finish(new StartupError('The engine reported an unreadable start-up line.'));
            }
          } else if (line.startsWith(ERROR_PREFIX)) {
            finish(new StartupError(`The engine could not start: ${line.slice(ERROR_PREFIX.length)}`));
          } else if (line) {
            Logger.engine(`[engine] ${line}`);
          }
        }
      });
      child.stderr.setEncoding('utf8');
      let stderrTail = '';
      child.stderr.on('data', (chunk: string) => {
        stderrTail = (stderrTail + chunk).slice(-4000);
        for (const line of chunk.split(/\r?\n/)) {
          if (line.trim()) {
            Logger.engine(`[engine] ${line}`);
          }
        }
      });
      child.on('error', (err) => finish(new StartupError(`Could not run Python (${python}): ${err.message}`, 'Check the keystone.pythonPath setting, or install Python 3.12+.')));
      child.on('exit', (code, signal) => {
        const wasCurrent = this.child === child;
        if (wasCurrent) {
          this.child = null;
          this.endpoint = null;
        }
        if (!settled) {
          const missingModule = /ModuleNotFoundError: No module named '([^']+)'/.exec(stderrTail);
          finish(
            new StartupError(
              missingModule
                ? `The engine is missing the Python module "${missingModule[1]}".`
                : `The engine exited during start-up (exit code ${code ?? signal}).`,
              'Open the KeyStone log for details, then choose Retry.',
            ),
          );
          return;
        }
        if (wasCurrent && !this.disposed) {
          Logger.warn(`Engine exited unexpectedly (code ${code ?? signal}).`);
          this.handleUnexpectedExit();
        }
      });
    });
  }

  private async verifyHealth(): Promise<void> {
    for (let attempt = 0; attempt < 10; attempt++) {
      try {
        await this.api.request('GET', '/api/v1/health', undefined, 5000);
        return;
      } catch {
        await new Promise((r) => setTimeout(r, 300));
      }
    }
    throw new StartupError('The engine started but does not answer health checks.');
  }

  private handleUnexpectedExit(): void {
    const now = Date.now();
    this.restartTimes = this.restartTimes.filter((t) => now - t < RESTART_WINDOW_MS);
    if (this.restartTimes.length >= MAX_RESTARTS) {
      this.set({
        state: 'error',
        message: 'The KeyStone engine stopped repeatedly.',
        hint: 'Open the KeyStone log for details, then choose Retry.',
      });
      return;
    }
    this.restartTimes.push(now);
    this.set({ state: 'starting', message: 'The engine stopped unexpectedly; restarting...' });
    void this.ensureStarted();
  }

  /** Graceful stop: close stdin (the engine cancels runs and exits), then kill if needed. */
  async stop(): Promise<void> {
    const child = this.child;
    this.child = null;
    this.endpoint = null;
    if (!child || child.exitCode !== null) {
      return;
    }
    await new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        killTree(child.pid);
        resolve();
      }, 12_000);
      child.once('exit', () => {
        clearTimeout(timer);
        resolve();
      });
      try {
        child.stdin.end();
      } catch {
        killTree(child.pid);
      }
    });
    if (!this.disposed) {
      this.set({ state: 'stopped', message: 'Engine stopped.' });
    }
  }

  dispose(): void {
    this.disposed = true;
    const child = this.child;
    this.child = null;
    this.endpoint = null;
    if (child && child.exitCode === null) {
      try {
        child.stdin.end();
      } catch {
        // ignore
      }
      // The engine exits by itself on stdin EOF; make sure nothing lingers.
      setTimeout(() => {
        if (child.exitCode === null) {
          killTree(child.pid);
        }
      }, 12_000).unref();
    }
    this.changeEmitter.dispose();
  }
}

function killTree(pid: number | undefined): void {
  if (!pid) {
    return;
  }
  try {
    if (process.platform === 'win32') {
      execFile('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true }, () => undefined);
    } else {
      process.kill(pid, 'SIGTERM');
    }
  } catch {
    // already gone
  }
}

/**
 * Runs the KeyStone extension-host suite in a real VS Code
 * (Extension Development Host) against a disposable git repository, with an
 * isolated user-data and extensions directory so the user's own VS Code
 * profile is never touched.
 *
 *   npm run test:host
 *
 * Environment:
 *   KEYSTONE_VSCODE_PATH   VS Code executable (default: a local install, else
 *                          @vscode/test-electron downloads one)
 *   KEYSTONE_HOST_REAL     "1" to include the real agent runs (default "1")
 *   KEYSTONE_SHOT_SCRIPT   optional PowerShell script that captures only the
 *                          Extension Development Host window (Windows)
 *   KEYSTONE_SHOTS_DIR     where screenshots are written
 */
import { spawn, spawnSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { runTests } from '@vscode/test-electron';

const extensionRoot = path.resolve(__dirname, '..', '..', '..');

function localVsCode(): string | undefined {
  if (process.env.KEYSTONE_VSCODE_PATH) {
    return process.env.KEYSTONE_VSCODE_PATH;
  }
  if (process.platform === 'win32' && process.env.LOCALAPPDATA) {
    const candidate = path.join(process.env.LOCALAPPDATA, 'Programs', 'Microsoft VS Code', 'Code.exe');
    if (fs.existsSync(candidate)) {
      return candidate;
    }
  }
  return undefined;
}

function git(cwd: string, ...args: string[]): void {
  const result = spawnSync('git', args, { cwd, encoding: 'utf8' });
  if (result.status !== 0) {
    throw new Error(`git ${args.join(' ')} failed: ${result.stderr}`);
  }
}

function createWorkspace(base: string): string {
  const repo = path.join(base, 'project');
  fs.mkdirSync(path.join(repo, 'src'), { recursive: true });
  fs.writeFileSync(path.join(repo, 'README.md'), '# Host test project\n');
  fs.writeFileSync(path.join(repo, 'src', 'index.js'), 'module.exports = {};\n');
  git(repo, 'init', '-q', '-b', 'main');
  git(repo, 'config', 'user.email', 'host-test@example.invalid');
  git(repo, 'config', 'user.name', 'KeyStone host test');
  git(repo, 'add', '-A');
  git(repo, 'commit', '-q', '-m', 'init');
  // An uncommitted user change that KeyStone must leave alone.
  fs.writeFileSync(path.join(repo, 'scratch.txt'), 'user work in progress\n');
  return repo;
}

/** Serve screenshot requests the suite writes as marker files. */
function startShotServer(markers: string): () => void {
  const script = process.env.KEYSTONE_SHOT_SCRIPT;
  const outDir = process.env.KEYSTONE_SHOTS_DIR;
  let stopped = false;
  if (!script || !outDir || process.platform !== 'win32') {
    return () => undefined;
  }
  fs.mkdirSync(outDir, { recursive: true });
  const tick = (): void => {
    if (stopped) {
      return;
    }
    for (const name of fs.readdirSync(markers)) {
      if (!name.startsWith('request-')) {
        continue;
      }
      const shot = name.slice('request-'.length);
      fs.rmSync(path.join(markers, name), { force: true });
      const child = spawn(
        'powershell',
        ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', script, '-Out', path.join(outDir, `${shot}.png`), '-TitleLike', '[Extension Development Host]'],
        { stdio: 'inherit' },
      );
      child.on('exit', (code) => fs.writeFileSync(path.join(markers, `done-${shot}`), String(code ?? -1)));
    }
    setTimeout(tick, 250);
  };
  tick();
  return () => {
    stopped = true;
  };
}

function pidAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

async function main(): Promise<void> {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'keystone-host-'));
  const workspace = createWorkspace(base);
  const userData = path.join(base, 'user-data');
  const extensionsDir = path.join(base, 'extensions');
  const markers = path.join(base, 'markers');
  fs.mkdirSync(path.join(userData, 'User'), { recursive: true });
  fs.mkdirSync(extensionsDir, { recursive: true });
  fs.mkdirSync(markers, { recursive: true });
  fs.writeFileSync(
    path.join(userData, 'User', 'settings.json'),
    JSON.stringify(
      {
        'security.workspace.trust.enabled': false,
        'workbench.startupEditor': 'none',
        'window.restoreWindows': 'none',
        'extensions.autoUpdate': false,
        'telemetry.telemetryLevel': 'off',
      },
      null,
      2,
    ),
  );
  const resultFile = path.join(base, 'result.json');
  const stopShots = startShotServer(markers);
  console.log(`[host] workspace ${workspace}`);
  // The caller may itself be running inside Electron's Node mode.
  delete process.env.ELECTRON_RUN_AS_NODE;

  let failed = false;
  try {
    await runTests({
      vscodeExecutablePath: localVsCode(),
      extensionDevelopmentPath: extensionRoot,
      extensionTestsPath: path.join(__dirname, 'suite.js'),
      launchArgs: [workspace, '--user-data-dir', userData, '--extensions-dir', extensionsDir, '--disable-workspace-trust', '--new-window'],
      extensionTestsEnv: {
        KEYSTONE_HOST_WORKSPACE: workspace,
        KEYSTONE_HOST_MARKERS: markers,
        KEYSTONE_HOST_RESULT: resultFile,
        KEYSTONE_HOST_REAL: process.env.KEYSTONE_HOST_REAL ?? '1',
        KEYSTONE_HOST_SHOTS: process.env.KEYSTONE_SHOT_SCRIPT && process.env.KEYSTONE_SHOTS_DIR ? '1' : '0',
      },
    });
  } catch (err) {
    failed = true;
    console.error('[host] suite failed:', err);
  } finally {
    stopShots();
  }

  // The engine is tied to the window: once VS Code has exited it must be gone.
  if (fs.existsSync(resultFile)) {
    const result = JSON.parse(fs.readFileSync(resultFile, 'utf8')) as { enginePid?: number };
    if (result.enginePid) {
      const deadline = Date.now() + 15_000;
      while (pidAlive(result.enginePid) && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 250));
      }
      if (pidAlive(result.enginePid)) {
        failed = true;
        console.error(`[host] FAIL engine process ${result.enginePid} still running after VS Code exited`);
      } else {
        console.log(`[host] ok   engine process ${result.enginePid} exited with VS Code`);
      }
    }
  }
  console.log(`[host] artifacts in ${base}`);
  process.exit(failed ? 1 : 0);
}

void main();

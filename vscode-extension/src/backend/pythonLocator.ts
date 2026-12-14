import { execFile } from 'child_process';
import * as fs from 'fs';
import * as path from 'path';

/** Minimum Python version the KeyStone backend supports. */
export const MIN_PYTHON: [number, number] = [3, 12];

export interface PythonCandidate {
  command: string;
  args: string[];
}

export interface FoundPython {
  command: string;
  args: string[];
  version: string;
}

const isWindows = process.platform === 'win32';

export function venvPython(venvDir: string): string {
  return isWindows ? path.join(venvDir, 'Scripts', 'python.exe') : path.join(venvDir, 'bin', 'python');
}

/** System interpreters to try, in preference order. */
export function systemPythonCandidates(): PythonCandidate[] {
  const list: PythonCandidate[] = [];
  if (isWindows) {
    // The Windows launcher picks a registered installation by version.
    for (const v of ['3.13', '3.12', '3.14']) {
      list.push({ command: 'py', args: [`-${v}`] });
    }
    list.push({ command: 'python', args: [] }, { command: 'python3', args: [] });
  } else {
    for (const v of ['3.13', '3.12', '3.14']) {
      list.push({ command: `python${v}`, args: [] });
    }
    list.push({ command: 'python3', args: [] }, { command: 'python', args: [] });
  }
  return list;
}

export function parsePythonVersion(output: string): [number, number, number] | null {
  const match = /Python\s+(\d+)\.(\d+)\.(\d+)/.exec(output);
  if (!match) {
    return null;
  }
  return [Number(match[1]), Number(match[2]), Number(match[3])];
}

export function isSupportedVersion(v: [number, number, number] | null): boolean {
  if (!v) {
    return false;
  }
  return v[0] > MIN_PYTHON[0] || (v[0] === MIN_PYTHON[0] && v[1] >= MIN_PYTHON[1]);
}

function probe(candidate: PythonCandidate): Promise<FoundPython | null> {
  return new Promise((resolve) => {
    execFile(
      candidate.command,
      [...candidate.args, '--version'],
      { timeout: 15000, windowsHide: true },
      (error, stdout, stderr) => {
        if (error) {
          resolve(null);
          return;
        }
        const version = parsePythonVersion(`${stdout}\n${stderr}`);
        if (!isSupportedVersion(version)) {
          resolve(null);
          return;
        }
        resolve({ command: candidate.command, args: candidate.args, version: version!.join('.') });
      },
    );
  });
}

/** First supported interpreter among the candidates, or null. */
export async function findPython(candidates: PythonCandidate[]): Promise<FoundPython | null> {
  for (const candidate of candidates) {
    if (path.isAbsolute(candidate.command) && !fs.existsSync(candidate.command)) {
      continue;
    }
    const found = await probe(candidate);
    if (found) {
      return found;
    }
  }
  return null;
}

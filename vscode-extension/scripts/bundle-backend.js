// Copies the KeyStone engine (the Python backend's `app` package) into
// `vscode-extension/backend/` for packaging, with a requirements.txt pinned
// from the backend's uv.lock. On first run the extension creates a private
// virtual environment from these pins (see src/backend/backendManager.ts).

const { execFileSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const repoBackend = path.resolve(__dirname, '..', '..', 'backend');
const target = path.resolve(__dirname, '..', 'backend');

if (!fs.existsSync(path.join(repoBackend, 'app', 'server.py'))) {
  console.error(`Backend source not found at ${repoBackend}`);
  process.exit(1);
}

fs.rmSync(target, { recursive: true, force: true });
fs.mkdirSync(target, { recursive: true });

let fileCount = 0;
function copyTree(src, dst) {
  fs.mkdirSync(dst, { recursive: true });
  for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
    if (entry.name === '__pycache__' || entry.name.endsWith('.pyc') || entry.name.startsWith('.')) {
      continue;
    }
    const from = path.join(src, entry.name);
    const to = path.join(dst, entry.name);
    if (entry.isDirectory()) {
      copyTree(from, to);
    } else if (entry.isFile()) {
      fs.copyFileSync(from, to);
      fileCount += 1;
    }
  }
}
copyTree(path.join(repoBackend, 'app'), path.join(target, 'app'));
fs.copyFileSync(path.join(repoBackend, 'pyproject.toml'), path.join(target, 'pyproject.toml'));

const exportArgs = ['export', '--no-dev', '--no-hashes', '--format', 'requirements-txt', '--frozen', '--no-emit-project'];
const attempts = [
  ['uv', exportArgs],
  ...(process.platform === 'win32' ? [['py', ['-3', '-m', 'uv', ...exportArgs]]] : []),
  ['python3', ['-m', 'uv', ...exportArgs]],
  ['python', ['-m', 'uv', ...exportArgs]],
];
let requirements = null;
for (const [cmd, args] of attempts) {
  try {
    requirements = execFileSync(cmd, args, { cwd: repoBackend, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] });
    break;
  } catch {
    // try the next way of running uv
  }
}
if (!requirements || !/fastapi==/.test(requirements)) {
  console.error('Could not export pinned requirements with uv. Install uv (pip install uv) and retry.');
  process.exit(1);
}
const lines = requirements
  .split(/\r?\n/)
  .filter((line) => line.trim() && !line.trim().startsWith('#'));
fs.writeFileSync(path.join(target, 'requirements.txt'), lines.join('\n') + '\n', 'utf8');

console.log(`Bundled KeyStone engine: ${fileCount} files, ${lines.length} pinned requirements -> ${target}`);

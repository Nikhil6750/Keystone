// Pre-packaging checks: everything the installed extension needs at
// runtime is present, and the webview cannot reach the network itself.
// Run after `npm run build` and `npm run bundle:backend`.

const fs = require('fs');
const path = require('path');

const root = path.join(__dirname, '..');
const failures = [];
const need = (rel, why) => {
  if (!fs.existsSync(path.join(root, rel))) {
    failures.push(`Missing ${rel} (${why})`);
  }
};

need('dist/extension.js', 'extension entry point');
need('dist/backend/backendManager.js', 'engine process manager');
need('dist/run/runController.js', 'run lifecycle');
need('media/keystone.svg', 'activity bar icon');
need('webview/dist/index.html', 'webview page');
need('webview/dist/assets/index.js', 'webview bundle');
need('backend/app/server.py', 'bundled engine entry point (run npm run bundle:backend)');
need('backend/app/main.py', 'bundled engine application');
need('backend/requirements.txt', 'pinned engine dependencies');

const manifest = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
if (manifest.main !== './dist/extension.js') {
  failures.push(`package.json main is ${manifest.main}, expected ./dist/extension.js`);
}
const views = (manifest.contributes && manifest.contributes.views && manifest.contributes.views['keystone-activitybar']) || [];
if (!views.some((v) => v.id === 'keystone.sidebarView' && v.type === 'webview')) {
  failures.push('package.json does not contribute the keystone.sidebarView webview');
}

const bundlePath = path.join(root, 'webview', 'dist', 'assets', 'index.js');
if (fs.existsSync(bundlePath)) {
  const bundle = fs.readFileSync(bundlePath, 'utf8');
  if (!bundle.includes('acquireVsCodeApi')) {
    failures.push('Webview bundle never calls acquireVsCodeApi: it cannot talk to the extension host.');
  }
  if (/https?:\/\/(localhost|127\.0\.0\.1)/.test(bundle)) {
    failures.push('Webview bundle contains a hardcoded backend URL; only the extension host may talk to the engine.');
  }
  if (/new EventSource\(/.test(bundle)) {
    failures.push('Webview bundle opens an EventSource; event streams belong to the extension host.');
  }
}

const requirementsPath = path.join(root, 'backend', 'requirements.txt');
if (fs.existsSync(requirementsPath)) {
  const req = fs.readFileSync(requirementsPath, 'utf8');
  for (const pkg of ['fastapi', 'uvicorn', 'sqlalchemy', 'pydantic']) {
    if (!new RegExp(`^${pkg}==`, 'm').test(req)) {
      failures.push(`backend/requirements.txt does not pin ${pkg}`);
    }
  }
}

if (failures.length > 0) {
  console.error('\nPackage verification failed:\n');
  for (const failure of failures) {
    console.error(`  - ${failure}`);
  }
  console.error('');
  process.exit(1);
}
console.log('Package verification passed.');

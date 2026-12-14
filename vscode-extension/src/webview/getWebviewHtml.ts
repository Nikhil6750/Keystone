import * as vscode from 'vscode';
import * as path from 'path';
import * as crypto from 'crypto';
import * as fs from 'fs';
import { Logger } from '../utils/logger';

function getNonce(): string {
  return crypto.randomBytes(18).toString('base64').replace(/[^A-Za-z0-9]/g, '');
}

/**
 * Builds the CSP-hardened, asset-URI-rewritten HTML for the KeyStone React
 * webview bundle (`webview/dist/index.html`).
 */
export function getWebviewHtml(webview: vscode.Webview, extensionUri: vscode.Uri): string {
  const distPath = path.join(extensionUri.fsPath, 'webview', 'dist');
  const indexPath = path.join(distPath, 'index.html');

  if (!fs.existsSync(indexPath)) {
    Logger.error('webview/dist/index.html not found, falling back to minimal HTML');
    return getFallbackHtml(webview);
  }

  let html = fs.readFileSync(indexPath, 'utf8');
  const nonce = getNonce();

  // `default-src 'none'` and no `connect-src`: the webview has no network
  // access at all. It talks only to the extension host via postMessage;
  // the host alone talks to the local engine (with its bearer token).
  const cspMeta = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src ${webview.cspSource} data:; script-src 'nonce-${nonce}' ${webview.cspSource}; style-src ${webview.cspSource} 'unsafe-inline'; font-src ${webview.cspSource};">`;

  if (html.includes('<head>')) {
    html = html.replace('<head>', `<head>\n    ${cspMeta}`);
  } else {
    html = `<head>${cspMeta}</head>` + html;
  }

  // Remove crossorigin attribute from bundle script and link tags.
  html = html.replace(/\scrossorigin(=("[^"]*"|'[^']*'|[^>\s]+))?/gi, '');

  // Replace asset relative/absolute paths with webview.asWebviewUri.
  html = html.replace(/(src|href)="(\.?\/)?assets\/([^"]+)"/g, (_match, attr, _prefix, filename) => {
    const fileUri = vscode.Uri.file(path.join(distPath, 'assets', filename));
    const webviewUri = webview.asWebviewUri(fileUri);
    return `${attr}="${webviewUri}"`;
  });

  // Inject nonce into script tags.
  html = html.replace(/<script\b([^>]*)>/gi, (match, p1) => {
    if (p1.includes('nonce=')) return match;
    return `<script nonce="${nonce}"${p1}>`;
  });

    return html;
}

function getFallbackHtml(webview: vscode.Webview): string {
  const nonce = getNonce();
  return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'nonce-${nonce}' ${webview.cspSource}; style-src ${webview.cspSource} 'unsafe-inline';">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>KeyStone</title>
  <style>
    body {
      font-family: var(--vscode-font-family, sans-serif);
      padding: 20px;
      color: var(--vscode-foreground);
      background: var(--vscode-editor-background);
    }
  </style>
</head>
<body>
  <p>KeyStone webview bundle not found. Run "npm run build" in vscode-extension/.</p>
</body>
</html>`;
}

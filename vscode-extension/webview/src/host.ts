import type { HostToWebview, WebviewToHost } from '@shared/protocol';

interface VsCodeApi {
  postMessage(message: unknown): void;
  getState(): unknown;
  setState(state: unknown): void;
}

declare function acquireVsCodeApi(): VsCodeApi;

let api: VsCodeApi | null = null;

function vscode(): VsCodeApi {
  if (!api) {
    api =
      typeof acquireVsCodeApi === 'function'
        ? acquireVsCodeApi()
        : { postMessage: () => undefined, getState: () => undefined, setState: () => undefined };
  }
  return api;
}

/** Send a user intent to the extension host. */
export function post(message: WebviewToHost): void {
  vscode().postMessage(message);
}

/** Subscribe to host messages; returns an unsubscribe function. */
export function onHostMessage(handler: (message: HostToWebview) => void): () => void {
  const listener = (event: MessageEvent) => {
    const data = event.data as HostToWebview | undefined;
    if (data && typeof data === 'object' && typeof (data as { type?: unknown }).type === 'string') {
      handler(data);
    }
  };
  window.addEventListener('message', listener);
  return () => window.removeEventListener('message', listener);
}

/** Persist small UI state (draft text) across webview reloads. */
export function saveDraft(draft: { text: string; references: string[] }): void {
  vscode().setState({ draft });
}

export function loadDraft(): { text: string; references: string[] } {
  const state = vscode().getState() as { draft?: { text?: string; references?: string[] } } | undefined;
  return { text: state?.draft?.text ?? '', references: state?.draft?.references ?? [] };
}

import '@testing-library/jest-dom/vitest';

// `acquireVsCodeApi()` only exists inside a VS Code webview. This stand-in
// records every message the UI posts to the extension host so tests can
// assert on real user intents.
export const posted: unknown[] = [];
let state: unknown;

const globalScope = globalThis as unknown as {
  acquireVsCodeApi?: () => unknown;
  __keystonePosted?: unknown[];
};
globalScope.__keystonePosted = posted;
globalScope.acquireVsCodeApi = () => ({
  postMessage: (message: unknown) => {
    posted.push(message);
  },
  setState: (next: unknown) => {
    state = next;
  },
  getState: () => state,
});

// jsdom lacks these; the composer uses them.
if (!window.requestAnimationFrame) {
  window.requestAnimationFrame = (cb: FrameRequestCallback) => window.setTimeout(() => cb(Date.now()), 0);
}

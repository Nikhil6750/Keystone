# Three-minute KeyStone demo

## Before the demo

Install the [0.2.4 VSIX](../vscode-extension/keystone-vscode-extension-0.2.4.vsix) in regular VS Code. The source build writes the file to `vscode-extension/keystone-vscode-extension-0.2.4.vsix`.

```powershell
code --install-extension .\vscode-extension\keystone-vscode-extension-0.2.4.vsix
```

Have Git, Python 3.12 or later, Node.js for this demo, and both signed-in provider CLIs on PATH. Use `claude auth status` and `codex login status` to check sign-in. If Codex rejects its configured model, set **KeyStone: Codex Model** to a model your account supports and run **KeyStone: Restart Engine**. Open the sidebar once before presenting so the engine can install its pinned Python dependencies.

Create a disposable Git repository with a baseline commit and a `package.json` containing:

```json
{
  "name": "keystone-demo",
  "private": true,
  "scripts": { "test": "node --test" }
}
```

## 0:00–1:00 · Submit the request

Open the trusted demo repository and click **KeyStone** in the left Activity Bar. Confirm the agent indicators, then paste this prompt with KeyStone set to **Auto**.

> Create two independent JavaScript utilities: a slugify function and a word-count function. Include comprehensive automated tests for both utilities.

## 1:00–2:00 · Watch the work

Show the inline plan and the agent shown on each task. Expand **Activity** to see the real task and integration events. Independent tasks assigned to different healthy agents can overlap. If only one agent is available, KeyStone completes eligible work with that provider and shows its assignments.

## 2:00–3:00 · Review and follow up

Open a changed file and choose **Review changes**. Point out the result of `npm test` on the integrated candidate and the uncommitted changes in Source Control. Submit a follow-up such as “Make the word-count function treat hyphenated words as separate words, and update its tests.” The original conversation supplies the prior work.

Use **Stop** to cancel an active run. Use **Conversation History** to reopen a previous conversation. If the combined checks fail, inspect the preserved branch or retry the unfinished work from the conversation. Provider and first-run setup time can extend the demo beyond three minutes.

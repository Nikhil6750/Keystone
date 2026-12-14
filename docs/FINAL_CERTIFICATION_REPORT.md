# KeyStone 0.2.4 release certification

## Automated checks

| Requirement | Status | Evidence |
| --- | --- | --- |
| Backend regression | VERIFIED | 2,813 passed, 0 failed, 0 skipped, 18 warnings in 8 min 31 s. |
| Ruff lint and format | VERIFIED | All lint checks passed, and all 516 Python files are formatted. |
| MyPy | VERIFIED | 287 source files checked. Zero errors. |
| Extension type checks and unit tests | VERIFIED | TypeScript type checking passed. Extension unit tests passed 22/22. Webview tests passed 21/21. |
| Extension Development Host | VERIFIED | Final 0.2.4 passed 10/10, including real cancellation and follow-up. The local engine process exited with the Development Host. |

The warnings were one Starlette TestClient transport deprecation and 17 uses of the deprecated HTTP 422 constant. The suite verified the current HTTP behavior. Both warnings concern forward compatibility with future dependency changes.

## Real provider acceptance

| Requirement | Status | Evidence |
| --- | --- | --- |
| Codex model compatibility | VERIFIED | Codex CLI 0.155.1 signed in through the existing account completed a workspace-write smoke with `gpt-6-astra` and created the requested file. KeyStone passes the same setting to planning and execution. |
| Real Codex-only | VERIFIED | Codex planned and implemented two utilities in the prior live run. Four files applied, 15 project tests passed, and staged, unstaged and untracked entries remained present. |
| Real Claude Code-only | VERIFIED | Claude Code 2.1.154 planned and implemented `greet.js` and `greet.test.js`. KeyStone ran `npm test` in the candidate and passed 1/1. Both files applied as uncommitted changes. HEAD was unchanged. |
| Real dual-agent | VERIFIED | The installed 0.2.2 build ran one independent implementation task on each of the two real providers. Both completed, 15/15 project tests passed, four files applied, and HEAD was unchanged. |

The Claude Code-only run started at 07:19:26 IST on 14 December 2026. Claude Code returned a one-task plan at +14.7s, completed its task at +36.3s, and KeyStone verified and delivered the changes at +42.9s. Run ID `1d45618b0b8b4ab7b5b901d12ca47248`.

### Genuine dual-agent run

The request was submitted through the installed sidebar at **07:26:39 IST on 14 December 2026**. Claude Code planned two disjoint tasks with no dependencies. The timestamps below are the engine's real attempt events at one-second precision. Both tasks succeeded on the first attempt.

| Task | Provider | Start and finish IST | Applied files |
| --- | --- | --- | --- |
| Implement slugify and tests | Claude Code | 07:27:05–07:27:43 | `src/slugify.js`, `test/slugify.test.js` |
| Implement word-count and tests | Codex | 07:27:05–07:28:21 | `src/word-count.js`, `test/word-count.test.js` |

KeyStone integrated both worktrees and ran `npm run test` on the combined candidate. Seven slugify cases and eight word-count cases passed, with zero failures and zero skips. KeyStone reported **Completed** at 07:28:36 IST. The original dirty settings entry remained in the working tree. Run ID `1189ab5bc8df498488a540cd909e9961`. [Installed sidebar while both providers were running](release-screenshots/installed-dual-active.jpg).

## Reliability and security

| Requirement | Status | Evidence |
| --- | --- | --- |
| Failed and cancelled work stays out of the working tree | VERIFIED | Deterministic delivery and rollback tests passed. A real dual-provider attempt preserved its candidate after failed verification and kept HEAD and the working tree unchanged. |
| Windows worktree file access | VERIFIED | The first dual-agent attempt exposed inaccessible directories created by the sandbox user. New KeyStone worktrees now grant inheritable modify access to the KeyStone host's own Windows identity. The next real attempt integrated both providers' code and tests. |
| Sandboxed automatic checks | VERIFIED | A disposable probe could write inside the candidate and received `EPERM` outside it. A Node check confirmed the KeyStone bearer token was absent. Node's Windows ancestor-resolution error is retried with Node's symlink-preservation options in the same sandbox and with the same project script. |
| Runtime unavailable handling | VERIFIED | Deterministic tests cover quota avoidance, health across restarts and Codex model changes. Local sign-in status and successful provider execution are displayed separately. |
| Regular-profile packaging and startup | VERIFIED | The first 0.2.1 activation discovered Python 3.13.3 and installed all 29 pinned dependencies. The installer-metadata-normalized 0.2.2 installation matched all 309 packaged payload files. Its engine bound to `127.0.0.1`, returned HTTP 200 for health and 401 for a protected request without a token. |
| Final installed profile | VERIFIED | 0.2.4 was installed into regular VS Code. All 309 installed payload files matched the VSIX, accounting for VS Code's added manifest metadata. All 289 backend payload files were byte-identical to 0.2.2. The conversation and prior completed runs remained available after reload. |
| Installed follow-up | VERIFIED | On 0.2.3, Codex updated the earlier slugify implementation to normalize diacritics, and 16 tests passed. On 0.2.4, Codex used that conversation to handle German eszett, updated only the slugify implementation and test, and passed all 17 checks. |
| Installed Stop control | VERIFIED | Stop was pressed while the task was running in the 0.2.4 sidebar. The task and run were recorded as cancelled, with zero applied files. The requested `CANCEL-ME.md` was absent and the four existing deliverables matched their pre-Stop hashes. Run ID `1e8025ce7d664866915bee302176a718`. |
| Theme and layout | VERIFIED | The installed sidebar was rendered in VS Code's dark theme and Light Modern. In the narrow light sidebar, task labels wrapped above their status, and the composer and Stop remained visible while scrolling the conversation. Very narrow sidebars may require horizontal scrolling for long file names. |
| Additional desktop checks | NOT TESTED | The Review changes button was visible. Its final installed click-through was outside the completed desktop checks when interactive control ended. |

KeyStone relies on the provider CLI sandbox for command execution and on Git worktrees to separate task files. Automatic checks need their project dependencies and the supported Codex sandbox helper installed. KeyStone reports newly added or modified package scripts for review. The desktop extension requires a trusted Git project. Live platform verification is for Windows. macOS and Linux runtime acceptance were not tested.

The Windows fix uses an inheritable grant for the host's existing identity on KeyStone's own worktree directories. [Microsoft documentation for folder and file inheritance in icacls](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/icacls).

## Package and evidence

- Extension identifier `keystone-ai.keystone-vscode-extension`
- VSIX `C:\Keystone\vscode-extension\keystone-vscode-extension-0.2.4.vsix`
- SHA-256 `9829bf2453c63cee689464dd448ed862dda26d86714769e601a01a1d768dbef5`
- Release branch `feature/vscode-revival`
- [Development Host follow-up screenshot from the previous release run](release-screenshots/development-host-follow-up.jpg)
- [Final installed sidebar in dark mode after its verified follow-up](release-screenshots/installed-final-dark.jpg)
- [Final installed sidebar in light mode while the follow-up was running](release-screenshots/installed-final-light.jpg)
- [Demo guide](DEMO_GUIDE.md)

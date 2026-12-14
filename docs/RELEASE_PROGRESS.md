# KeyStone release progress

## Completed through 14 December 2026

- Recovered the revival branch and the previous session's logs. The last handover backend run completed with 2,807 passes and 18 warnings. The last handover Extension Host run passed 9 of 10 tests.
- Verified Codex CLI 0.155.1 with the account's `gpt-6-astra` model. The sandboxed CLI created the requested file in a disposable Git repository and exited zero.
- Added a single KeyStone model setting for planning and implementation. Fixed planner health propagation, in-run quota handling, and recovery exclusions.
- Confirmed the Windows command sandbox permits candidate edits and denies writes to a disposable sibling directory, and project checks do not inherit the KeyStone bearer token.
- The previous regression reported 2,810 backend passes and 18 deprecation warnings, 22 extension-unit passes, 21 webview passes, and 10 Extension Development Host passes. The real Codex-only workflow applied four files and passed 15 project tests in a dirty workspace.
- The first dual-provider attempt ran two independently assigned tasks concurrently. Windows denied the host access to folders created by the Codex sandbox account, so KeyStone preserved the candidate and applied nothing. The fix gives the current Windows user inherited access to each newly created KeyStone worktree and treats Git read errors as integration errors.
- Fixed the two existing Ruff formatting discrepancies and typed the delivery rollback. Ruff lint, format and MyPy pass.
- The real Claude Code-only rerun applied the implementation and test and passed the project check. The installed 0.2.2 dual-agent run applied four files and passed 15/15 project tests. Both providers started together at 07:27:05 IST. The final 0.2.4 layout gives task titles the full available width and moves their states below them in narrow sidebars.

- The final backend suite passed 2,813 tests with 18 dependency warnings. Final 0.2.4 passed the 10 Development Host tests, 22 extension unit tests, and 21 webview tests. The final package matched its installed files. A follow-up on 0.2.4 applied two files and passed 17 project tests using context from before reload. Light and dark screenshots are captured.
- The final installed Stop test cancelled an active task without applying any files. The pre-Stop hashes of all four existing deliverables matched after cancellation.

## Release references

- [Final certification and evidence](FINAL_CERTIFICATION_REPORT.md)
- [Three-minute demo](DEMO_GUIDE.md)
- GitHub branch `feature/vscode-revival` on `origin`

# Upstream

Source: https://github.com/microsoft/playwright/tree/61be99fb36d639fb774436f3b1a95d86c9069261/packages/extension

- Repository: `microsoft/playwright`; path: `packages/extension`.
- Commit: `61be99fb36d639fb774436f3b1a95d86c9069261` (2026-12-08), version 0.7.0.
- Checked the GitHub commits API for this path on 2026-12-11: still the latest commit.
- `LICENSE` and `NOTICE` are unmodified copies from that repository root.

Modifications for #1640:

- `manifest.json`: remove upstream public key and all-sites host permission;
  keep only the five API permissions; name/action title 助手. The first
  description field identifies this modified version (JSON has no comment syntax).
- `src/ui/connect.tsx`: allow the configured service's exact WSS origin in addition
  to upstream loopback; always show the upstream tab picker, ignoring token/resume;
  default group title 助手; remove the obsolete token warning; show connection failure.
- `src/ui/manage.tsx`: service setting in `chrome.storage.local`, one ticket request
  with session credentials, login on 401, and open the upstream connection page.
  Remove the token section; label disconnect in Chinese.
- `src/ui/service.ts`: the shared setting and build-time default.
- `src/ui/tabItem.tsx`, `connect.html`, `manage.html`: display name/page titles.
- `package.json`, `package-lock.json`: standalone reproducible dependencies/scripts.
- `README.md`, `INSTALL.md`: fork installation and local acceptance instructions.
- `tests/harness.ts`: copy upstream User/protocol peers; replace monorepo/MCP
  fixtures with `tests/fixtures.ts`; the fake ticket server explicitly allows
  credentialed CORS from the test extension. `tests/protocol.spec.ts` is copied verbatim.
- `playwright.config.ts`, `tests/acceptance.spec.ts`: local Chromium acceptance.
- `.gitignore`: keeps build and Playwright output local.

Step 3a changes use the service `/browser-connect` fragment handoff. The
management page validates the HTTPS service origin, checks the returned state,
ticket and optional WSS relay, then opens the manual tab picker. The picker
clears its one-time URL with `history.replaceState` and keeps all connection
approval in the teacher's explicit click.

Transport, ownership, grouping, CDP policy and disconnect logic are unchanged.
When the final tab closes the server receives `Target.detachedFromTarget`; upstream
keeps the empty session open until disconnected. Browser-wide reads, including
cookies, are allowed upstream; only browser-wide writes listed in `cdpPolicy.ts`
are refused. This fork preserves both semantics.

The remaining upstream MCP/CLI tests rely on building the entire Playwright
monorepo and/or token bypass deliberately removed here. They are not represented
as passing standalone tests. The portable six protocol tests run alongside this
fork's real-browser acceptance tests.

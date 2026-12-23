# Upstream

Source: https://github.com/danny-avila/LibreChat

- Repository: `danny-avila/LibreChat`
- First import base in this repo: `19be8f60` (closest upstream commit: `f7bc50ae5b752e50fab7f97ee00531ca1264ea05`, 2026-07-28, v0.8.7 lineage)
- Planned upgrade target (1b): v0.8.9 `d4e85d2205c78413ee27d631d7e3b7313556f21d` (2026-11-17)

This ledger records every Pico modification to upstream LibreChat files, the call sites retained for 1b rebasing, and the matching upstream locations in v0.8.9. Batches ②–⑤ append new sections below.

---

## Batch 1a-①: Composer & Input (`#1670`, Refs `#1669`)

Scope paths checked against `19be8f60`:
`client/src/components/Chat/Input/`, `client/src/hooks/Input/`, `client/src/hooks/Files/`, `client/src/hooks/useNewConvo.ts`, `client/src/utils/files.ts`, `client/src/utils/index.ts`.

### 1. Upstream files retaining Pico call sites

| Upstream file (`apps/librechat/...`) | Retained call site / diff | Pico owner file(s) | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- | --- |
| `client/src/components/Chat/Input/ChatForm.tsx` | Calls `usePicoComposer(...)`, renders `<PicoComposerToolbar>` slot, keeps one-row composer layout (`data-testid="composer-one-row"`), removes `BadgeRow` / `AudioRecorder` / `TokenUsage` (see config audit below), forwards `conversation?.pico_plan` and `stableSetConversation` in `ChatFormWrapper`. | `client/src/hooks/Pico/usePicoComposer.ts`, `client/src/components/Chat/Input/ComposerPlusMenu.tsx` | `client/src/components/Chat/Input/ChatForm.tsx` (check `packages/chat` split during 1b) |
| `client/src/hooks/Input/useTextarea.ts` | Replaces inline `handlePaste` + document capture listener with single `usePicoPaste(...)` call. | `client/src/hooks/Pico/usePicoPaste.ts` | `client/src/hooks/Input/useTextarea.ts` |
| `client/src/hooks/Input/useAutoSave.ts` | Scopes pending text to the conversation or first request and uses stream status and run completion to restore drafts across navigation (#1713). | In place | `client/src/hooks/Input/useAutoSave.ts` — reconcile text ownership with upstream’s per-pane `getPendingDraftId(index)` and keep file drafts separate. |
| `client/src/hooks/Input/useAutoSave.spec.ts` | Covers continue, queue reset, reconnect, simultaneous tabs and first-turn draft handoff (#1713). | `client/src/hooks/Input/useAutoSave.ts` | `client/src/hooks/Input/useAutoSave.spec.ts` — retain these cases alongside upstream’s side-by-side pending draft tests. |
| `client/src/hooks/useNewConvo.ts` | Calls `discardPendingConvo()` when a new conversation clears attachments (#1713). | `client/src/utils/picoPendingConvo.ts` | `client/src/hooks/useNewConvo.ts` — keep the reset in `createNewConvo` before `setFiles(new Map())`. |
| `client/src/hooks/Files/useFileHandling.ts` | `useFileHandlingCore` accepts the Pico adapter for upload metadata, initial filenames and agent progress. The default `useFileHandling` keeps upstream behavior. `useFileHandlingNoChatContext` and `usePicoFileHandling` opt in (#1728). | `client/src/hooks/Pico/picoFileHandling.ts`, `client/src/utils/picoUploadForm.ts`, `client/src/utils/picoPendingConvo.ts` | `client/src/hooks/Files/useFileHandling.ts` |
| `client/src/hooks/Files/useFileUploadRouter.ts` | Calls `usePicoFileHandling()` for paste, drag-and-drop and modal uploads (#1728). | `client/src/hooks/Pico/picoFileHandling.ts` | `client/src/hooks/Files/useFileUploadRouter.ts` |
| `client/src/hooks/Files/useDragHelpers.ts` | Replaces `options.length === 0 / 1` branch with `resolveUploadRoute(item.files, options)` (unchanged in 1a-①; already a thin call site). | `client/src/utils/picoUploadRoute.ts` | `client/src/hooks/Files/useDragHelpers.ts` |
| `client/src/utils/index.ts` | Re-exports `./pasteFiles`, `./picoUploadRoute`, and `getSsoLoginMessage`. | `client/src/utils/pasteFiles.ts`, `client/src/utils/picoUploadRoute.ts`, `client/src/utils/getSsoLoginMessage.ts` | `client/src/utils/index.ts` |

### 2. Small icon / marker tweaks left in place for 1b (not touched in 1a-①)

| Upstream file (`apps/librechat/...`) | Retained diff | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- |
| `client/src/components/Chat/Input/Files/FileRow.tsx` | Adds `data-testid="composer-attached-file"` and `data-filename` on attachment chip wrapper (`+2/-0`). | `client/src/components/Chat/Input/Files/FileRow.tsx` |
| `client/src/components/Chat/Input/CollapseChat.tsx` | Replaces `lucide-react` chevron icons with `<PicoIcon name="chevron" />` (`+6/-6`). | Moved to `packages/chat/src/components/composer/CollapseChat.tsx` in v0.8.9 — re-apply icon swap there during 1b. |
| `client/src/components/Chat/Input/SendButton.tsx` | Replaces `SendIcon` + pill styling with `<PicoIcon name="arrow-up" />` and Pico tokens (`+4/-5`). | Removed/migrated into `packages/chat` in v0.8.9 — port button slot during 1b. |
| `client/src/components/Chat/Input/StopButton.tsx` | Replaces inline SVG with `<PicoIcon name="stop" />`, adds `title` and clarifying comment (`+10/-13`). | Removed/migrated into `packages/chat` in v0.8.9 — port stop button slot during 1b. |
| `client/src/components/Chat/Input/DuringRunSendButton.tsx` | Replaces `SendIcon` and `lucide-react` (`Zap`/`Clock`/`OctagonPause`) with `<PicoIcon>` (`+6/-9`). | Removed/migrated into `packages/chat` in v0.8.9 — port during-run menu icons during 1b. |

### 3. Upstream files restored to `19be8f60` verbatim (`0/0` diff)

| Upstream file (`apps/librechat/...`) | Reason restored | Upstream v0.8.9 notes |
| --- | --- | --- |
| `client/src/components/Chat/Input/Files/AttachFileChat.tsx` | Dead code (unrendered; replaced by `ComposerPlusMenu` / `useComposerAttachInput`). Companion test `utils/__tests__/picoAttachFileChat.spec.tsx` deleted. | Removed/migrated into `packages/chat` in v0.8.9. |
| `client/src/components/Chat/Input/Files/AttachFileMenu.tsx` | Dead code (only referenced by unrendered `AttachFileChat`). Dead i18n key `com_ui_attach_file_options` removed from `locales/zh-Hans/translation.json`. | Removed/migrated into `packages/chat` in v0.8.9. |
| `client/src/components/Chat/Input/Files/__tests__/AttachFileChat.spec.tsx` | Test for dead `AttachFileChat`. | Removed/migrated in v0.8.9. |
| `client/src/components/Chat/Input/ToolsDropdown.tsx` | Dead code (only referenced by unrendered `BadgeRow`). Dead i18n key `com_ui_tools_options` removed from `locales/zh-Hans/translation.json`. | Removed/migrated into `packages/chat` in v0.8.9. |
| `client/src/hooks/Files/__tests__/useFileHandling.test.ts` | The upstream suite exercises the default export. It expects no agent `message_file` and no draft `conversationId`. | Keep upstream verbatim on 1b upgrade. |
| `client/src/utils/files.ts` | `UploadRouteDecision` and `resolveUploadRoute` moved to `client/src/utils/picoUploadRoute.ts` and re-exported from `client/src/utils/index.ts`. | Keep upstream verbatim on 1b upgrade. |

### 4. Upstream files deleted prior to 1a-① (recorded for completeness)

| Upstream file (`apps/librechat/...`) | Status vs `19be8f60` | Notes |
| --- | --- | --- |
| `client/src/components/Chat/Input/ActiveSetting.tsx` | Deleted (`4f353f97`) | Unused upstream input header setting component removed in product cleanup. |
| `client/src/components/Chat/Input/HeaderOptions.tsx` | Deleted (`4f353f97`) | Unused upstream model/preset header options removed in product cleanup. |

### 5. Pico-owned files in this area (not upstream)

- `client/src/components/Chat/Input/ComposerPlusMenu.tsx` — `ComposerModeSwitch`, `ComposerPlanToggle`, `useComposerAttachInput`, `PicoComposerToolbar` (plus archived `ComposerMyEndpointBadge`).
- `client/src/components/Chat/Input/WorkspaceSelector.tsx` — Pico workspace selector (`035a9648`).
- `client/src/hooks/Pico/usePicoComposer.ts` — Composer state (`materials`, `picoMode`, `picoPlanOn`, `applyPicoMode`, `applyPicoPlan`, `NEW_CONVO` reset, `attach`).
- `client/src/hooks/Pico/picoFileHandling.ts` — Binds the existing upload helpers and exposes the original file name for attachment chips.
- `client/src/hooks/Pico/usePicoPaste.ts` — Clipboard file/text paste handler and document capture-phase listener.
- `client/src/utils/picoUploadRoute.ts` — Single-destination upload route resolver (`resolveUploadRoute`).
- `client/src/utils/picoUploadForm.ts` — Lazy `pending_*` conversation binding, default `message_file='true'`, and agent upload `onSuccess` short-circuit rule.
- Tests: `client/src/hooks/Pico/__tests__/usePicoFileHandling.spec.ts`, `client/src/hooks/Pico/__tests__/usePicoComposer.spec.tsx`, `client/src/hooks/Pico/__tests__/usePicoPaste.spec.tsx`, `client/src/utils/__tests__/picoUploadForm.spec.ts`, `client/src/utils/__tests__/picoResolveUploadRoute.spec.ts`.

### 6. Audit notes (upstream config switches & upload metadata)

- **`BadgeRow` / `AudioRecorder` / `TokenUsage` in `ChatForm.tsx`**:
  - `BadgeRow`: Upstream `hideBadgeRow` only exists on `modelSpecs.list[]` entries (Pico does not define `modelSpecs`), and `BadgeRow.tsx` still mounts `<BadgeRowProvider>`, a wrapper `<div>`, and `<ToolDialogs />` even when `showEphemeralBadges={false}`. Kept removed in `ChatForm.tsx`.
  - `AudioRecorder`: Controlled by Recoil `store.speechToText`, which defaults to `true` via `atomWithLocalStorage('speechToText', true)` and can be re-enabled from settings/localStorage. Kept removed in `ChatForm.tsx`.
  - `TokenUsage`: Upstream checks `startupConfig?.interface?.contextUsage === false` (defaults to `true` in `packages/data-provider/src/config.ts`). Current `librechat.yaml` and `e2e/config/librechat.e2e.yaml` do not set `interface.contextUsage: false` and are outside this card's scope; restoring `<TokenUsage />` here would expose the meter unexpectedly. Kept removed for now; can return to upstream once `interface.contextUsage: false` is set in config during 1b.
- **#1728 upload entry points** — The picker and landing page use `useFileHandlingNoChatContext`. The router and `client/src/utils/__tests__/picoUploadForm.spec.ts` import the named `usePicoFileHandling` hook. The upstream suite imports the default hook.
- **Why `useFileHandling.ts` cannot use `additionalMetadata` alone**:
  1. `additionalMetadata` is built at render time, whereas `ensurePendingConvoId()` must run lazily on actual upload so `/c/new` never writes `sessionStorage['pico:pendingConvo']` before a file is uploaded.
  2. Drag-and-drop (`useDragHelpers.ts`) and paste (`usePicoPaste.ts`) go through `useFileUploadRouter.ts` -> parameterless `usePicoFileHandling()`, without passing `additionalMetadata` or reading `isTemporary`.
  3. `message_file='true'` depends on per-file `tool_resource == null` (even when `agent_id` is present) and must be omitted when `tool_resource` is set; `additionalMetadata` cannot vary per file or suppress upstream `if (!agent_id)`.
  4. `onSuccess` needs `formData.get('message_file') === 'true'` to keep agent message attachments updating chip progress, and `initialExtendedFile` needs `filename: originalFile.name` immediately.

- **#1728 mock initialization** — `e2e/setup/authenticate.ts` uses the registration link and field IDs across locales. Under `e2e/specs/mock/`, `helpers.ts` supplies a first message whose checked text falls beyond Pico's 36-character title snippet. `pico-ux-plus-attach.spec.ts` and `pico-ux-visual-chat.spec.ts` send it from `/c/new` and wait for the chat form input to finish mounting. The visual chat suite starts with the sidebar collapsed because its bookmark filter shares the header's test ID.
- **#1728 mock CI** — The repository root `.github/workflows/ci.yml` runs the three composer suites (including P5) in `product-ui-tests` on pull requests targeting `main` and pushes to `main`. This replaces `apps/librechat/.github/workflows/playwright-mock.yml`, which GitHub Actions could not run from the subdirectory.
- **#1728 live check** — `scripts/night-sandbox/p-workbench-composer-live.mjs` and `scripts/night-sandbox/p-workbench-composer-live.test.mjs` at repository root cover the composer and multipart uploads. Production has no agents, so agent-chat uploads (`message_file=true` plus the conversation `agent_id`) are covered by `e2e/specs/mock/pico-ux-plus-attach.spec.ts` P5 and the unit tests. Cleanup matches submitted `file_id` values to `temp_file_id` in `GET /api/files` and verifies removal there. See `AGENTS.md` and `scripts/acceptance-daily.txt` for the manual and nightly commands.

### 7. 同步源锁（#1670 / #1728）

换基时同步核对以下源码断言。组件路径相对 `client/src/components/`。

- `tests/integration/test_ux_ctx_viewport.py` 的 `test_history_and_chrome_source_locks` 和 `test_nav_layout_type_and_school_docs` 锁定 `Chat/Input/ChatForm.tsx` 的 `PicoComposerToolbar` 接线、无 `sm:px-2`，以及 `Chat/Input/ComposerPlusMenu.tsx` 的 `composer-plus`。两处均无「默认权限」。同时核对 `Chat/Landing.tsx` 转发到 `PicoLanding.tsx`、首页工具栏与资料面板、`Chat/ComposerMaterials.tsx` 的学校材料和存档条布局，以及侧栏、会话菜单、`Chat/ChatView.tsx` 成品条和 `Chat/ResultPanel.tsx` 已移除的入口。
- `tests/integration/test_ux_sandbox_chrome.py` 的 `test_source_locks_composer_and_dead_chrome` 锁定同一 `ChatForm.tsx` 工具栏和 `ComposerPlusMenu.tsx` 加号、`Chat/Landing.tsx` 转发与 `PicoLanding.tsx` 加号、首页与中文词条无「调用技能与指令」。同时核对 `Chat/ChatView.tsx` 的 `MainDeliveryStrip`、`Chat/ResultPanel.tsx` 菜单及旧入口移除、`Chat/SandboxWebPane.tsx` 的关闭、重开和中文输入事件。

---

## Batch 1a-③a: Home, Header & ChatView (`#1683`, Refs `#1669`)

Scope paths checked against `19be8f60`:
`client/src/components/Chat/Landing.tsx`, `client/src/components/Chat/Header.tsx`, `client/src/components/Chat/ChatView.tsx`, `client/src/components/Chat/Footer.tsx`, `client/src/components/Chat/__tests__/Landing.agent-contact.spec.tsx`.

### 1. Upstream files retaining Pico call sites

| Upstream file (`apps/librechat/...`) | Retained call site / diff | Pico owner file(s) | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- | --- |
| `client/src/components/Chat/Landing.tsx` | One-line forward `export { default } from './PicoLanding'`; upstream module path stays for `ChatView` / route call sites. | `client/src/components/Chat/PicoLanding.tsx` | `client/src/components/Chat/Landing.tsx` — keep the forwarder and port the Pico home/two-row composer there during 1b. |
| `client/src/components/Chat/Header.tsx` | One-line forward `export { default } from './PicoHeader'`; upstream module path stays for `ChatView` / route call sites. | `client/src/components/Chat/PicoHeader.tsx` | `client/src/components/Chat/Header.tsx` — keep the forwarder and port the Pico centered 797px header (`OpenSidebar` + `ChatTitleEditor` + `ExportAndShareMenu`) there during 1b. |
| `client/src/components/Chat/ChatView.tsx` | Keeps `<MainDeliveryStrip />`, `assistantMessageIds`, the composer container and `<Header />` / `<Landing />` call sites; removes dead `ConversationStarters` and `Footer` imports. Pico state/intent/ledger/auto-open effects move to the hook; task bar and right rail move to chrome. | `client/src/hooks/Pico/usePicoChatViewState.ts`, `client/src/components/Chat/PicoChatChrome.tsx` | `client/src/components/Chat/ChatView.tsx` (check `packages/chat` split during 1b) — re-apply the minimal call-site additions. |
| `client/src/components/Chat/Footer.tsx` | Retained in place: default brand copy only changed to Pico (`+2/-4`); `ShareView.tsx` still imports it. | — | `client/src/components/Chat/Footer.tsx` — re-apply brand copy if still used by `ShareView.tsx` after 1b. |

### 2. Upstream files restored to `19be8f60` verbatim (`0/0` diff)

| Upstream file (`apps/librechat/...`) | Reason restored | Upstream v0.8.9 notes |
| --- | --- | --- |
| `client/src/components/Chat/__tests__/Landing.agent-contact.spec.tsx` | Removes the Pico dirty-patch mocks that only served the removed upstream `AgentContact` / `SplitText` path; Pico home tests live in Pico-owned specs. | Keep upstream verbatim on 1b upgrade. |

### 3. Pico-owned files in this area (not upstream)

- `client/src/components/Chat/PicoLanding.tsx` — Pico home greeting and two-row composer (materials, mode/plan switch, file picker, paste/send).
- `client/src/components/Chat/PicoHeader.tsx` — Pico centered 797px chat header (small-screen sidebar opener, title editor, export/share menu).
- `client/src/components/Chat/PicoChatChrome.tsx` — `PicoChatTaskBar` (`TaskRunBar` + ledger error + `ChangeConfirmBanner`) and `PicoChatResultRail` (`ResultPanel` + `PaneChatDock` + `PaneHandBack` + floating「结果区」button).
- `client/src/hooks/Pico/usePicoChatViewState.ts` — compact breakpoint, result-panel auto-open/manual close, open-site/office intent, task title, and task ledger/run state (`canCancelTask`, `cancellableRunId`, `runSteps`, `waitingAsk`, `runStatusLabel`).
- Tests: `client/src/hooks/Pico/__tests__/usePicoChatViewState.spec.ts`.

---

## Batch 1a-③b: Projects workspace (`#1684`, Refs `#1669`)

Scope path checked against `19be8f60`: `client/src/components/Projects/`.

### 1. Upstream files retaining Pico call sites

| Upstream file (`apps/librechat/...`) | Retained call site / diff | Pico owner file(s) | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- | --- |
| `client/src/components/Projects/ProjectWorkspace.tsx` | Replaced with 1-line forwarder `export { default } from './PicoProjectWorkspace';`. | `client/src/components/Projects/PicoProjectWorkspace.tsx` | `ProjectWorkspace.tsx` — re-apply Pico workspace component on 1b upgrade. |
| `client/src/components/Projects/ProjectsView.tsx` | Inline second-confirm delete buttons and error alert extracted; keeps Pico top bar, sort/search controls, create dialog and card layout; calls `<PicoProjectDeleteAction>` and `<PicoProjectDeleteError>`. | `client/src/components/Projects/PicoProjectDeleteAction.tsx` | `ProjectsView.tsx` — keep Pico top bar/sort/search wiring and delete action extraction. |
| `client/src/components/Projects/ProjectChatList.tsx` | Thin in-place enhancement retained: `preserveOrder`, `emptyNode`, pinned group protection and empty-state `loadMore` guard (`+38/-10`). | — (in place) | `ProjectChatList.tsx` — preserve the thin optional props during 1b. |

### 2. Pico-owned files in this area (not upstream)

- `client/src/components/Projects/PicoProjectWorkspace.tsx` — Pico 4-tab project workspace (动态/计划/任务/资产) and right configuration rail.
- `client/src/components/Projects/PicoProjectDeleteAction.tsx` — project delete trigger / second-confirm buttons and delete error alert.
- Tests: `client/src/components/Projects/__tests__/ProjectWorkspace.sortFilter.test.tsx`, `client/src/components/Projects/__tests__/PicoProjectDeleteAction.spec.tsx`.

---

## Batch 1a-④: Left sidebar (`#1685`, Refs `#1669`)

Scope paths checked against `19be8f60`: `client/src/components/UnifiedSidebar/`, `client/src/components/Conversations/`, `client/src/components/Nav/`.

### 1. Upstream files retaining Pico call sites

| Upstream file (`apps/librechat/...`) | Retained call site / diff | Pico owner file(s) | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- | --- |
| `client/src/components/UnifiedSidebar/Sidebar.tsx` | Replaced with 1-line forwarder `export { default } from './PicoSidebar';`. | `client/src/components/UnifiedSidebar/PicoSidebar.tsx` | `UnifiedSidebar/Sidebar.tsx` — re-apply Pico left rail on 1b upgrade. |
| `client/src/components/UnifiedSidebar/UnifiedSidebar.tsx` | Calls `useSyncPicoTaskConversations()` for focus/mount task-conversation sync. | `client/src/hooks/Pico/useSyncPicoTaskConversations.ts` | `UnifiedSidebar/UnifiedSidebar.tsx` — keep task-conversation sync hook call. |
| `client/src/components/UnifiedSidebar/ConversationsSection.tsx` | Thin in-place enhancement (+20/-7) retained with upstream `ConversationsSection.spec.tsx`. | — (in place) | `UnifiedSidebar/ConversationsSection.tsx` — preserve thin Pico conversation rows. |
| `client/src/components/UnifiedSidebar/__tests__/ConversationsSection.spec.tsx` | Thin upstream test adjustment retained in place (+1/-4). | — (in place) | `UnifiedSidebar/__tests__/ConversationsSection.spec.tsx` |
| `client/src/components/Conversations/ProjectsSection.tsx` | Uses Pico list sort/filter definitions and bar wrapper; keeps Pico projects section UI. | `client/src/components/Conversations/PicoProjectsListControls.tsx` | `Conversations/ProjectsSection.tsx` — keep Pico projects sort/filter wiring. |
| `client/src/components/Conversations/Conversations.tsx` | Thin in-place Pico status-map wiring and list styling retained. | — (in place) | `Conversations/Conversations.tsx` — preserve Pico conversation status map and styling. |
| `client/src/components/Conversations/Convo.tsx` | Thin in-place Pico ledger status and layout kept; dead `useState(true)` restored to `useState(false)`; rename goes through `hooks/Pico/usePicoRenameConvo` so the open chat's header title follows (#1815). | — (in place) | `Conversations/Convo.tsx` — preserve Pico ledger status, row layout and the `usePicoRenameConvo` call. |
| `client/src/components/Conversations/ConvoLink.tsx` | Thin in-place Pico row link layout and menu wiring retained. | — (in place) | `Conversations/ConvoLink.tsx` |
| `client/src/components/Conversations/ConversationEndpointIcon.tsx` | Thin in-place endpoint icon tweaks retained. | — (in place) | `Conversations/ConversationEndpointIcon.tsx` |
| `client/src/components/Conversations/ConvoOptions/ConvoOptions.tsx` | Thin in-place menu ordering/trigger retained. | — (in place) | `Conversations/ConvoOptions/ConvoOptions.tsx` |
| `client/src/components/Conversations/ConvoOptions/DeleteButton.tsx` | Thin in-place delete menu item retained. | — (in place) | `ConvoOptions/DeleteButton.tsx` |
| `client/src/components/Conversations/ConvoOptions/ProjectButton.tsx` | Thin in-place move-to-project menu item retained. | — (in place) | `ConvoOptions/ProjectButton.tsx` |
| `client/src/components/Nav/AccountSettings.tsx` | Thin in-place Pico account entry retained. | — (in place) | `Nav/AccountSettings.tsx` |
| `client/src/components/Nav/SearchBar.tsx` | Thin in-place Pico search entry retained. | — (in place) | `Nav/SearchBar.tsx` |
| `client/src/components/Nav/Settings/registry.tsx` | Thin in-place settings registry entry retained. | — (in place) | `Nav/Settings/registry.tsx` |
| `client/src/components/Nav/SettingsTabs/About/About.tsx` | Thin in-place Pico about entry retained. | — (in place) | `Nav/SettingsTabs/About/About.tsx` |
| `client/src/components/Nav/SettingsTabs/Account/Avatar.tsx` | Thin in-place Pico avatar fallback retained. | — (in place) | `Nav/SettingsTabs/Account/Avatar.tsx` |
| `client/src/components/Nav/SettingsTabs/General/ArchivedChatsModal.tsx` | Thin in-place Pico archived-chat wiring retained. | — (in place) | `Nav/SettingsTabs/General/ArchivedChatsModal.tsx` |
| `client/src/components/Nav/SettingsTabs/General/ArchivedChatsTable.tsx` | Thin in-place Pico archived-chat styling retained. | — (in place) | `Nav/SettingsTabs/General/ArchivedChatsTable.tsx` |

### 2. Upstream files restored to `19be8f60` verbatim (`0/0` diff)

| Upstream file (`apps/librechat/...`) | Reason restored | Upstream v0.8.9 notes |
| --- | --- | --- |
| `client/src/components/UnifiedSidebar/ExpandedPanel.tsx` | Dead Pico change (0 production references; only upstream tests). | Keep upstream verbatim on 1b upgrade. |
| `client/src/components/Conversations/__tests__/Conversations.test.tsx` | Pico `pico#1328` status test moved to `Conversations.picoStatus.test.tsx`; expired `TeacherTaskHome` test removed with dead component. | Keep upstream verbatim on 1b upgrade. |

### 3. Pico-owned files in this area (not upstream)

- `client/src/components/UnifiedSidebar/PicoSidebar.tsx` — Pico left rail (新对话/搜索/技能与连接器/我的文件/学校材料/项目夹/未分组会话).
- `client/src/components/Conversations/PicoProjectsListControls.tsx` — Pico project/inline-chat sort & filter definitions and `PicoListControlsBar` wrapper.
- `client/src/hooks/Pico/useSyncPicoTaskConversations.ts` — focus/mount task-conversation sync effect.
- `client/src/components/Nav/SettingsTabs/MyModelEndpoint/*` — sealed Pico personal endpoint settings (`pico#1349`, retained in place; not an upstream file).
- Deleted Pico-added dead files: `client/src/components/Conversations/TeacherTaskHome.tsx`, `client/src/components/Conversations/TeacherTaskHome.test.tsx` (0 production/test references).
- Tests: `client/src/hooks/Pico/__tests__/useSyncPicoTaskConversations.spec.ts`, `client/src/components/Conversations/__tests__/Conversations.picoStatus.test.tsx`, `client/src/components/Conversations/__tests__/ProjectsSection.sortFilter.test.tsx`, `client/src/components/Conversations/ConvoLink.test.tsx`, `client/src/components/Conversations/__tests__/ConversationEndpointIcon.test.tsx`.

---

## Batch 1a-⑤b: Style, routes & entry shell (`#1688`, Refs `#1669`)

Scope paths checked against `19be8f60`: `client/src/style.css`, `client/src/style/`, `client/src/main.jsx`, `client/src/routes/`, `client/src/components/Auth/`, `client/src/components/Endpoints/`, `client/src/components/Agents/Marketplace.tsx`, `client/src/components/Skills/buttons/SkillToggle.tsx`, `client/src/Providers/ChatContext.tsx`, `client/src/store/families.ts`, `client/vite.config.ts`, `client/index.html`.

Batch coverage: 21/21 upstream files (4 style/build entry + 17 routing/Auth/Endpoints).

### 1. Upstream files restored to `19be8f60` verbatim (`0/0` diff)

| Upstream file (`apps/librechat/...`) | Reason restored | Upstream v0.8.9 notes |
| --- | --- | --- |
| `client/src/style.css` | Pico styles moved to `client/src/style/pico-workbench.css`; `pico-tokens.css` import moved to `client/src/style/pico-workbench.css`; removed 2 empty Pico rule blocks and upstream whitespace drift. | Keep upstream verbatim on 1b upgrade; re-apply Pico overrides via `client/src/style/pico-workbench.css`. |
| `client/src/components/Auth/__tests__/Login.spec.tsx` | Pico `.pico-auth-*` / `green-500` theme assertions moved to `client/src/utils/__tests__/picoAuthTheme.spec.tsx`. | Keep upstream verbatim on 1b upgrade. |

### 2. Upstream files retaining Pico call sites

| Upstream file (`apps/librechat/...`) | Retained call site / diff | Pico owner file(s) | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- | --- |
| `client/src/main.jsx` | Imports `./style/pico-workbench.css` instead of `./style.css` (before `./mobile.css`); `pico-workbench.css` first imports `./pico-tokens.css`, then upstream `../style.css`, then declares the Pico overrides; drops `katex` CSS imports, renders before i18n init completion, and lazy-imports RUM bootstrap. | `client/src/style/pico-tokens.css`, `client/src/style/pico-workbench.css` | `client/src/main.jsx` — keep Pico style import order and bootstrap. |
| `client/vite.config.ts` | Adds `@vitejs/plugin-legacy` (Chrome 61 / Safari 12), disables auto service-worker registration (`injectRegister: false`), ignores `**/*-legacy*.js` in workbox globs; patches one line of highlight.js at build time so html / python code blocks render in the legacy build (#2023); keeps upstream node-polyfill shim/mermaid/sandpack chunks. | — (in place) | `client/vite.config.ts` — preserve legacy build and SW teardown settings. |
| `client/index.html` | Pico boot shell (`#pico-boot`), zh-CN default locale + light default theme scripts, stale workbox cleanup, Pico title/meta, boot failure fallback; RUM bootstrap moved to `main.jsx` (`bootstrap-entry` not in html). | — (in place) | `client/index.html` — keep Pico boot/theme shell; do not re-add `bootstrap-entry`. |
| `client/src/routes/index.tsx` | Imports needed lazy loaders from `./picoRoutes` and spreads `...picoWorkbenchRoutes`; keeps upstream routes in place (`lazy: loadChatRoute`, `lazy: loadRoot`, no `<ChatRoute />` in routes). | `client/src/routes/picoRoutes.tsx` | `client/src/routes/index.tsx` — re-apply lazy route wiring and Pico workbench route spread. |
| `client/src/routes/Search.tsx` | Renders inside `SearchStage`, adds idle hint copy, Pico shell gradient and Chinese search error toast. | — (in place) | `client/src/routes/Search.tsx` — keep `SearchStage` wrappers and copy. |
| `client/src/routes/Root.tsx` | Wraps shell in `pico-app` / `pico-shell-bg` and mounts `PicoIconSprite`. | `client/src/components/ui/pico-icons` | `client/src/routes/Root.tsx` — keep `pico-app` shell wrapper and icon sprite. |
| `client/src/routes/Dashboard.tsx` | Lazy-loads `./Layouts/Dashboard` instead of sync `element: <DashboardRoute />`. | — (in place) | `client/src/routes/Dashboard.tsx` — keep lazy dashboard route. |
| `client/src/routes/Layouts/Startup.tsx` | Falls back to `document.title = 'Pico'` when no `appTitle`. | — (in place) | `client/src/routes/Layouts/Startup.tsx` — keep Pico title fallback. |
| `client/src/Providers/ChatContext.tsx` | Adds non-throwing `useOptionalChatContext()` for Landing/tests outside provider. | — (in place) | `client/src/Providers/ChatContext.tsx` — keep optional context accessor. |
| `client/src/store/families.ts` | `useClearConvoState(true)` keeps root conversation key registered so `anySubmittingSelector` stays accurate (`pico#1328`). | — (in place) | `client/src/store/families.ts` — preserve root-key retention on skipFirst. |
| `client/src/components/Auth/AuthLayout.tsx` | Pico auth shell: `pico-app`, `PicoIconSprite`, `pico-auth-card` / `pico-card`, `pico-auth-link`, Pico title/logo fallback. | `client/src/components/ui/pico-icons` | `client/src/components/Auth/AuthLayout.tsx` — keep Pico auth card classes. |
| `client/src/components/Auth/Footer.tsx` | Uses `pico-auth-link` for privacy/terms links. | — (in place) | `client/src/components/Auth/Footer.tsx` — keep Pico auth link styling. |
| `client/src/components/Auth/Login.tsx` | Renders `getSsoLoginMessage` errors and clears `sso` query param; uses `pico-auth-link` for sign-up link. | `client/src/utils/getSsoLoginMessage.ts` | `client/src/components/Auth/Login.tsx` — keep SSO first-hop message handling and link class. |
| `client/src/components/Auth/LoginForm.tsx` | Uses `pico-auth-input` / `pico-auth-label` / `pico-auth-link` Pico auth styling classes. | `client/src/style/pico-tokens.css` | `client/src/components/Auth/LoginForm.tsx` — keep Pico auth class hooks. |
| `client/src/components/Auth/Registration.tsx` | Uses `pico-auth-input` / `pico-auth-label` / `pico-auth-link` Pico auth styling classes. | `client/src/style/pico-tokens.css` | `client/src/components/Auth/Registration.tsx` — keep Pico auth class hooks. |
| `client/src/components/Endpoints/Icon.tsx` | `UserAvatar` prefers Pico pixel-animal avatars (`pixelAnimalIdAtom`) before resolved image/fallback. | `client/src/store/pixelAnimal.ts` | `client/src/components/Endpoints/Icon.tsx` — keep pixel-animal avatar override. |
| `client/src/components/Endpoints/MessageEndpointIcon.tsx` | OpenAI / Azure / null endpoints render `WeiyujiMark` with `微与积` name and `#E8F4F8` background; drops upstream OpenAI color helper. | `client/src/components/Endpoints/WeiyujiMark.tsx` | `client/src/components/Endpoints/MessageEndpointIcon.tsx` — re-apply Weiyuji brand icon mapping. |
| `client/src/components/Agents/Marketplace.tsx` | Document title suffix uses `| Pico`. | — (in place) | `client/src/components/Agents/Marketplace.tsx` — keep Pico title suffix. |
| `client/src/components/Skills/buttons/SkillToggle.tsx` | Enabled/disabled track uses `var(--pico-accent)` / `var(--pico-line-2)`. | `client/src/style/pico-tokens.css` | `client/src/components/Skills/buttons/SkillToggle.tsx` — keep Pico token colors. |

### 3. Pico-owned files in this area (not upstream)

- `client/src/style/pico-workbench.css` — Pico style entry: imports `./pico-tokens.css`, then upstream `../style.css`, then the Pico workbench/dark chrome/result-panel/message typography overrides extracted from `style.css` (with the 2 empty rule blocks removed).
- `client/src/routes/picoRoutes.tsx` — Pico workbench route table (`picoWorkbenchRoutes`, 9 routes) and lazy route loaders moved out of `routes/index.tsx`.
- `client/src/utils/__tests__/picoAuthTheme.spec.tsx` — login screen Pico theme assertions (`.pico-auth-card`, `.pico-auth-input`, no `green-500` on login button).
- `client/src/style/pico-tokens.css` — pre-existing Pico token/selector overlay; import moved from `style.css` to `pico-workbench.css`.

---

## Batch 1a-②: Messages & streams (`#1686`, Refs `#1669`)

Scope paths checked against `19be8f60`:
`client/src/hooks/Messages/`, `client/src/hooks/SSE/`, `client/src/components/Chat/Messages/`, `client/src/components/Messages/`, `client/src/components/Chat/PaneChatDock.tsx`, `client/src/hooks/Endpoint/Icons.tsx`, `client/src/hooks/Endpoint/UnknownIcon.tsx`.

Batch coverage: 24/24 unique upstream files, missing 0 (6 upstream tests restored to `0/0`; 4 primary source files collapsed; 14 thin call sites at the snapshot, including the since-restored `MessageIcon.tsx`). Note: the `#1686` summary says 23 upstream files, but its table enumerates 10 + 14 thin call sites = 24 distinct files (`git diff --numstat 19be8f60 6994de56` at card snapshot = `+579/-307`); all 24 are covered below. The two later #1612 entries are additional to that snapshot.

### 1. Upstream files retaining Pico call sites

| Upstream file (`apps/librechat/...`) | Retained call site / diff | Pico owner file(s) | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- | --- |
| `client/src/hooks/Messages/useSubmitMessage.ts` | Keeps only the overlong-input alert guard and hook wiring: calls `picoSubmitTooLongMessage`, `preparePicoSubmitText`; forwards `conversation` and `user` dependencies. | `client/src/utils/picoSubmitPrompt.ts` | `client/src/hooks/Messages/useSubmitMessage.ts` — keep the thin Pico guard/prepare calls. |
| `client/src/components/Messages/Content/Error.tsx` | Keeps upstream typed provider error catalog; default and unknown-JSON branches call `humanizeChatErrorText` / `humanizeUnknownJsonError`. | `client/src/utils/picoChatError.ts` | Removed in v0.8.9 — carry the humanized error text helpers into the replacement renderer. |
| `client/src/hooks/SSE/useEventHandlers.ts` | Imports `hasRealConvoTitle`, `resolveFirstTurnTitle`, `persistConvoTitle`; `getConvoTitle` delegates first-turn snippet naming, root title events persist through the helper. Before writing messages and cache, `errorHandler` applies `picoStreamStartFailureText` only when `hasStreamStartFailed` is true. | `client/src/utils/picoConvoTitle.ts`, `client/src/utils/picoSse.ts` | Removed in v0.8.9 — carry title naming/persistence and marked start failure display into the replacement event handling. |
| `client/src/hooks/SSE/useResumableSSE.ts` | Keeps thin calls to `backfillOptimisticConvoTitle` / `withOptimisticConvoTitle` and passes upstream `getStreamStartFailureText` output and `streamStartFailed` metadata to `errorHandler`. | `client/src/utils/picoConvoTitle.ts`, `client/src/utils/picoSse.ts` | Removed in v0.8.9 — carry the start failure protocol and optimistic title backfill into the replacement SSE hook. |

### 2. Thin Pico call sites left in place (re-apply by table in 1b)

| Upstream file (`apps/librechat/...`) | Retained call site / diff | Pico owner file(s) | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- | --- |
| `client/src/Providers/index.ts` | Re-exports the artifact link context, provider and hook (#1612). | `client/src/Providers/PicoArtifactLinkContext.tsx` | `client/src/Providers/index.ts` — retain the context export. |
| `client/src/components/Chat/Messages/Content/MarkdownComponents.tsx` | Makes matching filenames in assistant inline code and bold text open the latest file in the result panel. Disables artifact links inside anchors (#1612). | `client/src/Providers/PicoArtifactLinkContext.tsx`, `client/src/components/ui/pico-icons` | `client/src/components/Chat/Messages/Content/MarkdownComponents.tsx` — retain the assistant code and strong renderers and the anchor boundary. |
| `client/src/components/Chat/Messages/HoverButtons.tsx` | Keeps copy + user-edit buttons on normal messages and the error-message retry branch (`error === true` → `regenerateEnabled` regenerate button); removes voice, fork, feedback, normal-message regenerate and continue controls (`+4/-113`). | — (in place) | Moved/removed in v0.8.9 — re-apply slim button set and keep the error-message regenerate retry branch. |
| `client/src/components/Chat/Messages/Content/ContentParts.tsx` | Renders `PicoThinkingChain` (`collectThinkText`), skips `THINK` parts in the product column, and shows the chain for the latest turn (`+20/-4`). | `client/src/components/Chat/Messages/PicoThinkingChain.tsx`, `client/src/utils/picoThinking.ts` | Moved/removed in v0.8.9 — re-apply thinking-chain slot and THINK filtering. |
| `client/src/components/Chat/Messages/Content/MessageContent.tsx` | Filters user-visible text through `stripPicoControlMarkers` (`isCreatedByUser` only) before rendering Markdown/MarkdownLite/plain text, so Pico ledger/workspace control markers never show in user bubbles. | `client/src/utils/picoControlMarkers.ts` | Moved/removed in v0.8.9 — re-apply user-message control-marker filtering in the replacement renderer. |
| `client/src/components/Chat/Messages/Content/markdownConfig.ts` | Imports `katex/dist/katex.min.css` and `copy-tex.js` (`+2/-0`). | — (in place) | Moved/removed in v0.8.9 — re-apply KaTeX imports where markdown config lives. |
| `client/src/components/Chat/Messages/Message.tsx` | Renders `<TurnPointsFooter>` under `MessageRender`. | `client/src/components/Chat/TurnPointsFooter.tsx` | Moved/removed in v0.8.9 — re-apply turnover points footer slot. |
| `client/src/components/Chat/Messages/MessageParts.tsx` | Renders `<TurnPointsFooter>` and `<PicoMessageIcon>`, drops `overflow-hidden` on the avatar wrapper (`+5/-3`). | `client/src/components/Chat/TurnPointsFooter.tsx`, `client/src/components/Chat/Messages/PicoMessageIcon.tsx` | Moved/removed in v0.8.9 — re-apply footer, chat avatar and wrapper class. |
| `client/src/components/Chat/Messages/ui/MessageRender.tsx` | Renders `<PicoMessageIcon>`, drops `fontSizeAtom`, moves timestamp/label to `sr-only` header, uses `pico-type-body` content class (`+6/-9`). | `client/src/style/pico-workbench.css`, `client/src/components/Chat/Messages/PicoMessageIcon.tsx` | Moved/removed in v0.8.9 — re-apply chat avatar, header dedupe and Pico body typography class. |
| `client/src/components/Chat/Messages/SearchMessage.tsx` | Renders `<PicoMessageIcon>` alongside the `picoAssistantLabel` label (`+4/-3`). | `client/src/utils/picoFace.ts`, `client/src/components/Chat/Messages/PicoMessageIcon.tsx` | Moved/removed in v0.8.9 — re-apply chat avatar and Pico assistant label. |
| `client/src/components/Messages/MessageContent.tsx` | Renders `<TurnPointsFooter>` under `ContentRender` (`+5/-0`). | `client/src/components/Chat/TurnPointsFooter.tsx` | Moved/removed in v0.8.9 — re-apply turnover points footer slot. |
| `client/src/components/Messages/ContentRender.tsx` | Renders `<PicoMessageIcon>` and drops `overflow-hidden` on the avatar wrapper (`+3/-3`). | `client/src/components/Chat/Messages/PicoMessageIcon.tsx` | Moved/removed in v0.8.9 — re-apply chat avatar and wrapper class. |
| `client/src/hooks/Messages/useMessageActions.tsx` | Agent/assistant/sender labels pass through `picoAssistantLabel` (`+4/-3`). | `client/src/utils/picoFace.ts` | Moved/removed in v0.8.9 — re-apply Pico assistant label mapping. |
| `client/src/hooks/Endpoint/Icons.tsx` | OpenAI / Azure endpoint icons map to `WeiyujiIcon` (`WeiyujiMark`) (`+7/-4`). | `client/src/components/Endpoints/WeiyujiMark.tsx` | Moved/removed in v0.8.9 — re-apply Weiyuji brand icon mapping. |
| `client/src/hooks/Endpoint/UnknownIcon.tsx` | OpenAI asset maps to `assets/weiyuji-mark.svg` (`+1/-1`). | `client/src/components/Endpoints/WeiyujiMark.tsx` | Moved/removed in v0.8.9 — re-apply Weiyuji asset path. |

### 3. Upstream files restored to `19be8f60` verbatim (`0/0` diff)

| Upstream file (`apps/librechat/...`) | Reason restored | Upstream v0.8.9 notes |
| --- | --- | --- |
| `client/src/hooks/Messages/__tests__/useSubmitMessage.spec.ts` | 6 Pico project-context / Pico-User / stale-project cases + overlong check moved to `client/src/utils/__tests__/picoSubmitPrompt.spec.ts`; restored suite green. **Since then Pico cases were added back in place** (`#1713` unfinished new chat never rebinds, `#1798` over-limit returns `false`, `#1799` unreadable project instruction alerts and returns `false`), so the file is no longer `0/0`. | Move those Pico cases to a Pico spec before taking upstream verbatim on 1b. |
| `client/src/components/Messages/Content/__tests__/Error.spec.tsx` | `#1627` Pico interrupted-reply cases split into `client/src/utils/__tests__/picoChatError.spec.ts` (pure copy) and `client/src/components/Messages/Content/__tests__/Error.pico.spec.tsx` (component render); restored suite green. | Keep upstream verbatim on 1b upgrade. |
| `client/src/hooks/SSE/__tests__/useEventHandlers.spec.ts` | 2 `getConvoTitle` cases moved to `client/src/utils/__tests__/picoConvoTitle.test.ts`; restored suite green. | Keep upstream verbatim on 1b upgrade. |
| `client/src/hooks/SSE/__tests__/useResumableSSE.spec.ts` | The upstream serialized start error assertion passes unchanged (40/40 including the title case). `client/src/hooks/SSE/__tests__/picoStreamStart.spec.tsx` covers the real handler, message cache, stop button and retries. **`#1799` added one Pico case in place** (a deduped start that resumes writes the first-turn title back), so the file is no longer `0/0`; this suite is not in the CI client jest list. | Move that Pico case to a Pico spec, then keep upstream verbatim on 1b upgrade; preserve Pico humanized copy in Pico tests. |
| `client/src/components/Chat/Messages/MessageIcon.tsx` | Restored the upstream URL, agent and user rendering paths. Chat and search select `client/src/components/Chat/Messages/PicoMessageIcon.tsx` at the call sites above. | Moved/removed in v0.8.9 — reconnect the adapter to the upstream user avatar and comparator. |
| `client/src/components/Chat/Messages/__tests__/MessageIcon.render.test.tsx` | All 9 upstream render-cycle cases pass unchanged. The 4 original Pico cases and chat/search coverage live in `client/src/utils/__tests__/picoMessageIcon.spec.tsx`. | Keep upstream verbatim on 1b upgrade. |
| `client/src/components/Chat/Messages/Content/__tests__/ContentParts.test.tsx` | 2 thinking-chain / THINK-column cases moved to `client/src/utils/__tests__/picoContentParts.spec.tsx`; restored suite green. | Keep upstream verbatim on 1b upgrade. |

### 4. Pico-owned files in this area (not upstream)

- `client/src/components/Chat/Messages/PicoMessageIcon.tsx` — Reuses `arePropsEqual` and passes user messages through to upstream `MessageIcon`. AI messages keep `WeiyujiMark` (微与积) even with a model URL or agent avatar. `Content/Parts/SteerPart.tsx` only passes user messages to upstream. Share avatars stay separate.
- `client/src/utils/picoSubmitPrompt.ts` — Project context prefix/bindings, secret-like binding filter, overlong input message (100000 chars), pending-convo binding, and Pico-User/workspace/expert prefix concatenation (keeps workspace prefix logic in lockstep with `WorkspaceSelector` without importing the component into the prompt hook path).
- `client/src/utils/picoChatError.ts` — `humanizeChatErrorText` and `humanizeUnknownJsonError` (including `#1627` interrupted stream copy and unknown JSON field humanizing).
- `client/src/utils/picoConvoTitle.ts` — existing title helpers extended with `hasRealConvoTitle`, `resolveFirstTurnTitle`, `persistConvoTitle`, `backfillOptimisticConvoTitle`, `withOptimisticConvoTitle`.
- `client/src/utils/picoSse.ts` — `splitSseEvents`, upstream start error serialization (`getStreamStartFailureText`) and Pico display text (`picoStreamStartFailureText`) tested in `client/src/utils/__tests__/picoSse.test.ts`.
- `client/src/components/Chat/PaneChatDock.tsx` — existing Pico-owned dock now imports `humanizeChatErrorText` from `~/utils/picoChatError` instead of the v0.8.9-removed upstream `Messages/Content/Error` path.
- Tests: `client/src/utils/__tests__/picoSubmitPrompt.spec.ts`, `client/src/utils/__tests__/picoChatError.spec.ts`, `client/src/components/Messages/Content/__tests__/Error.pico.spec.tsx`, `client/src/utils/__tests__/picoMessageIcon.spec.tsx`, `client/src/utils/__tests__/picoContentParts.spec.tsx`, plus migrated cases in `client/src/utils/__tests__/picoConvoTitle.test.ts` and `client/src/utils/__tests__/picoSse.test.ts`.

---

## Batch 1a-⑤a: Server API, shared packages & root config/E2E (`#1687`, Refs `#1669`)

Scope paths checked against `19be8f60`:
`api/`, `packages/`, `e2e/specs/mock/conversation-management.spec.ts`, `.env.example`, `package.json`, `client/package.json`.

Including the two endpoint files from #1747, this section covers 33 upstream files (11 `api/` + 18 `packages/` + 4 root/E2E).

### 1. Upstream files restored to `19be8f60` verbatim (`0/0` diff)

| Upstream file (`apps/librechat/...`) | Reason restored | Upstream v0.8.9 notes |
| --- | --- | --- |
| `api/server/services/AuthService.spec.js` | Two `sameSite` cookie tests moved to `api/server/services/AuthService.picoSso.spec.js`. | Keep upstream verbatim on 1b upgrade; re-apply Pico SSO cookie assertions in the Pico spec. |
| `packages/api/src/utils/env.spec.ts` | Three Pico membership/`PICO_MEMBERSHIP_ID` tests moved to `packages/api/src/utils/picoMembership.spec.ts`. | Keep upstream verbatim on 1b upgrade. |
| `packages/api/src/endpoints/openai/llm.spec.ts` | Two `pico_plan` tests moved to `packages/api/src/endpoints/openai/llm.picoPlan.spec.ts`. | Keep upstream verbatim on 1b upgrade. |
| `packages/api/src/utils/files.spec.ts` | Chinese Pico ledger upload-error test moved to `packages/api/src/utils/picoUploadErrors.spec.ts`. | Keep upstream verbatim on 1b upgrade. |
| `e2e/specs/mock/conversation-management.spec.ts` | H1-H3 conversation-menu Pico test moved to `e2e/specs/mock/pico-conversation-menu.spec.ts`. | Keep upstream verbatim on 1b upgrade. |

### 2. Upstream files retaining Pico call sites / minimal mock

| Upstream file (`apps/librechat/...`) | Retained call site / diff | Pico owner file(s) | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- | --- |
| `api/server/controllers/agents/client.js` | Imports `runPicoSteerStream` and wraps `run.processStream(...)` in it (`+8/-5`); `forwardSteersToPico` moved out. | `api/server/services/picoSteer.js` | `api/server/controllers/agents/client.js` — keep the one-line import and stream wrapper. |
| `api/server/services/Files/process.js` | Imports `ingestComposerUpload` from `./picoOfficeIngest` and calls it at both composer upload entry points (`+3/-0`); helper moved out. | `api/server/services/Files/picoOfficeIngest.js` | `api/server/services/Files/process.js` — keep both call sites. |
| `api/server/services/Files/process.spec.js` | Retains only the 4-line `jest.mock('./picoOfficeIngest', () => ({ ingestComposerUpload: jest.fn().mockResolvedValue(null) }))` block; Pico test moved to `process.picoIngest.spec.js`. Mock is required because upstream upload tests use fake file paths that would otherwise reach `picoOfficeIngest` and fail. | `api/server/services/Files/process.picoIngest.spec.js` | Keep the minimal mock if upstream specs still exercise fake upload paths. |
| `api/server/services/AuthService.js` | `setAuthTokens` accepts optional `{ sameSite: 'lax' \| 'strict' }` and uses it for `refreshToken` / `token_provider` cookies (`+8/-3`). Source-locked by `tests/unit/test_edu_sso_firsthop.py` (`options.sameSite === 'lax' ? 'lax' : 'strict'`). | — (in place) | `api/server/services/AuthService.js` — keep the SameSite option and default `strict`. |
| `api/server/controllers/agents/steer.js` | On `202`, calls `forwardPicoSteers(req.body.conversationId)` after sending the queued response. | `api/server/services/picoSteer.js` | `api/server/controllers/agents/steer.js` — keep the 202 forward hook. |
| `api/server/index.js` | Seeds the Pico demo user, mounts `picoChatSizeLimit` on `/api/agents/chat` and `/api/ask`, mounts `/api/pico` and `/p` public root. | `api/server/services/picoSeedDemoUser.js`, `api/server/middleware/picoChatSizeLimit.js`, `api/server/routes/pico.js` | `api/server/index.js` — preserve Pico startup seed, size-limit mount and routes. |
| `api/server/routes/auth.js` | Adds public `GET /edu-sso` route via `eduSsoController`. | `api/server/routes/eduSso.js` | `api/server/routes/auth.js` — keep the public SSO first-hop route. |
| `api/server/routes/index.js` | Re-exports `pico` routes module. | `api/server/routes/pico.js` | `api/server/routes/index.js` — keep the `pico` export. |
| `api/server/routes/agents/chat.js` | Retains the route-level `picoChatSizeLimit` mount after `const router = express.Router()` (`+2/-0`). `api/server/index.js` mounts the same middleware before routers, but `api/server/experimental.js` also mounts the chat routes without that server-level mount; keeping the route-level mount preserves the 413 limit on both entry points. | — (in place) | `api/server/routes/agents/chat.js` — keep the route-level size-limit mount for `experimental.js` parity. |
| `api/server/utils/fallback.js` | Expands static-asset extension list to document/archive/media suffixes so stale attachment URLs 404 instead of returning SPA `index.html`. | — (in place) | `api/server/utils/fallback.js` — preserve the extended 404 extension list. |
| `packages/api/src/utils/env.ts` | Imports `picoMembershipFields` / `replacePicoMembershipPlaceholder` and re-exports `picoMembershipFromUser` for compatibility; `createSafeUser` keeps validated `eduId`/`eduSchoolId`, `processSingleValue` resolves `{{PICO_MEMBERSHIP_ID}}` (`+18/-4`). | `packages/api/src/utils/picoMembership.ts` | `packages/api/src/utils/env.ts` — keep the re-export and safe-user/placeholder hooks. |
| `packages/api/src/endpoints/openai/llm.ts` | Strips `pico_plan` from constructor options and forwards it only through `modelKwargs` when `true` (`+11/-1`). | — (in place) | `packages/api/src/endpoints/openai/llm.ts` — keep `pico_plan` as extra-body model kwarg. |
| `packages/api/src/endpoints/config/endpoints.ts` | Copies the effective boolean `titleConvo` into each request’s endpoint entries so `shouldFetchTitle` can skip disabled title generation (#1747). | In place, consumed by `client/src/hooks/SSE/useEventHandlers.ts` | `packages/api/src/endpoints/config/endpoints.ts` — preserve `endpoints.all` precedence over custom or built-in settings before `orderEndpointsConfig`. |
| `packages/api/src/endpoints/config/endpoints.spec.ts` | Tests `titleConvo` precedence, omission, custom endpoints and isolation across requests (#1747). | `packages/api/src/endpoints/config/endpoints.ts` | `packages/api/src/endpoints/config/endpoints.spec.ts` — retain the cases in the `getEndpointsConfig` suite. |
| `packages/api/src/utils/files.ts` | Adds Chinese Pico ledger error phrases to `USER_FACING_UPLOAD_ERRORS` (`+4/-0`). | `api/server/services/Files/picoOfficeIngest.js` (message producer) | `packages/api/src/utils/files.ts` — keep Pico ledger error phrases user-facing. |
| `packages/data-provider/src/createPayload.ts` | Imports `picoSkillMarker` from `./picoSkillMarker` and prepends the marker to string payload text (`+5/-0`); 19-line helper moved out. | `packages/data-provider/src/picoSkillMarker.ts` | `packages/data-provider/src/createPayload.ts` — keep the marker import and prepend call. |
| `packages/data-provider/src/config.ts` | Adds `'pico'` to `visionModels` (`+1/-0`). | — (in place) | `packages/data-provider/src/config.ts` — keep `pico` recognized as vision model. |
| `packages/data-provider/src/schemas.ts` | Adds `pico_plan` to `tConversationSchema`, `tQueryParamsSchema` and `openAIBaseSchema` (`+5/-0`). | — (in place) | `packages/data-provider/src/schemas.ts` — keep `pico_plan` optional turn-scoped flag. |
| `packages/data-schemas/src/schema/user.ts` | Adds `eduId` / `eduSchoolId` fields and partial unique index on `eduId` (`+11/-0`). | — (in place) | `packages/data-schemas/src/schema/user.ts` — keep Pico SSO tenant keys/index. |
| `packages/data-schemas/src/types/user.ts` | Adds `eduId?: string` / `eduSchoolId?: string` to `IUser` (`+2/-0`). | — (in place) | `packages/data-schemas/src/types/user.ts` — keep the interface fields. |
| `packages/client/src/components/DataTable/DataTable.tsx` | Adds optional `manualSorting` / `emptyState`, client-side sorted row model and `TableDataRow` choice (`+15/-9`). | — (in place) | `packages/client/src/components/DataTable/DataTable.tsx` — preserve manualSorting/emptyState behavior. |
| `packages/client/src/components/DataTable/DataTable.types.ts` | Adds optional `manualSorting` / `emptyState` props (`+2/-0`). | — (in place) | `packages/client/src/components/DataTable/DataTable.types.ts` — keep the optional props. |
| `packages/client/src/components/DataTable/DataTableComponents.tsx` | Exports `TableDataRow` alongside `MemoizedTableRow` (`+2/-2`). | — (in place) | `packages/client/src/components/DataTable/DataTableComponents.tsx` — keep the exported non-memo row. |
| `packages/client/src/components/DropdownPopup.tsx` | Adds `data-testid={item.id}` on menu items (`+1/-0`). | — (in place) | `packages/client/src/components/DropdownPopup.tsx` — keep the test-id hook. |
| `packages/client/src/components/index.ts` | Exports `DataTable as DataTableV2` and `TableColumn` (`+1/-0`). | — (in place) | `packages/client/src/components/index.ts` — keep the `DataTableV2` export. |
| `.env.example` | Local preview defaults to `MONGO_URI` port `27117` (`+1/-1`). Compose uses `27017`. | — (in place) | `.env.example` — preserve the local preview default. |
| `package.json` | Adds Pico runtime dependencies (`@opentelemetry/sdk-node`, `@react-spring/web`, `react-window`, `winston-daily-rotate-file`) (`+6/-0`). | — (in place) | `package.json` — preserve the runtime dependencies (lockfiles untouched in 1a). |
| `client/package.json` | Adds `@vitejs/plugin-legacy` and pins `vite` to `~8.1.6` (`+2/-1`). | — (in place) | `client/package.json` — preserve the legacy build dependencies (lockfiles untouched in 1a). |

### 3. Pico-owned files in this area (not upstream)

- `api/server/services/picoSteer.js` — owns `forwardSteersToPico` and `runPicoSteerStream` (steer forwarder + stream register/unregister) alongside the existing steer helpers.
- `api/server/services/Files/picoOfficeIngest.js` — owns `ingestComposerUpload` alongside ledger ingest; upstream `process.js` only calls the exported helper.
- `packages/api/src/utils/picoMembership.ts` — `picoMembershipFromUser`, `picoMembershipFields` and `replacePicoMembershipPlaceholder`; `env.ts` re-exports `picoMembershipFromUser` for compatibility.
- `packages/data-provider/src/picoSkillMarker.ts` — `picoSkillMarker` manual-skill marker builder moved out of `createPayload.ts`.
- Tests: `api/server/services/AuthService.picoSso.spec.js`, `api/server/services/Files/process.picoIngest.spec.js`, `packages/api/src/utils/picoMembership.spec.ts`, `packages/api/src/endpoints/openai/llm.picoPlan.spec.ts`, `packages/api/src/utils/picoUploadErrors.spec.ts`, `packages/data-provider/specs/picoSkillMarker.spec.ts`, `e2e/specs/mock/pico-conversation-menu.spec.ts`.

### 4. Audit notes

- **`picoChatSizeLimit` entrypoints**: `api/server/index.js` mounts `picoChatSizeLimit` before routers, but `api/server/experimental.js` also mounts the chat routes without that server-level mount. The route-level mount in `api/server/routes/agents/chat.js` is kept (`+2/-0`) so both entry points enforce the 413 limit.
- **`process.spec.js` minimal mock**: upstream tests pass fake upload paths; without mocking `picoOfficeIngest.ingestComposerUpload`, those paths would reach ledger ingest and fail. The 4-line mock is kept in the upstream spec; the Pico test lives in `process.picoIngest.spec.js`.
- **`AuthService.js` source lock**: `tests/unit/test_edu_sso_firsthop.py` pins the literal `options.sameSite === 'lax' ? 'lax' : 'strict'`; the implementation stays upstream-adjacent in place.

---

## Batch 1a-⑤c: Internationalization overlay (`#1689`, Refs `#1669`)

Scope paths checked against `19be8f60`: `client/src/locales/zh-Hans/translation.json`, `client/src/locales/en/translation.json`, `client/src/locales/i18n.ts`, `client/src/store/language.ts`, `client/src/hooks/useLocalize.ts`, `client/src/@types/i18next.d.ts`.

Batch coverage: 6/6 upstream files (2 restored verbatim, 4 retain thin Pico call sites).

### 1. Upstream files restored to `19be8f60` verbatim (`0/0` diff)

| Upstream file (`apps/librechat/...`) | Reason restored | Upstream v0.8.9 notes |
| --- | --- | --- |
| `client/src/locales/zh-Hans/translation.json` | Pico Chinese brand/wording overrides and upstream missing-translation backfill moved to `client/src/locales/pico/` overlay; 28 dead Pico-only keys dropped (0 references repo-wide). | Keep upstream verbatim on 1b upgrade; overlay merges after upstream `zh-Hans` (drop backfill entries once upstream supplies them). |
| `client/src/locales/en/translation.json` | Pico active English keys and `com_nav_stop_generating` copy moved to `client/src/locales/pico/en.override.json`; 10 dead Pico-only keys dropped. | Keep upstream verbatim on 1b upgrade; overlay merges after upstream `en`. |

### 2. Upstream files retaining Pico call sites

| Upstream file (`apps/librechat/...`) | Retained call site / diff | Pico owner file(s) | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- | --- |
| `client/src/locales/i18n.ts` | Imports merged `picoTranslationEn` / `picoTranslationZhHans`, `PICO_DEFAULT_LOCALE`, and locale helpers from `./pico/picoI18n`; keeps `zh-Hans` default and bare-`en` → `zh-Hans` fallback. | `client/src/locales/pico/picoI18n.ts`, `client/src/locales/pico/*.json` | `client/src/locales/i18n.ts` — keep overlay imports, default locale and fallback wiring. |
| `client/src/store/language.ts` | `defaultLang` delegates to `resolvePicoInitialLocale(...)`; re-exports `PICO_DEFAULT_LOCALE`. | `client/src/locales/pico/picoI18n.ts` | `client/src/store/language.ts` — keep delegate to `resolvePicoInitialLocale`. |
| `client/src/hooks/useLocalize.ts` | `TranslationKeys` unions `keyof typeof picoTranslationEn` with upstream `translationEn` keys. | `client/src/locales/pico/picoI18n.ts` | `client/src/hooks/useLocalize.ts` — keep overlay key union when upstream moves types to `packages/client`. |
| `client/src/@types/i18next.d.ts` | `resources.translation` is `typeof translationEn & typeof picoTranslationEn` so `strictKeyChecks: true` accepts active Pico keys. | `client/src/locales/pico/picoI18n.ts` | `client/src/@types/i18next.d.ts` — keep merged resource type. |

### 3. Pico-owned files in this area (not upstream)

- `client/src/locales/pico/zh-Hans.brand.json` — 121 Pico brand/wording overrides + 3 active Pico-only keys (124 entries, long-term maintained).
- `client/src/locales/pico/zh-Hans.upstream-backfill.json` — mechanically extracted 702 upstream missing `zh-Hans` translations from the old table (delete entries upstream supplies on 1b).
- `client/src/locales/pico/en.override.json` — 3 active Pico English keys + `com_nav_stop_generating` (4 entries).
- `client/src/locales/pico/picoI18n.ts` — `PICO_DEFAULT_LOCALE`, merged `picoTranslationEn` / `picoTranslationZhHans` (`{ ...upstream, ...backfill, ...brand }`), and helpers `resolvePicoInitialLocale`, `persistPicoDefaultLocale`, `syncPicoDocumentLanguage`.
- Tests: `client/src/utils/__tests__/picoI18nOverlay.spec.ts`.

---

### Deleted upstream files (accounted for 1b)

| Upstream file (`apps/librechat/...`) | Reason deleted | Upstream v0.8.9 notes |
| --- | --- | --- |
| `client/src/components/Chat/Menus/Bookmarks/BookmarkMenuItems.tsx` | Removed from Pico chat menu during earlier sidebar/menu cleanup; 0 references. | Do not restore unless v0.8.9 replacement needs menu hooks. |
| `client/src/hooks/Nav/useUnifiedSidebarLinks.ts` | Removed from Pico sidebar navigation during earlier sidebar cleanup; 0 references. | Do not restore; sidebar links live in Pico-owned sidebar components. |

# Upstream

Source: https://github.com/danny-avila/LibreChat

- Repository: `danny-avila/LibreChat`
- First import base in this repo: `19be8f60` (closest upstream commit: `f7bc50ae5b752e50fab7f97ee00531ca1264ea05`, 2026-07-28, v0.8.7 lineage)
- Planned upgrade target (1b): v0.8.9 `d4e85d2205c78413ee27d631d7e3b7313556f21d` (2026-11-17)

This ledger records every Pico modification to upstream LibreChat files, the call sites retained for 1b rebasing, and the matching upstream locations in v0.8.9. Batches ②–⑤ append new sections below.

---

## Batch 1a-①: Composer & Input (`#1670`, Refs `#1669`)

Scope paths checked against `19be8f60`:
`client/src/components/Chat/Input/`, `client/src/hooks/Input/`, `client/src/hooks/Files/`, `client/src/utils/files.ts`, `client/src/utils/index.ts`.

### 1. Upstream files retaining Pico call sites

| Upstream file (`apps/librechat/...`) | Retained call site / diff | Pico owner file(s) | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- | --- |
| `client/src/components/Chat/Input/ChatForm.tsx` | Calls `usePicoComposer(...)`, renders `<PicoComposerToolbar>` slot, keeps one-row composer layout (`data-testid="composer-one-row"`), removes `BadgeRow` / `AudioRecorder` / `TokenUsage` (see config audit below), forwards `conversation?.pico_plan` and `stableSetConversation` in `ChatFormWrapper`. | `client/src/hooks/Pico/usePicoComposer.ts`, `client/src/components/Chat/Input/ComposerPlusMenu.tsx` | `client/src/components/Chat/Input/ChatForm.tsx` (check `packages/chat` split during 1b) |
| `client/src/hooks/Input/useTextarea.ts` | Replaces inline `handlePaste` + document capture listener with single `usePicoPaste(...)` call. | `client/src/hooks/Pico/usePicoPaste.ts` | `client/src/hooks/Input/useTextarea.ts` |
| `client/src/hooks/Files/useFileHandling.ts` | Calls `applyPicoUploadForm(...)` in `startUpload` (replaces upstream `if (!agent_id)` block), calls `shouldShortCircuitAgentUpload(agent_id, formData)` + trailing `refetchQueries` in `onSuccess`, sets `filename: originalFile.name` on `initialExtendedFile`. | `client/src/utils/picoUploadForm.ts`, `client/src/utils/picoPendingConvo.ts` | `client/src/hooks/Files/useFileHandling.ts` |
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
| `client/src/hooks/Files/__tests__/useFileHandling.test.ts` | Pico upload assertions moved to `client/src/utils/__tests__/picoUploadForm.spec.ts`. Two upstream assertions (`does not enter assistants upload path when override is agents` expecting `message_file === null`, and `falls back to "default" when no conversation endpoint and no override` expecting `conversationId === null`) intentionally contradict Pico upload behavior; upstream jest is outside CI. | Keep upstream verbatim on 1b upgrade. |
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
- `client/src/hooks/Pico/usePicoPaste.ts` — Clipboard file/text paste handler and document capture-phase listener.
- `client/src/utils/picoUploadRoute.ts` — Single-destination upload route resolver (`resolveUploadRoute`).
- `client/src/utils/picoUploadForm.ts` — Lazy `pending_*` conversation binding, default `message_file='true'`, and agent upload `onSuccess` short-circuit rule.
- Tests: `client/src/hooks/Pico/__tests__/usePicoComposer.spec.tsx`, `client/src/hooks/Pico/__tests__/usePicoPaste.spec.tsx`, `client/src/utils/__tests__/picoUploadForm.spec.ts`, `client/src/utils/__tests__/picoResolveUploadRoute.spec.ts`.

### 6. Audit notes (upstream config switches & upload metadata)

- **`BadgeRow` / `AudioRecorder` / `TokenUsage` in `ChatForm.tsx`**:
  - `BadgeRow`: Upstream `hideBadgeRow` only exists on `modelSpecs.list[]` entries (Pico does not define `modelSpecs`), and `BadgeRow.tsx` still mounts `<BadgeRowProvider>`, a wrapper `<div>`, and `<ToolDialogs />` even when `showEphemeralBadges={false}`. Kept removed in `ChatForm.tsx`.
  - `AudioRecorder`: Controlled by Recoil `store.speechToText`, which defaults to `true` via `atomWithLocalStorage('speechToText', true)` and can be re-enabled from settings/localStorage. Kept removed in `ChatForm.tsx`.
  - `TokenUsage`: Upstream checks `startupConfig?.interface?.contextUsage === false` (defaults to `true` in `packages/data-provider/src/config.ts`). Current `librechat.yaml` and `e2e/config/librechat.e2e.yaml` do not set `interface.contextUsage: false` and are outside this card's scope; restoring `<TokenUsage />` here would expose the meter unexpectedly. Kept removed for now; can return to upstream once `interface.contextUsage: false` is set in config during 1b.
- **Why `useFileHandling.ts` cannot use `additionalMetadata` alone**:
  1. `additionalMetadata` is built at render time, whereas `ensurePendingConvoId()` must run lazily on actual upload so `/c/new` never writes `sessionStorage['pico:pendingConvo']` before a file is uploaded.
  2. Drag-and-drop (`useDragHelpers.ts`) and paste (`usePicoPaste.ts`) go through `useFileUploadRouter.ts` -> parameterless `useFileHandling()`, without passing `additionalMetadata` or reading `isTemporary`.
  3. `message_file='true'` depends on per-file `tool_resource == null` (even when `agent_id` is present) and must be omitted when `tool_resource` is set; `additionalMetadata` cannot vary per file or suppress upstream `if (!agent_id)`.
  4. `onSuccess` needs `formData.get('message_file') === 'true'` to keep agent message attachments updating chip progress, and `initialExtendedFile` needs `filename: originalFile.name` immediately.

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
| `client/src/components/Conversations/Convo.tsx` | Thin in-place Pico ledger status and layout kept; dead `useState(true)` restored to `useState(false)`. | — (in place) | `Conversations/Convo.tsx` — preserve Pico ledger status and row layout. |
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
| `client/src/style.css` | Pico styles moved to `client/src/style/pico-workbench.css`; `pico-tokens.css` import moved to `client/src/main.jsx`; removed 2 empty Pico rule blocks and upstream whitespace drift. | Keep upstream verbatim on 1b upgrade; re-apply Pico overrides via `main.jsx` imports. |
| `client/src/components/Auth/__tests__/Login.spec.tsx` | Pico `.pico-auth-*` / `green-500` theme assertions moved to `client/src/utils/__tests__/picoAuthTheme.spec.tsx`. | Keep upstream verbatim on 1b upgrade. |

### 2. Upstream files retaining Pico call sites

| Upstream file (`apps/librechat/...`) | Retained call site / diff | Pico owner file(s) | Upstream v0.8.9 location & 1b notes |
| --- | --- | --- | --- |
| `client/src/main.jsx` | Imports `./style/pico-tokens.css` before `./style.css` and `./style/pico-workbench.css` after `./style.css` (before `./mobile.css`); drops `katex` CSS imports, renders before i18n init completion, and lazy-imports RUM bootstrap. | `client/src/style/pico-tokens.css`, `client/src/style/pico-workbench.css` | `client/src/main.jsx` — keep Pico style import order and bootstrap. |
| `client/vite.config.ts` | Adds `@vitejs/plugin-legacy` (Chrome 61 / Safari 12), disables auto service-worker registration (`injectRegister: false`), ignores `**/*-legacy*.js` in workbox globs; keeps upstream node-polyfill shim/mermaid/sandpack chunks. | — (in place) | `client/vite.config.ts` — preserve legacy build and SW teardown settings. |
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

- `client/src/style/pico-workbench.css` — Pico workbench/dark chrome/result-panel/message typography overrides extracted from `style.css` (with the 2 empty rule blocks removed).
- `client/src/routes/picoRoutes.tsx` — Pico workbench route table (`picoWorkbenchRoutes`, 9 routes) and lazy route loaders moved out of `routes/index.tsx`.
- `client/src/utils/__tests__/picoAuthTheme.spec.tsx` — login screen Pico theme assertions (`.pico-auth-card`, `.pico-auth-input`, no `green-500` on login button).
- `client/src/style/pico-tokens.css` — pre-existing Pico token/selector overlay; import moved from `style.css` to `main.jsx`.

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

## 1a reconciliation against the first import (`#1689`, Refs `#1669`)

At `6994de56`, 129 paths from the first import differed, including `package-lock.json`.
Since then 13 paths returned to the imported version and three gained changes
(`client/src/@types/i18next.d.ts`, `client/src/hooks/useLocalize.ts` and
`client/src/components/Messages/Content/__tests__/Error.spec.tsx`).
The 1a ledger covers all 118 remaining non-lock paths (114 modified, four deleted).
To repeat the check, compare `git diff --name-only --diff-filter=MD 19be8f60 -- apps/librechat/`
with the first column of all tables, stripping the directory prefix and excluding the lockfile.
The following entries complete the earlier batches. Paths refer to the first import.

### Server, sign-in and uploads

| Upstream file (`apps/librechat/...`) | Change to account for during 1b |
| --- | --- |
| `.env.example` | MongoDB example port. |
| `api/server/index.js` | Demo user seed, chat size limit and Pico API and public routes. |
| `api/server/routes/index.js` | Export the Pico router. |
| `api/server/routes/agents/chat.js` | Apply `picoChatSizeLimit` to agent chat. |
| `api/server/controllers/agents/client.js` | Register and unregister the active stream with `picoSteer` and deliver queued steers in order. |
| `api/server/controllers/agents/steer.js` | Forward accepted steers to the running turn. |
| `api/server/routes/auth.js` | Register the school SSO ticket handler. |
| `api/server/services/AuthService.js` | Allow SSO to opt into Lax cookies while retaining Strict for password login. |
| `api/server/services/AuthService.spec.js` | Check both sign-in cookie modes. |
| `api/server/services/Files/process.js` | Pass composer uploads to `picoOfficeIngest` before temporary files disappear. |
| `api/server/services/Files/process.spec.js` | Check attachment path and original filename passed to ingestion. |
| `api/server/utils/fallback.js` | Exclude document and archive requests from the HTML fallback. |

### Messages, streaming and navigation

| Upstream file (`apps/librechat/...`) | Change to account for during 1b |
| --- | --- |
| `client/src/components/Chat/Messages/Content/ContentParts.tsx` | Render thinking and latest run steps in `PicoThinkingChain`, separate from reply text. |
| `client/src/components/Chat/Messages/Content/__tests__/ContentParts.test.tsx` | Check the thinking chain and separation of THINK parts. |
| `client/src/components/Chat/Messages/Content/MessageContent.tsx` | Strip Pico control markers from displayed user text. |
| `client/src/components/Chat/Messages/Content/markdownConfig.ts` | Load KaTeX styles and copy support with Markdown. |
| `client/src/components/Chat/Messages/HoverButtons.tsx` | Simplify message actions and restrict editing to user messages. |
| `client/src/components/Chat/Messages/Message.tsx` | Render `TurnPointsFooter`. |
| `client/src/components/Chat/Messages/MessageParts.tsx` | Render turn points and adjust avatar layout for multipart messages. |
| `client/src/components/Chat/Messages/MessageIcon.tsx` | Use `WeiyujiMark` for assistant messages and the user icon for teachers. |
| `client/src/components/Chat/Messages/__tests__/MessageIcon.render.test.tsx` | Check assistant branding and user icons. |
| `client/src/components/Chat/Messages/SearchMessage.tsx` | Format assistant names with `picoAssistantLabel`. |
| `client/src/components/Chat/Messages/ui/MessageRender.tsx` | Apply Pico typography and keep the sender heading for screen readers. |
| `client/src/components/Messages/Content/Error.tsx` | Use `humanizeChatErrorText` for teacher-facing stream errors. |
| `client/src/components/Messages/Content/__tests__/Error.spec.tsx` | Check interrupted replies and error wording. |
| `client/src/components/Messages/ContentRender.tsx` | Adjust the avatar container. |
| `client/src/components/Messages/MessageContent.tsx` | Include turn points in this rendering path too. |
| `client/src/hooks/Endpoint/Icons.tsx` | Map OpenAI and Azure icons to `WeiyujiMark`. |
| `client/src/hooks/Endpoint/UnknownIcon.tsx` | Use the branded OpenAI icon asset. |
| `client/src/hooks/Messages/useMessageActions.tsx` | Format assistant labels for message actions. |
| `client/src/hooks/Messages/useSubmitMessage.ts` | Bind project, workspace, expert and membership context and handle pending conversation IDs. |
| `client/src/hooks/Messages/__tests__/useSubmitMessage.spec.ts` | Check project scope, sensitive bindings and membership markers. |
| `client/src/hooks/SSE/useEventHandlers.ts` | Derive and persist first-turn titles while preserving named conversations. |
| `client/src/hooks/SSE/__tests__/useEventHandlers.spec.ts` | Check automatic titles and teacher edits. |
| `client/src/hooks/SSE/useResumableSSE.ts` | Persist first-message titles during optimistic updates and show readable stream startup errors. |
| `client/src/hooks/SSE/__tests__/useResumableSSE.spec.ts` | Mock title updates and check the extracted error text. |
| `client/src/components/Chat/Menus/Bookmarks/BookmarkMenuItems.tsx` | Deleted from the chat menu. |
| `client/src/hooks/Nav/useUnifiedSidebarLinks.ts` | Deleted from sidebar navigation. |
| `e2e/specs/mock/conversation-management.spec.ts` | Check conversation menu actions, pinning and archiving. |

### Workspace packages and build

| Upstream file (`apps/librechat/...`) | Change to account for during 1b |
| --- | --- |
| `package.json` | Workspace dependencies for telemetry, animation, virtual lists and log rotation. |
| `client/package.json` | Vite version and legacy browser plugin. |
| `packages/api/src/endpoints/openai/llm.ts` | Forward enabled `pico_plan` through `modelKwargs`. |
| `packages/api/src/endpoints/openai/llm.spec.ts` | Check placement and omission of the plan flag. |
| `packages/api/src/utils/env.ts` | Retain school identity in the safe user and resolve the Pico membership header. |
| `packages/api/src/utils/env.spec.ts` | Check membership resolution with and without SSO. |
| `packages/api/src/utils/files.ts` | Preserve Chinese ledger ingestion errors. |
| `packages/api/src/utils/files.spec.ts` | Check upload error wording. |
| `packages/client/src/components/DataTable/DataTable.tsx` | Support client sorting, sorted virtual rows and a custom empty state. |
| `packages/client/src/components/DataTable/DataTable.types.ts` | Expose `manualSorting` and `emptyState`. |
| `packages/client/src/components/DataTable/DataTableComponents.tsx` | Export the row component used for client sorting. |
| `packages/client/src/components/DropdownPopup.tsx` | Use menu item IDs as test selectors. |
| `packages/client/src/components/index.ts` | Export `DataTableV2` and `TableColumn`. |
| `packages/data-provider/src/config.ts` | Recognize Pico vision models. |
| `packages/data-provider/src/createPayload.ts` | Prefix payload text with the selected Pico skill marker. |
| `packages/data-provider/src/schemas.ts` | Carry the optional per-turn `pico_plan` flag. |
| `packages/data-schemas/src/schema/user.ts` | Store school and membership IDs with a partial unique membership index. |
| `packages/data-schemas/src/types/user.ts` | Declare the two optional school identity fields. |

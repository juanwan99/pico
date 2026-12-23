/**
 * Pico thin-bridge extension for true Pi RPC mode.
 *
 * Registers only the allowlisted gateway tools. Each tool POSTs to the
 * per-run localhost tool server started by Python (PICO_TRUE_PI_TOOL_URL).
 *
 * Launch: pi --mode rpc --no-builtin-tools -e ./pico-gateway-tools.ts ...
 *
 * FORBIDDEN: bash, arbitrary FS, MCP, delivery_policy logic.
 */

import { Type } from "@earendil-works/pi-ai";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const TOOL_URL = (process.env.PICO_TRUE_PI_TOOL_URL || "").replace(/\/$/, "");
const TOOL_TOKEN = process.env.PICO_TRUE_PI_TOOL_TOKEN || "";
const RUN_ID = process.env.PICO_TRUE_PI_RUN_ID || "";

const ALLOWED = [
  "workspace_list_files",
  "workspace_read_file",
  "workspace_write_file",
  "generate_html_document",
  "sandbox_office_lib",
  "read_office_skill",
  "generate_image",
  "generate_diagram",
  "verify_html_document",
  "web_search",
  "web_fetch",
  "kb_search",
  "ask_user",
  "enter_workspace",
  "sandbox_preview_inspect",
  "sandbox_browser_open",
  "sandbox_browser_screenshot",
  "sandbox_browser_snapshot",
  "sandbox_browser_navigate",
  "sandbox_browser_click",
  "sandbox_browser_navigate_back",
  "sandbox_browser_hover",
  "sandbox_browser_tabs",
  "sandbox_browser_fill_form",
  "sandbox_browser_file_upload",
  "sandbox_browser_page_file",
  "sandbox_browser_page_fn",
  "sandbox_browser_type",
  "sandbox_browser_select_option",
  "sandbox_browser_press_key",
  "sandbox_browser_wait_for",
  "sandbox_document_open",
  "publish_html_page",
  "unpublish_html_page",
  "propose_page_mutation",
  "edu_query_list",
  "edu_query",
  "edu_save_to_field",
] as const;

type ToolName = (typeof ALLOWED)[number];

async function callGateway(
  tool: ToolName,
  args: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<{ ok: boolean; result?: unknown; error?: string; code?: string }> {
  if (!TOOL_URL || !TOOL_TOKEN) {
    return {
      ok: false,
      code: "bridge.unconfigured",
      error: "PICO_TRUE_PI_TOOL_URL / TOKEN not set",
    };
  }
  const res = await fetch(`${TOOL_URL}/v1/tool`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${TOOL_TOKEN}`,
      "X-Pico-Run-Id": RUN_ID,
    },
    body: JSON.stringify({ tool, arguments: args }),
    signal,
  });
  let body: any = null;
  try {
    body = await res.json();
  } catch {
    return { ok: false, code: "bridge.bad_json", error: `HTTP ${res.status}` };
  }
  if (!res.ok || !body?.ok) {
    return {
      ok: false,
      code: body?.code || `http.${res.status}`,
      error: body?.error || `tool failed HTTP ${res.status}`,
      result: body,
    };
  }
  return { ok: true, result: body.result };
}

function textResult(payload: unknown) {
  const text =
    typeof payload === "string" ? payload : JSON.stringify(payload ?? {}, null, 0);
  return {
    content: [{ type: "text" as const, text }],
    details: payload,
  };
}

// Screenshot pixels go to the model as Pi image content (upstream pi-ai sends
// them as input_image); the first text block — what Pico's ledger parses — never
// carries them (#1206).
function toolResult(payload: unknown) {
  const body = (payload ?? {}) as Record<string, unknown>;
  const png = typeof body.image_png_base64 === "string" ? body.image_png_base64 : "";
  if (!png) {
    return textResult(payload);
  }
  const { image_png_base64: _drop, ...rest } = body;
  return {
    content: [
      { type: "text" as const, text: JSON.stringify(rest, null, 0) },
      // A page's own render may come back as JPEG (edu-core#11560): "/9j/" is its base64 magic.
      { type: "image" as const, data: png, mimeType: png.startsWith("/9j/") ? "image/jpeg" : "image/png" },
    ],
    details: rest,
  };
}

function visibleAllowlist(): Set<ToolName> {
  const raw = (process.env.PICO_TRUE_PI_VISIBLE_TOOLS || "").trim();
  if (!raw) {
    return new Set(ALLOWED);
  }
  const want = new Set(
    raw
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean),
  );
  return new Set(ALLOWED.filter((name) => want.has(name)));
}

// #1342: page hands are no use before a page is open. They stay registered (the
// gateway contract is unchanged) but off the model's tool list until
// sandbox_browser_open succeeds in this session. Mirror of
// capability_loading.PAGE_HAND_TOOLS.
const BROWSER_OPEN = "sandbox_browser_open";

function pageHand(name: string): boolean {
  return name.startsWith("sandbox_browser_") && name !== BROWSER_OPEN;
}

// The gateway reports its own failures as a normal result with an error body.
function opened(toolName: string, isError: boolean, details: unknown): boolean {
  if (toolName !== BROWSER_OPEN || isError) return false;
  const body = (details ?? {}) as Record<string, unknown>;
  return !body.error;
}

function lazyPageHands(pi: ExtensionAPI) {
  let open = false;
  // Registration order, not hands-at-the-end: Pi sends the list (and rebuilds the
  // system prompt) in this order, so the run that opens a page and every later
  // run must get the same list or the upstream prompt cache is lost (#1346).
  const withHands = () => {
    const active = new Set(pi.getActiveTools());
    pi.setActiveTools(
      pi.getAllTools().map((tool) => tool.name).filter((name) => active.has(name) || pageHand(name)),
    );
  };
  // Every prompt of the run (the self-check round too). An earlier run of the
  // same conversation that opened a page leaves it in the session.
  pi.on("before_agent_start", async (_event, ctx) => {
    open =
      open ||
      ctx.sessionManager.getBranch().some((entry) => {
        if (entry.type !== "message") return false;
        const msg = entry.message as { role?: string; toolName?: string; isError?: boolean; details?: unknown };
        return msg.role === "toolResult" && opened(msg.toolName ?? "", !!msg.isError, msg.details);
      });
    if (open) withHands();
    else pi.setActiveTools(pi.getActiveTools().filter((name) => !pageHand(name)));
    return undefined;
  });
  // Pi reads the tool list again before each model call of the loop.
  pi.on("tool_execution_end", async (event) => {
    if (open || !opened(event.toolName, event.isError, event.result?.details)) return undefined;
    open = true;
    withHands();
    return undefined;
  });
}

// edu-core#5227: a sidebar turn that only goes to a page ends with the jump —
// no second model call just to say 「已经跳过去了」 (~1 s). The model usually
// sends the jump with no words, so the reply becomes 「好的，这就打开校历。」 from
// its own label. A turn that read school data, or offers a page as a button
// (jump=false), still gets the model's own answer.
const JUMP_ONLY_TOOLS = new Set<string>([
  "propose_page_mutation",
  "edu_query_list",
]);

type Call = { type?: string; id?: string; name?: string; arguments?: Record<string, unknown> };

// No tab = not a jump yet: the gateway sends it back (page.params_required) and the
// model fills it in the same turn — no 「这就去」 line for a call that goes nowhere (edu-core#5680).
// Same rule for both forms: the old single call, or a batch holding only the jump.
function jumpTarget(args: Record<string, any> | undefined): { label: unknown } | null {
  const goes = (params: any) => params?.jump !== false && String(params?.tab ?? "").trim() !== "";
  if (args?.affordance_id === "nav:go" && goes(args.params)) return { label: args.label };
  if (!Array.isArray(args?.actions) || args.actions.length !== 1) return null;
  const a = args.actions[0];
  const nav = a?.object === "nav:go" && (!a.command || a.command === "shell.nav");
  return nav && goes(a.params) ? { label: a.summary } : null;
}

function isJump(args: Record<string, unknown> | undefined): boolean {
  return jumpTarget(args) !== null;
}

function jumpLine(label: unknown): string {
  const go = String(label ?? "").trim();
  if (!go) return "好的，这就带你过去。";
  return `好的，这就${/^(打开|去|带你)/.test(go) ? go : `去${go}`}。`;
}

function jumpEndsTurn(pi: ExtensionAPI) {
  let other = false;
  pi.on("before_agent_start", async () => {
    other = false;
    return undefined;
  });
  pi.on("tool_execution_end", async (event) => {
    if (!JUMP_ONLY_TOOLS.has(event.toolName)) other = true;
    return undefined;
  });
  pi.on("message_end", async (event) => {
    const msg = event.message as { role?: string; content?: unknown };
    if (other || msg.role !== "assistant" || !Array.isArray(msg.content)) return undefined;
    const parts = msg.content as Call[];
    const calls = parts.filter((part) => part.type === "toolCall");
    const jumps = calls.length > 0 && calls.every((c) => c.name === "propose_page_mutation" && isJump(c.arguments));
    const said = parts.some((part) => part.type === "text" && String((part as { text?: unknown }).text ?? "").trim());
    if (!jumps || said) return undefined;
    return { message: { ...msg, content: [{ type: "text", text: jumpLine(jumpTarget(calls[0].arguments)?.label) }, ...parts] } as any };
  });
  // A batch reports a refused item as a normal result with staged: 0; the model
  // must get another round to fix it, as it does when the single form is refused.
  return (args: Record<string, unknown>, result: unknown) =>
    !other && isJump(args) && (result as { staged?: unknown } | undefined)?.staged !== 0;
}

export default function (pi: ExtensionAPI) {
  lazyPageHands(pi);
  const jumpEnds = jumpEndsTurn(pi);
  // Pi's sequential mode blocks the whole batch. Only the next question, or the
  // next page change (recorded in the order written), waits before its request.
  const ready = new Map<ToolName, Promise<void>>([
    ["ask_user", Promise.resolve()],
    ["propose_page_mutation", Promise.resolve()],
  ]);
  async function callInOrder(name: ToolName, args: Record<string, unknown>, signal?: AbortSignal) {
    const previous = ready.get(name);
    if (!previous) return callGateway(name, args, signal);
    const { promise, resolve } = Promise.withResolvers<void>();
    ready.set(name, promise);
    await previous;
    try {
      return await callGateway(name, args, signal);
    } finally {
      resolve();
    }
  }
  // Pi terminates only if EVERY finalized result in the assistant's batch
  // terminates. Keep fast siblings in execute() until workspace entry is known;
  // Pi still owns parallel execution, result persistence and the agent loop.
  let workspaceBatch: {
    calls: Set<string | undefined>;
    entries: Set<string | undefined>;
    entered: Promise<boolean>;
    settle: (entered: boolean) => void;
  } | undefined;
  const resetBatch = () => {
    workspaceBatch?.settle(false);
    workspaceBatch = undefined;
  };
  pi.on("before_agent_start", async () => { resetBatch(); });
  pi.on("message_end", async (event) => {
    const msg = event.message as { role?: string; content?: unknown };
    if (msg.role !== "assistant") return;
    resetBatch();
    const calls = Array.isArray(msg.content)
      ? (msg.content as Call[]).filter((part) => part.type === "toolCall") : [];
    const entries = new Set(calls.filter((call) => call.name === "enter_workspace").map((call) => call.id));
    if (!entries.size) return;
    let settle!: (entered: boolean) => void;
    const entered = new Promise<boolean>((resolve) => { settle = resolve; });
    workspaceBatch = { calls: new Set(calls.map((call) => call.id)), entries, entered, settle };
  });
  pi.on("tool_execution_end", async (event) => {
    const batch = workspaceBatch?.calls.has(event.toolCallId) ? workspaceBatch : undefined;
    if (!batch) return;
    // A preflight rejection or thrown gateway request never returns through
    // execute's success/error branch; it must release waiting siblings too.
    if (event.toolName === "enter_workspace") {
      batch.entries.delete(event.toolCallId);
      if (!batch.entries.size) batch.settle(false);
    }
    // Pi 0.84.4 passes the finalized result by reference, including memory
    // extension results. Do not await here: preflight can emit this event
    // before any sibling executes. Pi checks termination after the whole batch.
    void batch.entered.then((entered) => {
      if (entered) event.result.terminate = true;
    });
  });

  function registerTool(
    pi: ExtensionAPI,
    name: ToolName,
    description: string,
    parameters: ReturnType<typeof Type.Object>,
    ends?: (args: Record<string, unknown>, result: unknown) => boolean,
  ) {
    if (!visibleAllowlist().has(name)) {
      return;
    }
    pi.registerTool({
      name,
      label: name,
      description,
      parameters,
      // Upstream compat shim: some models send `null` for a no-arg call, which
      // Pi's schema check rejects before execute ("root: must be object").
      prepareArguments: (args: unknown) =>
        (args && typeof args === "object" ? args : {}) as any,
      async execute(toolCallId, params, signal) {
        const batch = workspaceBatch?.calls.has(toolCallId) ? workspaceBatch : undefined;
        const args = (params || {}) as Record<string, unknown>;
        const out = await callInOrder(name, args, signal);
        if (name === "enter_workspace" && batch) {
          batch.entries.delete(toolCallId);
          if (out.ok || !batch.entries.size) batch.settle(out.ok);
        }
        const result = out.ok
          ? toolResult(out.result ?? {})
          : textResult({ error: out.error, code: out.code, tool: name });
        let terminate = out.ok && ends?.(args, out.result);
        if (batch) {
          const aborted = () => batch.settle(false);
          signal?.addEventListener("abort", aborted, { once: true });
          try {
            if (signal?.aborted) aborted();
            terminate = await batch.entered;
          } finally {
            signal?.removeEventListener("abort", aborted);
          }
        }
        return terminate ? { ...result, terminate: true } : result;
      },
    });
  }
  // Free-form object args — Pico gateway validates per tool.
  const AnyArgs = Type.Object({}, { additionalProperties: true });

  registerTool(
    pi,
    "enter_workspace",
    "Enter an isolated workspace when files, scripts or office libraries are needed. This ends the lightweight phase; continue the same task in the workspace with prior tool results available.",
    Type.Object({}, { additionalProperties: true }),
    () => true,
  );
  registerTool(
    pi,
    "workspace_list_files",
    "List Artifacts owned by the current membership (Pico ledger).",
    Type.Object({ limit: Type.Optional(Type.Number()) }, { additionalProperties: true }),
  );
  registerTool(
    pi,
    "workspace_read_file",
    "Read one Artifact by id or title from the Pico ledger (including this-turn chat paperclip documents). PDF/docx/xlsx/pptx originals are already on this turn's model file channel; this tool is the ledger copy. Old .doc/.ppt/.xls are converted to OOXML first. Unread office means conversion or extract failed — do not ask the teacher to re-upload, re-save, or send screenshots. png/jpg stay metadata only — no pixels in the tool JSON; to look at a picture yourself, `read` its file in /workspace. Pass a picture artifact id to a document tool to embed.",
    Type.Object(
      {
        artifact_id: Type.Optional(Type.String()),
        title: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "workspace_write_file",
    "Write a real downloadable text Artifact into the Pico ledger.",
    Type.Object(
      {
        title: Type.String(),
        content: Type.String(),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "generate_html_document",
    "Create a real .html Artifact (Pico gateway). A semantic classless visual base is already inlined — write header/main/article/nav/table/form; extra CSS only for one accent. Do not name the stylesheet to the teacher. Page must run offline: inline CSS/JS/SVG (canvas allowed, not required). No CDN, no import or script-src of Three.js/Chart.js/ECharts/KaTeX, no https or //cdn images, no window.THREE / new Chart / echarts.init. To embed a ledger picture, set img src to pico-artifact:<artifact_id> (or pico-artifact:0 with image_artifact_ids). Pico inlines data: URLs when the teacher opens or downloads. Do not paste base64. A missing id skips that picture; the page still lands. The tool fails closed if the page still needs the network or those engines, or if an inline script has unmatched brackets — keep a complete inline page; do not dumb it down on purpose. Result includes an observation of what landed. ok is not finished. Public publishing is not a Pico capability — do not follow with publish_html_page; school pages apply through Edu.",
    Type.Object(
      {
        title: Type.String(),
        marker: Type.Optional(Type.String()),
        body: Type.Optional(Type.String()),
        image_artifact_ids: Type.Optional(Type.Array(Type.String())),
      },
      { additionalProperties: true },
    ),
  );









  registerTool(
    pi,
    "generate_image",
    "Create one png/jpg via the configured HTTPS image API. To place it inside Word/PPT, follow the picture steps from read_office_skill. To place it inside HTML, set img src to pico-artifact:<id>. Do not paste base64. Do not also hand it to the teacher as a separate download when it is already inside the file. Never invent pixels on failure.",
    Type.Object(
      {
        prompt: Type.String(),
        title: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "generate_diagram",
    "Draw one structure diagram (flowchart, sequence, org) from mermaid source into a PNG Artifact. Sibling of generate_image — they do not veto each other. kind=d2 is not wired. Never invent a diagram on failure. To place it in Word/PPT, follow the picture steps from read_office_skill. Do not also hand it to the teacher as a separate download when it is already inside the file.",
    Type.Object(
      {
        source: Type.String(),
        kind: Type.Optional(Type.String()),
        title: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "verify_html_document",
    "Static HTML structure self-check via Pico gateway (not browser QA). Fails when the page loads scripts, ES imports, styles, images, or media from http(s).",
    AnyArgs,
  );
  registerTool(
    pi,
    "web_search",
    "Search the public web via the Pico gateway. Returns sources or honest 未检索.",
    Type.Object(
      {
        query: Type.String(),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "kb_search",
    "Search this membership's indexed materials (Meili projection; keyword or hybrid). School library is in scope this turn (default: the teacher's own venues). If the answer may be in school materials, call this. Being listed does not mean you must call. Returns excerpts + sources or honest_miss. Never invent school rules.",
    Type.Object(
      {
        query: Type.String(),
        limit: Type.Optional(Type.Number()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "ask_user",
    "Ask the teacher a short question with a few options and wait for the answer, then continue the same turn. Use it only when you cannot go on without their choice.",
    Type.Object(
      {
        question: Type.String(),
        options: Type.Array(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "web_fetch",
    "Read one public http(s) page into text via Pico gateway. Denies intranet/metadata/admin hosts.",
    Type.Object(
      {
        url: Type.String(),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_preview_inspect",
    "See THIS run's HTML preview (title/h1) and keep a PNG so the teacher's next question can see the page. Not public crawl. Not intranet.",
    Type.Object(
      {
        artifact_id: Type.Optional(Type.String()),
        preview_url: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "read_office_skill",
    "On-demand office craft (docx / xlsx / pptx) for python-docx / openpyxl / python-pptx. Follow the tool and file path at the start of the returned craft for this turn. For existing files, edit in place (keep other pages/cells/styles).",
    Type.Object(
      {
        id: Type.String(),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_office_lib",
    "The office write path: run a Python script inside the isolated pico-office container (no network, throwaway workdir). Full Python 3.12 with python-docx / openpyxl / python-pptx, the whole standard library (csv, json, re, os, pathlib...), pandas, Pillow, matplotlib, and soffice for legacy conversion. kind=docx|xlsx|pptx (or infer from title suffix). Names already in scope: INPUT_PATH (the artifact_id original, any type: xlsx/docx/pptx/csv/txt/json/png), OUTPUT_PATH, IMAGE_PATHS[i] (from image_artifact_ids), load_doc/load_book/load_deck, save_doc/save_book/save_deck, add_title_slide/add_content_slide/add_table. When artifact_id is set, start with load_doc / load_book / load_deck and edit in place; keep other pages, cells, charts, and styles. Write the result to OUTPUT_PATH (or any *.kind in the workdir; the newest is collected). Empty shells fail. On failure you get stderr back — fix the script and call again. One call = one output file.",
    Type.Object(
      {
        source: Type.String(),
        kind: Type.Optional(Type.String()),
        title: Type.Optional(Type.String()),
        artifact_id: Type.Optional(Type.String()),
        image_artifact_ids: Type.Optional(Type.Array(Type.String())),
      },
      { additionalProperties: true },
    ),
  );

  registerTool(
    pi,
    "sandbox_browser_open",
    "Use this to do website tasks for the teacher yourself, such as logging in, filling in forms, or looking up information, not just describe the steps. Open a PUBLIC page in the isolated sandbox browser (the teacher can also act in it directly). For HTML generated in this run, use sandbox_preview_inspect. Denies intranet/metadata/18765. Passwords and verification codes the teacher gives you are typed like any other value. If the site needs a login the teacher has not given you, do not ask for it: open the login form and tell the teacher 「在右边网页里直接输就行，登录会记住」. The teacher's login is kept for next time. 一轮结束后会话仍保留，闲置超过打开结果的 session_ttl_seconds 秒后关闭。 Before reporting that the login form is open, check the snapshot and, if has_password_input is false, find and click a Login or Sign up entry and confirm a password field appears.",
    Type.Object(
      {
        url: Type.String(),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_screenshot",
    "Look at the current sandbox browser screen: the image comes back to you in this call (for pictures, charts or canvas the snapshot cannot read) and the PNG is kept so the teacher's next question can see the page. session_id defaults to the teacher's open sandbox. When telling the teacher the saved filename, use screenshot.title from the result.",
    Type.Object(
      {
        session_id: Type.Optional(Type.String()),
        name: Type.Optional(Type.String({
          description: "A descriptive filename for the teacher. .png is added automatically; omit for page title and number.",
        })),
      },
      { additionalProperties: true },
    ),
  );
  // AI hands (#1207): shape follows Playwright MCP. Refs come from the latest snapshot.
  registerTool(
    pi,
    "sandbox_browser_snapshot",
    "Read the current page as an accessibility snapshot with element refs (e.g. [ref=e8]) — work from this to decide what to click or fill; use sandbox_browser_screenshot only to look at pictures or canvas on the page. Rules for every sandbox_browser_* action: it acts inside the teacher's own isolated sandbox browser session. Content inside iframes (mail body, rich-text editors, embedded forms) is listed under its iframe line with refs like f1e5 and works like any other ref. After an action only what changed comes back (new or changed lines with their parents; unlisted lines did not change and their refs still work); a new page comes back whole. Paying is human-only: the sidecar refuses payment buttons (sandbox.human_required) — tell the teacher to pay on the sandbox pane, then snapshot again. If the teacher took over the page (sandbox.human_took_over), stop acting and wait until they hand it back.",
    Type.Object(
      {
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_navigate",
    "Go to a PUBLIC http(s) URL in the existing sandbox browser session. Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        url: Type.String(),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_navigate_back",
    "Go back to the previous page in the current tab. Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_click",
    "Click the element with the given ref from the latest snapshot; double_click=true double-clicks. A link that opens a new tab makes that tab current (the result lists tabs). Page alert/confirm dialogs are answered OK and reported in the result. Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        ref: Type.String(),
        element: Type.Optional(Type.String()),
        double_click: Type.Optional(Type.Boolean()),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_hover",
    "Move the mouse over the element with the given ref (menus that open on hover). Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        ref: Type.String(),
        element: Type.Optional(Type.String()),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_fill_form",
    "Fill many fields of a form in one call: fields=[{ref, value}]. Text boxes get the text; checkboxes / radios are checked when value is true; dropdowns pick by value or visible label. Prefer this over one sandbox_browser_type per field. Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        fields: Type.Array(
          Type.Object(
            {
              ref: Type.String(),
              value: Type.String(),
              name: Type.Optional(Type.String()),
            },
            { additionalProperties: true },
          ),
        ),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_file_upload",
    "Attach files to the file input (or upload button) with the given ref. Use filenames (name, outputs/<name>, or /workspace/outputs/<name>) for this run's ledger artifacts or files already written to this workspace's outputs. The newest matching ledger title takes precedence. Teacher sandbox disk filenames and Pico ledger artifact_ids also work. Max 10 files, 25 MB. Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        ref: Type.String(),
        filenames: Type.Optional(Type.Array(Type.String())),
        artifact_ids: Type.Optional(Type.Array(Type.String())),
        element: Type.Optional(Type.String()),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_page_file",
    "Hang teacher-disk / ledger files on this page as File objects at window.__picoFile (do not click a file input or the total upload). Max 10 files, 25 MB. Then call the page's own save with sandbox_browser_page_fn. Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        filenames: Type.Optional(Type.Array(Type.String())),
        artifact_ids: Type.Optional(Type.Array(Type.String())),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_page_fn",
    "Call an existing function on this page (or same-page iframe) by dotted path (e.g. saveField / app.saveMaterial) with JSON-serializable args. The string __picoFile in args is the File already hung. No eval. Rate-limit copy (IP访问量过大 / 请求过于频繁 on the page, in an alert or in the reply) stops page_fn for 10 minutes. Missing function fails clearly. Do not return cookies. Use when total upload is blocked by empty required fields but a field can be saved on its own. Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        fn: Type.String(),
        args: Type.Optional(Type.Array(Type.Unknown())),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_tabs",
    "List the browser tabs, or switch to (select) / close the tab at index (0-based); action is list, select or close. New tabs from links are already current. Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        action: Type.String(),
        index: Type.Optional(Type.Number()),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_type",
    "Fill text into the editable element with the given ref; submit=true presses Enter afterwards. slowly=true types one key at a time — use it for recipient, search and autocomplete boxes, which only react to keys. Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        ref: Type.String(),
        text: Type.String(),
        element: Type.Optional(Type.String()),
        submit: Type.Optional(Type.Boolean()),
        slowly: Type.Optional(Type.Boolean()),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_select_option",
    "Select option(s) in the dropdown with the given ref, by value or by visible label. Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        ref: Type.String(),
        values: Type.Array(Type.String()),
        element: Type.Optional(Type.String()),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_press_key",
    "Press one key on the focused element (Enter, Tab, ArrowDown, Escape…). Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        key: Type.String(),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_browser_wait_for",
    "Wait until some text appears (text) or disappears (text_gone), or for `time` seconds (max 30). Rules: see sandbox_browser_snapshot.",
    Type.Object(
      {
        text: Type.Optional(Type.String()),
        text_gone: Type.Optional(Type.String()),
        time: Type.Optional(Type.Number()),
        session_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "sandbox_document_open",
    "Open a Word/Excel/PPT file in the sandbox as a page/slide content box (not LibreOffice chrome). Needs artifact_id, a disk filename, or body. Does not invent a file. The file stays OOXML — do not convert to PDF.",
    Type.Object(
      {
        artifact_id: Type.Optional(Type.String()),
        filename: Type.Optional(Type.String()),
        kind: Type.Optional(Type.String()),
        body: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "publish_html_page",
    "Not a Pico capability. Public school pages go through Edu apply + school-admin approval. This tool always fails closed and never creates pico.aivia.asia/p links. Generate HTML instead.",
    Type.Object(
      {
        artifact_id: Type.String(),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "unpublish_html_page",
    "Revoke a leftover Pico /p/{id} page if one still exists. Pico does not publish.",
    Type.Object(
      {
        page_id: Type.Optional(Type.String()),
        artifact_id: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "propose_page_mutation",
    "Propose changes to the school page open on the left (fill / tick / click / go to a page). Only ids from this page's affordances are accepted. Hands marked receipt run on the page now: only done: true in the result means changed. The rest wait for the teacher to confirm in the school shell; nothing is written for them by this call. Args: actions, all changes in one call: [{ command, object, summary, idempotency_key, action?, rows?, cells?, params? }]. command is the affordance's command name; object is that command's params.object for ctl.*, otherwise the affordance id. ctl.click needs action, ctl.fill needs cells, ctl.add needs rows (objects); other values go in params. idempotency_key is unique per action. The old single form affordance_id, params, label still works; never mix the two forms in one call.",
    Type.Object(
      {
        actions: Type.Optional(Type.Array(Type.Object({ command: Type.String(), object: Type.String(), summary: Type.String(), idempotency_key: Type.String(),
          action: Type.Optional(Type.String()), rows: Type.Optional(Type.Array(Type.Unknown())),
          cells: Type.Optional(Type.Array(Type.Object({ row: Type.String(), field: Type.String(), value: Type.Unknown() }))), params: Type.Optional(Type.Object({}, { additionalProperties: true })),
        }))),
        affordance_id: Type.Optional(Type.String()),
        params: Type.Optional(Type.Object({}, { additionalProperties: true })),
        label: Type.Optional(Type.String()),
      },
      { additionalProperties: true },
    ),
    jumpEnds,
  );
  registerTool(
    pi,
    "edu_query_list",
    "List the school's read-only data queries for this teacher: who am I / which week, timetable, school calendar, bell schedule, a student's roster card, name to id. Call it when the teacher asks for school data and the edu attachment has no queries list (edu-core#5227: the sidebar sends the same list there). Returns id, summary, params. No args.",
    Type.Object({}, { additionalProperties: true }),
  );
  registerTool(
    pi,
    "edu_query",
    "Run one read-only school query as the teacher; the result is what the teacher can see on the school pages, nothing more. Args: id (from the attachment's queries list or edu_query_list), params (object). When the query has a name param (name / class / teacher), pass the name as said: the school resolves it, no lookup.name first; otherwise turn names into ids with id=lookup.name first. A candidates result means several match: ask which one. Where a school page is or how to get there: id=nav.find, q = the page name as said; give its link, never make up a menu path; if the teacher also said what to do once there, put it in say (one sentence, in the teacher's words, no personal names: a person goes in the person param): the sidebar there opens with it filled in and the teacher presses send; asked only where, no say; in the sidebar, going there is still nav:go (edu-core#11555). Answer from the result; a 403/404 means the teacher cannot see it, say so.",
    Type.Object(
      {
        id: Type.String(),
        params: Type.Optional(Type.Object({}, { additionalProperties: true })),
      },
      { additionalProperties: true },
    ),
  );
  registerTool(
    pi,
    "edu_save_to_field",
    "Save files of this conversation into a school field (部门; teachers may still say 场, your reply says 部门) the teacher named, as drafts there. Only when the teacher asks to put files into a field. Every save adds a new draft: nothing is published and files already there stay as they are (a taken name gets a number). The result lists the files saved (with links) and the ones not saved with the reason: tell the teacher exactly that. When the name matches several fields or none, the error lists them: ask which one, never pick. Files of later turns then go to that field by themselves. Args: field (the name as the teacher said it or an id), filenames (names with extension; up to 20).",
    Type.Object({
      field: Type.String(),
      filenames: Type.Array(Type.String()),
    }, { additionalProperties: true }),
  );
}

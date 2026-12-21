/**
 * pico#1296 look cap (workspace box only).
 *
 * The model renders its own file to pictures and `read`s them. Past 8 pictures,
 * or when a 3rd round starts (a look after a write/edit that followed 2 rounds
 * of looks), `read` on a picture returns one line of text instead of the image.
 * Mirror of EventMapState.look_call in pico_orchestrator/true_pi/events.py:
 * keep the two rules identical.
 */

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const MAX_PICTURES = 8;
const MAX_ROUNDS = 2;
const CAP_TEXT = "看图额度用完。";
const IMAGE_EXT = [".png", ".jpg", ".jpeg", ".webp", ".gif"];
const INLINE_WRITE_RE = /\bwriteFile(?:Sync)?\s*\(|\bwrite_(?:text|bytes)\s*\(|\bopen\s*\((?:'[^']*'|"[^"]*"|\([^)]*\)|[^;()'"])*(?:,\s*|\bmode\s*=\s*)\\?['"][rbt]*[wax+][rwxabt+]*\\?['"]|\.\s*open\s*\(\s*(?:mode\s*=\s*)?\\?['"][rbt]*[wax+][rwxabt+]*\\?['"]|\.(?:save(?:fig)?|to_excel|to_csv|to_html)\s*\(/;
const HEREDOC_OP_RE = /^<<(-?)[ \t]*(?:'([^'\n]+)'|"([^"\n]+)"|\\([A-Za-z0-9_.-]+)|([A-Za-z0-9_.-]+))/;
const STDOUT_REDIR_RE = /(?:(?:^|[\s;|&(])(?:1|&)|(?:^|[^0-9<>&]))(?:>>|>\||>(?![>|]))(?!&(?:[0-9]+|-)(?:$|[\s;|&)]))(?!\s*\/dev\/null(?:$|[\s;|&)]))\s*(?=[^\s;|&)])/;
const HARMLESS_REDIR_RE = /[0-9&]*>>?\|?(?:&(?:[0-9]+|-)|\s*[^\s;|&)]+)|<+\s*[^\s;|&)]+/g;
const CMD_SPLIT_RE = /&&|\|\||;|\||\n|\$\(|\(|`|(?<![>&])&(?![>&])/;
const ENV_ASSIGN_RE = /^[A-Za-z_][A-Za-z0-9_]*=/;
const SHORT_I_RE = /^-[A-Za-z]*i/;
const INTERP_RE = /^(?:python(?:\d+(?:\.\d+)*)?|node(?:js)?)$/;
const PLACEHOLDER_RE = /__[QH](\d+)__/g;
const NODE_INLINE = new Set(["-e", "-p", "-pe", "-ep", "--eval", "--print"]);

function stripShellPayload(command: string): [string, string[]] {
  const out: string[] = [], payloads: string[] = [], pending: [string, boolean, number][] = [];
  let cur = "", quote = "", qbuf = "";
  for (const line of command.replace(/\r\n/g, "\n").split("\n")) {
    if (!quote && pending.length > 0) {
      const [delim, stripTabs, hid] = pending[0];
      if ((stripTabs ? line.replace(/^\t+/, "") : line) === delim) pending.shift();
      else payloads[hid] += `${line}\n`;
      continue;
    }
    for (let i = 0, n = line.length; i < n; ) {
      const ch = line[i];
      if (quote) {
        if (quote === '"' && ch === "\\" && i + 1 < n) { qbuf += line[i + 1]; i += 2; }
        else if (ch === quote) { cur += qbuf === "/dev/null" ? "/dev/null" : `__Q${payloads.push(qbuf) - 1}__`; quote = ""; qbuf = ""; i += 1; }
        else { qbuf += ch; i += 1; }
        continue;
      }
      if (ch === "\\" && i + 1 < n) { cur += "_"; i += 2; }
      else if (ch === "#" && (i === 0 || line[i - 1] === " " || line[i - 1] === "\t")) break;
      else if (ch === "'" || ch === '"') { quote = ch; qbuf = ""; i += 1; }
      else if (line.slice(i, i + 2) === "<<" && line.slice(i, i + 3) !== "<<<") {
        const m = HEREDOC_OP_RE.exec(line.slice(i));
        if (m) { const hid = payloads.push("") - 1; pending.push([m[2] || m[3] || m[4] || m[5] || "", Boolean(m[1]), hid]); cur += ` __H${hid}__ `; i += m[0].length; continue; }
        cur += ch; i += 1;
      } else { cur += ch; i += 1; }
    }
    if (quote) qbuf += "\n";
    else { out.push(cur); cur = ""; }
  }
  if (cur) out.push(cur);
  return [out.join("\n"), payloads];
}

export function bashWritesFile(command: string): boolean {
  if (!command || !command.trim()) return false;
  const [stripped, payloads] = stripShellPayload(command);
  if (STDOUT_REDIR_RE.test(stripped)) return true;
  for (const seg of stripped.replace(HARMLESS_REDIR_RE, " ").split(CMD_SPLIT_RE)) {
    const tokens = seg.trim() ? seg.trim().split(/\s+/) : [];
    let idx = 0;
    while (idx < tokens.length && (ENV_ASSIGN_RE.test(tokens[idx]) || tokens[idx] === "command" || tokens[idx] === "env")) idx += 1;
    if (idx >= tokens.length) continue;
    const cmd = tokens[idx].split("/").pop() || "";
    const args = tokens.slice(idx + 1);
    if (cmd === "cp" || cmd === "mv" || cmd === "patch") return true;
    const hasInline = INTERP_RE.test(cmd) && (seg.includes("__H") || (cmd.startsWith("python") && args.some((a) => a === "-c" || a.startsWith("-c__Q"))) || (cmd.startsWith("node") && args.some((a) => NODE_INLINE.has(a) || a.startsWith("-e__Q") || a.startsWith("-p__Q") || a.startsWith("--eval=") || a.startsWith("--print="))));
    if (hasInline && INLINE_WRITE_RE.test(seg.replace(PLACEHOLDER_RE, (_, k) => payloads[Number(k)]))) return true;
    if (cmd === "sed" || cmd === "perl") {
      for (const a of args) {
        if (a === "--") break;
        if (SHORT_I_RE.test(a) || (cmd === "sed" && (a === "--in-place" || a.startsWith("--in-place=")))) return true;
      }
    } else if (cmd === "tee") {
      let afterDd = false;
      for (const a of args) {
        if (!afterDd && a === "--") afterDd = true;
        else if (!afterDd && a.startsWith("-") && a.length > 1) continue;
        else if (a !== "/dev/null" && a !== "-") return true;
      }
    } else if (cmd === "dd" && args.some((a) => a.startsWith("of=") && a !== "of=/dev/null")) return true;
  }
  return false;
}

function lookRead(toolName: string, input: Record<string, unknown>): boolean {
  if (toolName !== "read") return false;
  const path = String(input.path ?? input.file_path ?? "");
  return IMAGE_EXT.some((ext) => path.toLowerCase().endsWith(ext)) && !path.includes("/attachments/");
}

export default function (pi: ExtensionAPI) {
  let pictures = 0;
  let rounds = 0;
  let changedSinceLook = true;
  const capped = new Set<string>();

  pi.on("tool_call", async (event) => {
    const input = (event.input ?? {}) as Record<string, unknown>;
    if (event.toolName === "write" || event.toolName === "edit" || (event.toolName === "bash" && bashWritesFile(String(input.command ?? "")))) {
      changedSinceLook = true;
      return undefined;
    }
    if (!lookRead(event.toolName, input)) return undefined;
    const newRound = changedSinceLook;
    if (pictures >= MAX_PICTURES || (newRound && rounds >= MAX_ROUNDS)) {
      capped.add(event.toolCallId);
      return undefined;
    }
    if (newRound) rounds += 1;
    changedSinceLook = false;
    pictures += 1;
    return undefined;
  });

  pi.on("tool_result", async (event) => {
    if (!capped.has(event.toolCallId)) return undefined;
    capped.delete(event.toolCallId);
    return { content: [{ type: "text", text: CAP_TEXT }], isError: false };
  });
}

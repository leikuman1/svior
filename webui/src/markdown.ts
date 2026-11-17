import { marked, type Token } from "marked";

function node(tag: string, text?: string): HTMLElement {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  return el;
}
function safeLink(raw: string): string | null {
  try {
    const url = new URL(raw, location.href);
    return ["https:", "http:", "mailto:"].includes(url.protocol) ? url.href : null;
  } catch { return null; }
}
export async function copyText(text: string, button: HTMLElement): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    const old = button.textContent;
    button.textContent = "已复制";
    window.setTimeout(() => { if (button.isConnected) button.textContent = old; }, 1600);
  } catch { button.textContent = "复制失败，请手动选择"; }
}
/** Tokenize Markdown, then create nodes. Raw HTML is always literal text. */
export function markdown(text: string): HTMLElement {
  const root = node("div"); root.className = "markdown";
  function append(parent: HTMLElement, tokens: Token[]): void {
    for (const raw of tokens) {
      const t = raw as any;
      const inline = (el: HTMLElement, ts = t.tokens) => {
        if (ts) append(el, ts); else el.append(document.createTextNode(String(t.text ?? t.raw ?? "")));
        return el;
      };
      switch (t.type) {
        case "space": break;
        case "heading": parent.append(inline(node(`h${Math.min(6, t.depth)}`))); break;
        case "paragraph": parent.append(inline(node("p"))); break;
        case "text": case "escape":
          if (t.tokens) append(parent, t.tokens); else parent.append(document.createTextNode(t.text ?? ""));
          break;
        case "strong": parent.append(inline(node("strong"))); break;
        case "em": parent.append(inline(node("em"))); break;
        case "del": parent.append(inline(node("del"))); break;
        case "codespan": parent.append(node("code", t.text)); break;
        case "br": parent.append(node("br")); break;
        case "hr": parent.append(node("hr")); break;
        case "blockquote": parent.append(inline(node("blockquote"))); break;
        case "code": {
          const wrap = node("div"); wrap.className = "code-block";
          const bar = node("div"); bar.className = "code-toolbar";
          const copy = node("button", "复制代码") as HTMLButtonElement; copy.type = "button"; copy.className = "text-button";
          copy.addEventListener("click", () => void copyText(t.text, copy));
          bar.append(node("span", t.lang || "代码"), copy);
          const pre = node("pre"); pre.append(node("code", t.text)); wrap.append(bar, pre); parent.append(wrap); break;
        }
        case "list": {
          const list = node(t.ordered ? "ol" : "ul");
          if (t.ordered && t.start !== 1) list.setAttribute("start", String(t.start));
          for (const item of t.items) {
            const li = node("li");
            if (item.task) li.append(node("span", item.checked ? "☑ " : "☐ "));
            append(li, item.tokens); list.append(li);
          }
          parent.append(list); break;
        }
        case "link": {
          const href = safeLink(t.href);
          const a = inline(node(href ? "a" : "span"));
          if (href) { a.setAttribute("href", href); a.setAttribute("target", "_blank"); a.setAttribute("rel", "noopener noreferrer"); }
          parent.append(a); break;
        }
        case "image": {
          const href = safeLink(t.href); const a = node(href ? "a" : "span", `[图片：${t.text || "图片"}]`);
          if (href) { a.setAttribute("href", href); a.setAttribute("target", "_blank"); a.setAttribute("rel", "noopener noreferrer"); }
          parent.append(a); break;
        }
        case "table": {
          const wrap = node("div"); wrap.className = "table-scroll"; const table = node("table");
          const tr = node("tr"); for (const cell of t.header) { const th = node("th"); append(th, cell.tokens); tr.append(th); }
          const thead = node("thead"); thead.append(tr); table.append(thead);
          const body = node("tbody"); for (const row of t.rows) { const r = node("tr"); for (const cell of row) { const td = node("td"); append(td, cell.tokens); r.append(td); } body.append(r); }
          table.append(body); wrap.append(table); parent.append(wrap); break;
        }
        default: parent.append(document.createTextNode(t.raw ?? t.text ?? ""));
      }
    }
  }
  try { append(root, marked.lexer(text, { gfm: true, breaks: true })); }
  catch { root.textContent = text; }
  return root;
}

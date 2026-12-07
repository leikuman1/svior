/** Safe token-based Markdown renderer using marked.lexer.
 * Never uses dangerouslySetInnerHTML; raw HTML tokens render as literal text.
 */

import { Fragment, memo, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { marked, type Token, type Tokens } from "marked";
import { copyToClipboard } from "../utils/clipboard";

export { copyToClipboard };

function sanitizeUrl(rawHref: string): string | null {
  try {
    const parsed = new URL(rawHref, window.location.href);
    if (parsed.protocol === "https:" || parsed.protocol === "http:" || parsed.protocol === "mailto:") {
      return parsed.href;
    }
    return null;
  } catch {
    return null;
  }
}

function CodeBlock({ language, code }: { language: string; code: string }) {
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  async function handleCopy() {
    const ok = await copyToClipboard(code);
    setCopyState(ok ? "copied" : "failed");
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
    }
    timerRef.current = window.setTimeout(() => {
      setCopyState("idle");
      timerRef.current = null;
    }, 1500);
  }

  return (
    <div className="code-block">
      <div className="code-block-header">
        <span>{language || "text"}</span>
        <button type="button" className="text-link-btn" onClick={() => void handleCopy()}>
          {copyState === "copied" ? "已复制" : copyState === "failed" ? "复制失败" : "复制代码"}
        </button>
      </div>
      <pre>
        <code>{code}</code>
      </pre>
    </div>
  );
}

function renderTokens(tokens: Token[] | undefined, keyPrefix: string): ReactNode[] {
  if (!tokens || tokens.length === 0) {
    return [];
  }

  return tokens.map((token, index) => {
    const key = `${keyPrefix}-${index}`;
    switch (token.type) {
      case "space":
        return null;

      case "heading": {
        const heading = token as Tokens.Heading;
        const children = renderTokens(heading.tokens, key);
        if (heading.depth === 1) return <h1 key={key}>{children}</h1>;
        if (heading.depth === 2) return <h2 key={key}>{children}</h2>;
        if (heading.depth === 3) return <h3 key={key}>{children}</h3>;
        if (heading.depth === 4) return <h4 key={key}>{children}</h4>;
        if (heading.depth === 5) return <h5 key={key}>{children}</h5>;
        return <h6 key={key}>{children}</h6>;
      }

      case "paragraph": {
        const paragraph = token as Tokens.Paragraph;
        return <p key={key}>{renderTokens(paragraph.tokens, key)}</p>;
      }

      case "text": {
        const textToken = token as Tokens.Text;
        if (textToken.tokens) {
          return <Fragment key={key}>{renderTokens(textToken.tokens, key)}</Fragment>;
        }
        return <Fragment key={key}>{textToken.text}</Fragment>;
      }

      case "escape":
        return <Fragment key={key}>{(token as Tokens.Escape).text}</Fragment>;

      case "strong":
        return <strong key={key}>{renderTokens((token as Tokens.Strong).tokens, key)}</strong>;

      case "em":
        return <em key={key}>{renderTokens((token as Tokens.Em).tokens, key)}</em>;

      case "del":
        return <del key={key}>{renderTokens((token as Tokens.Del).tokens, key)}</del>;

      case "codespan":
        return <code key={key}>{(token as Tokens.Codespan).text}</code>;

      case "br":
        return <br key={key} />;

      case "hr":
        return <hr key={key} />;

      case "blockquote":
        return <blockquote key={key}>{renderTokens((token as Tokens.Blockquote).tokens, key)}</blockquote>;

      case "code": {
        const codeToken = token as Tokens.Code;
        return <CodeBlock key={key} language={codeToken.lang ?? ""} code={codeToken.text} />;
      }

      case "list": {
        const listToken = token as Tokens.List;
        const items = listToken.items.map((item, itemIndex) => (
          <li key={`${key}-li-${itemIndex}`}>
            {item.task ? <span>{item.checked ? "☑ " : "☐ "}</span> : null}
            {renderTokens(item.tokens, `${key}-li-${itemIndex}`)}
          </li>
        ));
        if (listToken.ordered) {
          const start = typeof listToken.start === "number" && listToken.start !== 1 ? listToken.start : undefined;
          return (
            <ol key={key} start={start}>
              {items}
            </ol>
          );
        }
        return <ul key={key}>{items}</ul>;
      }

      case "link": {
        const linkToken = token as Tokens.Link;
        const safeHref = sanitizeUrl(linkToken.href);
        const content = renderTokens(linkToken.tokens, key);
        if (!safeHref) {
          return <span key={key}>{content}</span>;
        }
        return (
          <a key={key} href={safeHref} target="_blank" rel="noopener noreferrer">
            {content}
          </a>
        );
      }

      case "image": {
        const imageToken = token as Tokens.Image;
        const safeHref = sanitizeUrl(imageToken.href);
        const label = `[图片：${imageToken.text || "图片"}]`;
        if (!safeHref) {
          return <span key={key}>{label}</span>;
        }
        return (
          <a key={key} href={safeHref} target="_blank" rel="noopener noreferrer">
            {label}
          </a>
        );
      }

      case "table": {
        const tableToken = token as Tokens.Table;
        return (
          <div key={key} className="table-scroll">
            <table>
              <thead>
                <tr>
                  {tableToken.header.map((cell, cellIndex) => (
                    <th key={`${key}-th-${cellIndex}`}>
                      {renderTokens(cell.tokens, `${key}-th-${cellIndex}`)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {tableToken.rows.map((row, rowIndex) => (
                  <tr key={`${key}-tr-${rowIndex}`}>
                    {row.map((cell, cellIndex) => (
                      <td key={`${key}-td-${rowIndex}-${cellIndex}`}>
                        {renderTokens(cell.tokens, `${key}-td-${rowIndex}-${cellIndex}`)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
      }

      default:
        return <Fragment key={key}>{token.raw}</Fragment>;
    }
  });
}

interface MarkdownViewProps {
  text: string;
  streaming?: boolean;
}

export const MarkdownView = memo(function MarkdownView({ text, streaming = false }: MarkdownViewProps) {
  const nodes = useMemo(() => {
    try {
      const tokens = marked.lexer(text, { gfm: true, breaks: true });
      return renderTokens(tokens, "md");
    } catch {
      return text;
    }
  }, [text]);

  return (
    <div className="markdown">
      {nodes}
      {streaming ? <span className="stream-cursor" aria-label="正在生成" /> : null}
    </div>
  );
});

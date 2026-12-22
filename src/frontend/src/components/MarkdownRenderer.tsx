import { memo, useEffect, useRef } from "react";
import Markdown from "react-markdown";
import rehypeKatex from "rehype-katex";
import rehypeRaw from "rehype-raw";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import { MermaidDiagram } from "./MermaidDiagram";

interface HastNode {
  type: string;
  tagName?: string;
  value?: string;
  properties?: Record<string, unknown>;
  children?: HastNode[];
}

const TABLE_MATH_RE = /\$\$([\s\S]+?)\$\$|\$([^\s$][^$]*?[^\s$]|\S)\$/g;

function looksLikeMath(expr: string, isDisplay: boolean): boolean {
  if (isDisplay) return expr.trim().length > 0;
  // Avoid matching currency pairs like "$100 to $200"
  if (/^\d[\d,.]*(?:\s|$)/.test(expr)) return false;
  return /[\\^_{}=<>±×÷∑∫√]/.test(expr);
}

/** Convert `$...$` / `$$...$$` inside HTML `<td>`/`<th>` cells into HAST math nodes for `rehype-katex`. */
function rehypeTableMath() {
  const visit = (node: HastNode, inCell: boolean) => {
    const nextInCell = inCell || node.tagName === "td" || node.tagName === "th";
    if (!node.children || node.tagName === "code" || node.tagName === "pre") return;

    const out: HastNode[] = [];
    let modified = false;
    for (const child of node.children) {
      if (nextInCell && child.type === "text" && child.value && child.value.includes("$")) {
        const text = child.value;
        TABLE_MATH_RE.lastIndex = 0;
        let last = 0;
        let match: RegExpExecArray | null;
        let cellChanged = false;
        while ((match = TABLE_MATH_RE.exec(text)) !== null) {
          const isDisplay = match[1] !== undefined;
          const expr = (isDisplay ? match[1] : match[2]) ?? "";
          if (!looksLikeMath(expr, isDisplay)) continue;
          if (match.index > last) {
            out.push({ type: "text", value: text.slice(last, match.index) });
          }
          out.push({
            type: "element",
            tagName: "span",
            properties: {
              className: isDisplay ? ["math-display"] : ["math-inline"],
            },
            children: [{ type: "text", value: expr }],
          });
          last = match.index + match[0].length;
          cellChanged = true;
        }
        if (cellChanged) {
          if (last < text.length) {
            out.push({ type: "text", value: text.slice(last) });
          }
          modified = true;
          continue;
        }
      }
      visit(child, nextInCell);
      out.push(child);
    }
    if (modified) {
      node.children = out;
    }
  };

  return (tree: HastNode) => {
    visit(tree, false);
  };
}

declare global {
  interface Window {
    GraphViewer?: {
      processElements?: () => void;
    };
  }
}

export function MxGraphDiagram({ xml }: { xml: string }) {
  const ref = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!ref.current) return;
    const payload = JSON.stringify({
      highlight: "#7b35d8",
      nav: true,
      resize: true,
      xml,
    });
    ref.current.setAttribute("data-mxgraph", payload);
    window.GraphViewer?.processElements?.();
  }, [xml]);

  return (
    <div className="my-2 overflow-x-auto rounded-lg border border-[#e7e7e7] bg-white p-2">
      <div ref={ref} className="mxgraph max-w-full" />
    </div>
  );
}

interface MarkdownRendererProps {
  content: string;
}

export const MarkdownRenderer = memo(function MarkdownRenderer({
  content,
}: MarkdownRendererProps) {
  return (
    <div className="documind-md max-w-none overflow-x-auto">
      <Markdown
        remarkPlugins={[remarkGfm, remarkMath]}
        rehypePlugins={[rehypeRaw, rehypeTableMath, rehypeKatex]}
        components={{
          code(props) {
            const { className, children, ...rest } = props;
            const match = /language-(\w+)/.exec(className || "");
            const lang = match?.[1]?.toLowerCase();
            const raw = String(children ?? "").replace(/\n$/, "");

            if (lang === "mermaid") {
              return <MermaidDiagram code={raw} />;
            }
            if (lang === "mxgraph") {
              return <MxGraphDiagram xml={raw} />;
            }
            return (
              <code className={className} {...rest}>
                {children}
              </code>
            );
          },
        }}
      >
        {content}
      </Markdown>
    </div>
  );
});


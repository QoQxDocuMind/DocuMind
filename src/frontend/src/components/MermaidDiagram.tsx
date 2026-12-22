import mermaid from "mermaid";
import { useEffect, useId, useState } from "react";

mermaid.initialize({
  startOnLoad: false,
  theme: "neutral",
  securityLevel: "strict",
  suppressErrorRendering: true,
  flowchart: { curve: "basis" },
});

interface MermaidDiagramProps {
  code: string;
}

export function MermaidDiagram({ code }: MermaidDiagramProps) {
  const uid = useId().replace(/:/g, "_");
  const [svg, setSvg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setError(null);
    const renderId = `mmd_${uid}`;
    const sanitizedCode = code
      .replace(/\[""\]/g, '[" "]')
      .replace(/\{""\}/g, '{" "}')
      .replace(/\(\[""\]\)/g, '([" "])');
    mermaid
      .render(renderId, sanitizedCode)
      .then(({ svg: rendered }) => {
        if (!cancelled) setSvg(rendered);
      })
      .catch((err) => {
        document.getElementById(`d${renderId}`)?.remove();
        if (!cancelled) {
          setSvg(null);
          setError(err instanceof Error ? err.message : String(err));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [code, uid]);

  if (error) {
    return (
      <pre className="mt-2 overflow-x-auto rounded bg-[#f7f7f8] p-2 font-mono text-[11px] text-[#171717]">
        {code}
      </pre>
    );
  }

  if (!svg) {
    return (
      <div className="mt-2 rounded bg-[#f7f7f8] p-4 text-center text-[11px] text-[#777777]">
        Rendering diagram...
      </div>
    );
  }

  return (
    <div
      className="mt-2 overflow-x-auto rounded border border-[#e7e7e7] bg-white p-2 [&_svg]:mx-auto [&_svg]:max-h-64 [&_svg]:w-auto"
      dangerouslySetInnerHTML={{ __html: svg }}
    />
  );
}

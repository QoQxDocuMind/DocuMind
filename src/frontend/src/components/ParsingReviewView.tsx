import {
  Copy,
  FileCode2,
  FileText,
  Files,
  Image as ImageIcon,
  Search,
  Sparkles,
} from "lucide-react";
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Group, Panel, Separator, usePanelRef } from "react-resizable-panels";
import { api } from "../api/client";
import type { DocumentRecord, UnifiedBlock, UnifiedDocumentJSON } from "../types/ir";
import { MarkdownRenderer } from "./MarkdownRenderer";
import { StatusPill } from "./StatusPill";
import { UnifiedDocumentViewer } from "./unified-viewer/UnifiedDocumentViewer";

interface BlockCardProps {
  block: UnifiedBlock;
  mdText: string;
  isSelected: boolean;
  linkable: boolean;
  onClick: (block: UnifiedBlock) => void;
}

const MemoBlockCard = memo(function MemoBlockCard({
  block,
  mdText,
  isSelected,
  linkable,
  onClick,
}: BlockCardProps) {
  const isExcluded = block.include_in_markdown === false;
  const pageNo = block.provenance?.page_no;
  const btype = block.type.toLowerCase();
  const isCaption = btype === "caption";
  const isComment = btype === "comment";
  const isNote = btype === "note";
  const isResolvedComment = isComment && Boolean(block.payload?.resolved);
  return (
    <div
      id={`md-block-${block.id}`}
      onClick={linkable ? () => onClick(block) : undefined}
      className={`${linkable ? "cursor-pointer" : ""} rounded-lg border p-2.5 text-xs ${
        isSelected && linkable
          ? "border-[#7b35d8] bg-[#f3ecfc]/50 ring-1 ring-[#7b35d8]"
          : isExcluded
            ? "border-dashed border-[#dcdcdc] bg-[#f7f7f8]/70 opacity-75 hover:opacity-100"
            : "border-[#e7e7e7] bg-white hover:border-[#cccccc] hover:bg-[#f7f7f8]/60"
      }`}
    >
      <div className="mb-1 flex items-center justify-between text-[10px] text-[#777777]">
        <span className="inline-flex items-center gap-1.5 font-semibold uppercase tracking-wide">
          {isNote ? <span>speaker note</span> : <span>{block.type}</span>}
          {isResolvedComment && (
            <span className="rounded bg-[#f1f5f9] px-1 py-0.2 text-[9px] font-medium normal-case text-[#555555]">
              resolved
            </span>
          )}
          {pageNo ? <span>· p.{pageNo}</span> : null}
          {isExcluded && (
            <span className="rounded bg-[#e7e7e7] px-1 py-0.2 text-[9px] font-medium normal-case text-[#555555]">
              excluded
            </span>
          )}
        </span>
        <span className="font-mono text-[10px]">{block.id}</span>
      </div>
      <div className={isCaption ? "italic text-[#52525b]" : ""}>
        <MarkdownRenderer content={mdText} />
      </div>
    </div>
  );
});

const MemoRenderedBlock = memo(function MemoRenderedBlock({
  block,
  mdText,
  isSelected,
  linkable,
  onClick,
}: BlockCardProps) {
  return (
    <div
      id={`rendered-block-${block.id}`}
      onClick={linkable ? () => onClick(block) : undefined}
      className={`${linkable ? "cursor-pointer" : ""} rounded px-1.5 py-0.5 ${
        isSelected && linkable
          ? "bg-[#f3ecfc]/70 ring-1 ring-[#7b35d8]/50"
          : linkable
            ? "hover:bg-[#f7f7f8]"
            : ""
      }`}
    >
      <MarkdownRenderer content={mdText} />
    </div>
  );
});

const MemoRawBlock = memo(function MemoRawBlock({
  block,
  mdText,
  isSelected,
  linkable,
  onClick,
}: BlockCardProps) {
  return (
    <div
      id={`raw-block-${block.id}`}
      onClick={linkable ? () => onClick(block) : undefined}
      className={`${linkable ? "cursor-pointer" : ""} rounded px-1.5 py-0.5 ${
        isSelected && linkable
          ? "bg-[#f3ecfc] ring-1 ring-[#7b35d8]/50"
          : linkable
            ? "hover:bg-white/80"
            : ""
      }`}
    >
      {mdText}
    </div>
  );
});

interface ParsingReviewViewProps {
  documents: DocumentRecord[];
  selectedDocId: string | null;
  onSelectDoc: (docId: string) => void;
}

type InspectorTab = "markdown" | "json" | "diagrams" | "assets";
type MarkdownMode = "preview" | "index";
type MarkdownView = "blocks" | "full" | "raw";

function getExt(filename?: string | null): string {
  const name = filename ?? "";
  const idx = name.lastIndexOf(".");
  return idx >= 0 ? name.slice(idx + 1).toLowerCase() : "file";
}

function formatDocDate(doc: DocumentRecord): string | null {
  const raw = doc.created_at ?? doc.finished_at ?? doc.logs?.[0]?.ts;
  if (!raw) return null;
  const dt = new Date(raw);
  if (Number.isNaN(dt.getTime())) return null;
  const dd = String(dt.getDate()).padStart(2, "0");
  const mm = String(dt.getMonth() + 1).padStart(2, "0");
  return `${dd}/${mm}/${dt.getFullYear()}`;
}

const JSON_LINE_HEIGHT = 18;
const JSON_OVERSCAN = 25;

const VirtualJsonViewer = memo(function VirtualJsonViewer({
  lines,
}: {
  lines: string[];
}) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(640);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    el.scrollTop = 0;
    setScrollTop(0);
    setViewportHeight(el.clientHeight || 640);
  }, [lines]);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => {
      if (el.clientHeight > 0) setViewportHeight(el.clientHeight);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const totalCount = lines.length;
  const startIdx = Math.max(0, Math.floor(scrollTop / JSON_LINE_HEIGHT) - JSON_OVERSCAN);
  const visibleCount = Math.ceil(viewportHeight / JSON_LINE_HEIGHT) + JSON_OVERSCAN * 2;
  const endIdx = Math.min(totalCount, startIdx + visibleCount);
  const topPad = startIdx * JSON_LINE_HEIGHT;
  const bottomPad = Math.max(0, (totalCount - endIdx) * JSON_LINE_HEIGHT);

  return (
    <div
      ref={containerRef}
      onScroll={(e) => setScrollTop(e.currentTarget.scrollTop)}
      className="max-h-[75vh] overflow-auto rounded-lg border border-[#e7e7e7] bg-[#f7f7f8] p-3 font-mono text-[11px] text-[#171717]"
    >
      <div style={{ paddingTop: topPad, paddingBottom: bottomPad }}>
        {lines.slice(startIdx, endIdx).map((line, i) => (
          <div
            key={startIdx + i}
            style={{ height: JSON_LINE_HEIGHT, lineHeight: `${JSON_LINE_HEIGHT}px` }}
            className="whitespace-pre"
          >
            {line || " "}
          </div>
        ))}
      </div>
    </div>
  );
});

export function ParsingReviewView({
  documents,
  selectedDocId,
  onSelectDoc,
}: ParsingReviewViewProps) {
  const [search, setSearch] = useState("");
  const [typeFilter, setTypeFilter] = useState<string>("all");
  const [payload, setPayload] = useState<UnifiedDocumentJSON | null>(null);
  const payloadCacheRef = useRef<Record<string, UnifiedDocumentJSON>>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<InspectorTab>("markdown");
  const [mdMode, setMdMode] = useState<MarkdownMode>("preview");
  const [mdView, setMdView] = useState<MarkdownView>("blocks");
  const [fullMdCache, setFullMdCache] = useState<{
    docId: string;
    preview?: string;
    index?: string;
  } | null>(null);
  const [copiedMd, setCopiedMd] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const rightPanelRef = usePanelRef();

  const handleToggleSplit = useCallback(() => {
    const rightSize = rightPanelRef.current?.getSize()?.asPercentage ?? 40;
    if (rightSize <= 42) {
      rightPanelRef.current?.resize("60%");
    } else {
      rightPanelRef.current?.resize("40%");
    }
  }, [rightPanelRef]);
  const [showExcluded, setShowExcluded] = useState(true);
  const [activePage, setActivePage] = useState(1);
  const [highlightedBlockId, setHighlightedBlockId] = useState<string | null>(null);
  const [pdfJumpRequest, setPdfJumpRequest] = useState<{
    blockId: string;
    pageNo: number;
    nonce: number;
  } | null>(null);
  const [jsonSearch, setJsonSearch] = useState("");

  const filteredDocs = useMemo(() => {
    return documents.filter((d) => {
      const name = d.filename || d.doc_id || "";
      const ext = getExt(name);
      if (typeFilter !== "all" && ext !== typeFilter) return false;
      if (search && !name.toLowerCase().includes(search.toLowerCase())) {
        return false;
      }
      return true;
    });
  }, [documents, search, typeFilter]);

  const effectiveDocId = selectedDocId ?? filteredDocs[0]?.doc_id ?? null;
  const currentDocIndex = filteredDocs.findIndex((d) => d.doc_id === effectiveDocId);
  const currentDoc = currentDocIndex >= 0 ? filteredDocs[currentDocIndex] : null;
  const currentDocStatus = currentDoc?.status;

  useEffect(() => {
    if (!effectiveDocId || currentDocStatus !== "done") {
      setPayload(null);
      setError(
        currentDocStatus === "processing"
          ? "Document is still processing..."
          : currentDocStatus === "error"
            ? currentDoc?.error || "Parsing failed"
            : null,
      );
      return;
    }

    let cancelled = false;
    setError(null);
    setActivePage(1);
    setHighlightedBlockId(null);
    setPdfJumpRequest(null);
    setMdMode("preview");
    setMdView("blocks");

    const cached = payloadCacheRef.current[effectiveDocId];
    if (cached) {
      setPayload(cached);
      setLoading(false);
      return;
    }

    setLoading(true);

    api
      .getDocumentJson(effectiveDocId)
      .then((res) => {
        payloadCacheRef.current[effectiveDocId] = res;
        if (!cancelled) setPayload(res);
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [effectiveDocId, currentDocStatus, currentDoc?.error]);

  // Load full .md file when Full .md or Raw .md view is selected
  useEffect(() => {
    if (
      activeTab !== "markdown" ||
      mdView === "blocks" ||
      !effectiveDocId ||
      currentDocStatus !== "done"
    ) {
      return;
    }
    if (fullMdCache?.docId === effectiveDocId && fullMdCache[mdMode] !== undefined) {
      return;
    }

    let cancelled = false;
    const fetcher =
      mdMode === "preview"
        ? api.getDocumentPreview(effectiveDocId)
        : api.getDocumentIndex(effectiveDocId);

    fetcher
      .then((res) => {
        if (cancelled) return;
        setFullMdCache((prev) => ({
          docId: effectiveDocId,
          ...(prev?.docId === effectiveDocId ? prev : {}),
          [mdMode]: res.content,
        }));
      })
      .catch(() => {
        // Fallback handled in derived fullMdContent
      });

    return () => {
      cancelled = true;
    };
  }, [activeTab, mdView, mdMode, effectiveDocId, currentDocStatus, fullMdCache]);

  const hasLinkableProvenance = useMemo(() => {
    if (!payload?.blocks) return false;
    return payload.blocks.some(
      (b) => b.provenance?.page_no != null || b.provenance?.bbox != null,
    );
  }, [payload]);

  const excludedCount = useMemo(() => {
    if (!payload?.blocks) return 0;
    return payload.blocks.filter((b) => b.include_in_markdown === false).length;
  }, [payload]);

  const visibleBlocks = useMemo(() => {
    if (!payload?.blocks) return [];
    return payload.blocks.filter((b) => {
      if (b.include_in_markdown === false) {
        return showExcluded && Boolean((b.text ?? "").trim());
      }
      const content = b.markdown?.[mdMode] ?? b.text ?? "";
      return content.trim().length > 0;
    });
  }, [payload, mdMode, showExcluded]);

  const includedBlocks = useMemo(
    () => visibleBlocks.filter((b) => b.include_in_markdown !== false),
    [visibleBlocks],
  );

  const diagramBlocks = useMemo(() => {
    if (!payload?.blocks) return [];
    return payload.blocks.filter((b) => {
      const md = b.markdown?.preview ?? "";
      return md.includes("```mermaid") || md.includes("```mxgraph");
    });
  }, [payload]);

  const imageAssets = useMemo(() => {
    if (!currentDoc) return [];
    const blockByImgName = new Map<string, UnifiedBlock>();
    for (const b of payload?.blocks ?? []) {
      const rawImg = typeof b.payload?.image_path === "string" ? b.payload.image_path : "";
      if (!rawImg) continue;
      const norm = rawImg.replace(/\\/g, "/");
      const base = norm.split("/").pop() ?? norm;
      blockByImgName.set(norm, b);
      blockByImgName.set(base, b);
    }
    return (currentDoc.output_files ?? [])
      .filter((f) => /\.(png|jpe?g|webp|svg)$/i.test(f) && !/(^|\/)_pages\//i.test(f))
      .map((f) => {
        const norm = f.replace(/\\/g, "/");
        const base = norm.split("/").pop() ?? norm;
        return {
          name: f,
          url: `/files/${encodeURIComponent(currentDoc.doc_id)}/${f
            .split("/")
            .map(encodeURIComponent)
            .join("/")}`,
          block: blockByImgName.get(norm) ?? blockByImgName.get(base) ?? null,
        };
      });
  }, [currentDoc, payload]);

  const handleClickBlock = useCallback(
    (block: UnifiedBlock) => {
      if (!hasLinkableProvenance) return;
      const targetPage = block.provenance?.page_no;
      if (!targetPage) return;
      setActivePage(targetPage);
      setHighlightedBlockId(block.id);
      setPdfJumpRequest({ blockId: block.id, pageNo: targetPage, nonce: Date.now() });
    },
    [hasLinkableProvenance],
  );

  const scrollToElementId = useCallback((elId: string) => {
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        const el = document.getElementById(elId);
        el?.scrollIntoView({ behavior: "auto", block: "center" });
      });
    });
  }, []);

  const scrollToMarkdownBlock = useCallback(
    (blockId: string) => {
      setHighlightedBlockId(blockId);
      setActiveTab("markdown");
      const targetId =
        mdView === "full"
          ? `rendered-block-${blockId}`
          : mdView === "blocks"
            ? `md-block-${blockId}`
            : `raw-block-${blockId}`;
      scrollToElementId(targetId);
    },
    [mdView, scrollToElementId],
  );

  const handleSelectCanvasBlock = useCallback(
    (block: UnifiedBlock) => {
      if (!hasLinkableProvenance) return;
      if (activeTab === "diagrams") {
        const match = diagramBlocks.find((d) => d.id === block.id);
        if (match) {
          setHighlightedBlockId(match.id);
          scrollToElementId(`recovery-block-${match.id}`);
          return;
        }
      } else if (activeTab === "assets") {
        const match = imageAssets.find((img) => img.block?.id === block.id);
        if (match?.block) {
          setHighlightedBlockId(match.block.id);
          scrollToElementId(`asset-block-${match.block.id}`);
          return;
        }
      }
      scrollToMarkdownBlock(block.id);
    },
    [hasLinkableProvenance, activeTab, diagramBlocks, imageAssets, scrollToElementId, scrollToMarkdownBlock],
  );

  const handleSelectPage = useCallback(
    (pageNo: number) => {
      if (!hasLinkableProvenance) return;
      if (activeTab === "diagrams") {
        const match = diagramBlocks.find((b) => b.provenance?.page_no === pageNo);
        if (match) {
          setHighlightedBlockId(match.id);
          scrollToElementId(`recovery-block-${match.id}`);
        }
        return;
      }
      if (activeTab === "assets") {
        const match = imageAssets.find((img) => img.block?.provenance?.page_no === pageNo);
        if (match?.block) {
          setHighlightedBlockId(match.block.id);
          scrollToElementId(`asset-block-${match.block.id}`);
        }
        return;
      }
      const match = visibleBlocks.find((b) => b.provenance?.page_no === pageNo);
      if (!match) return;
      scrollToMarkdownBlock(match.id);
    },
    [hasLinkableProvenance, activeTab, diagramBlocks, imageAssets, visibleBlocks, scrollToElementId, scrollToMarkdownBlock],
  );

  const fullMdContent = useMemo(() => {
    if (effectiveDocId && fullMdCache?.docId === effectiveDocId && fullMdCache[mdMode] !== undefined) {
      return fullMdCache[mdMode]!;
    }
    return visibleBlocks
      .map((b) => b.markdown?.[mdMode] ?? b.text ?? "")
      .filter(Boolean)
      .join("\n\n");
  }, [effectiveDocId, fullMdCache, mdMode, visibleBlocks]);

  const handleCopyMarkdown = () => {
    void navigator.clipboard.writeText(fullMdContent);
    setCopiedMd(true);
    window.setTimeout(() => setCopiedMd(false), 1500);
  };

  const rawJsonLines = useMemo(() => {
    if (!payload) return [];
    return JSON.stringify(payload, null, 2).split("\n");
  }, [payload]);

  const filteredJsonLines = useMemo(() => {
    if (!jsonSearch.trim()) return rawJsonLines;
    const q = jsonSearch.toLowerCase();
    return rawJsonLines.filter((line) => line.toLowerCase().includes(q));
  }, [rawJsonLines, jsonSearch]);

  return (
    <div className="relative flex h-full w-full overflow-hidden pl-9">
      {/* Left Collapsible Hover Sidebar (36px collapsed rail -> 240px overlay on hover, zero layout shift) */}
      <div
        onMouseEnter={() => setSidebarOpen(true)}
        onMouseLeave={() => setSidebarOpen(false)}
        className={`absolute top-0 bottom-0 left-0 z-30 border-r border-[#e7e7e7] bg-white transition-[width] duration-150 ${
          sidebarOpen ? "w-60 shadow-lg" : "w-9"
        }`}
      >
        {!sidebarOpen ? (
          <div className="flex h-full flex-col items-center gap-2 py-3 text-[#777777]">
            <Files className="h-4 w-4 text-[#171717]" />
            <span className="rounded bg-[#f3f4f6] px-1 py-0.5 text-[10px] font-semibold text-[#555555]">
              {filteredDocs.length}
            </span>
          </div>
        ) : (
          <div className="flex h-full w-60 flex-col bg-white">
            <div className="space-y-2 border-b border-[#e7e7e7] p-3">
              <div className="relative">
                <Search className="absolute top-2 left-2.5 h-3.5 w-3.5 text-[#777777]" />
                <input
                  type="text"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  placeholder="Search files..."
                  className="w-full rounded-md border border-[#e7e7e7] bg-[#f7f7f8] py-1.5 pr-2.5 pl-8 text-xs text-[#171717] focus:border-[#7b35d8] focus:bg-white focus:outline-none"
                />
              </div>
              <div className="flex items-center justify-between gap-2">
                <select
                  value={typeFilter}
                  onChange={(e) => setTypeFilter(e.target.value)}
                  className="rounded-md border border-[#e7e7e7] bg-white px-2 py-1 text-[11px] font-medium text-[#171717]"
                >
                  <option value="all">All ({documents.length})</option>
                  <option value="pdf">PDF</option>
                  <option value="docx">DOCX</option>
                  <option value="xlsx">XLSX</option>
                  <option value="pptx">PPTX</option>
                </select>
                <span className="text-[11px] text-[#777777]">
                  {currentDocIndex >= 0
                    ? `${currentDocIndex + 1}/${filteredDocs.length}`
                    : `0/${filteredDocs.length}`}
                </span>
                {activeTab === "json" && payload && (
                  <div className="flex w-full items-center gap-1.5">
                    <input
                      type="text"
                      value={jsonSearch}
                      onChange={(e) => setJsonSearch(e.target.value)}
                      placeholder="Filter JSON lines..."
                      className="flex-1 rounded-md border border-[#e7e7e7] bg-[#f7f7f8] px-2.5 py-1 text-xs focus:border-[#7b35d8] focus:bg-white focus:outline-none"
                    />
                    <button
                      type="button"
                      onClick={() =>
                        void navigator.clipboard.writeText(
                          JSON.stringify(payload, null, 2),
                        )
                      }
                      className="inline-flex shrink-0 items-center gap-1 rounded-md border border-[#e7e7e7] bg-white px-2.5 py-1 text-xs font-medium text-[#171717] hover:bg-[#f7f7f8]"
                    >
                      <Copy className="h-3 w-3" />
                      <span>Copy</span>
                    </button>
                  </div>
                )}
              </div>
            </div>

            <div className="flex-1 space-y-2 overflow-y-auto p-2.5">
              {filteredDocs.map((doc) => {
                const selected = doc.doc_id === effectiveDocId;
                const dateLabel = formatDocDate(doc);
                return (
                  <button
                    key={doc.doc_id}
                    type="button"
                    onClick={() => onSelectDoc(doc.doc_id)}
                    className={`w-full rounded-lg border p-2.5 text-left transition-all ${
                      selected
                        ? "border-[#171717] bg-[#f7f7f8] ring-1 ring-[#171717]"
                        : "border-[#e7e7e7] bg-white hover:border-[#cccccc]"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-1.5">
                      <StatusPill
                        status={doc.status === "processing" ? doc.stage : doc.status}
                        compact
                      />
                      <div className="flex items-center gap-1">
                        {dateLabel && (
                          <span className="text-[10px] tabular-nums text-[#777777]">
                            {dateLabel}
                          </span>
                        )}
                        <span className="rounded bg-[#f7f7f8] px-1.5 py-0.5 text-[10px] font-semibold uppercase text-[#777777]">
                          {getExt(doc.filename)}
                        </span>
                      </div>
                    </div>
                    <p
                      title={doc.filename}
                      className="mt-1.5 truncate text-xs font-medium text-[#171717]"
                    >
                      {doc.filename.replace(/\.[^.]+$/, "")}
                    </p>
                    {doc.metrics?.total_latency_ms !== undefined && (
                      <p className="mt-0.5 text-[11px] text-[#777777]">
                        {(doc.metrics.total_latency_ms / 1000).toFixed(1)}s
                        {doc.metrics.tokens?.total
                          ? ` · ${doc.metrics.tokens.total.toLocaleString()} tok`
                          : ""}
                      </p>
                    )}
                  </button>
                );
              })}
              {filteredDocs.length === 0 && (
                <p className="p-4 text-center text-xs text-[#777777]">
                  No documents in queue.
                </p>
              )}
            </div>
          </div>
        )}
      </div>

      <div className="h-full min-w-0 flex-1">
        <Group orientation="horizontal">
          {/* Center column: PDF + Bounding Box Viewer */}
          <Panel defaultSize="60%" minSize="40%">
          {error ? (
            <div className="flex h-full items-center justify-center bg-[#f7f7f8] p-6 text-xs text-[#d93645]">
              {error}
            </div>
          ) : currentDoc ? (
            <UnifiedDocumentViewer
              docId={currentDoc.doc_id}
              filename={currentDoc.filename}
              pdfUrl={currentDoc.pdf_url}
              sourceUrl={currentDoc.source_url}
              pages={payload?.pages ?? []}
              pdfMeta={payload?.pdf_meta}
              numPages={payload?.document?.num_pages}
              blocks={visibleBlocks}
              activePage={activePage}
              highlightedBlockId={hasLinkableProvenance ? highlightedBlockId : null}
              pdfJumpRequest={pdfJumpRequest}
              onSelectBlock={handleSelectCanvasBlock}
              onSelectPage={hasLinkableProvenance ? handleSelectPage : undefined}
              isLoading={loading || !payload}
            />
          ) : loading ? (
            <div className="flex h-full items-center justify-center bg-[#f7f7f8] text-xs text-[#777777]">
              Loading document & unified JSON...
            </div>
          ) : (
            <div className="flex h-full items-center justify-center bg-[#f7f7f8] text-xs text-[#777777]">
              Select a completed document to preview.
            </div>
          )}
        </Panel>

        <Separator
          onDoubleClick={handleToggleSplit}
          title="Double-click to toggle min width between PDF & Inspector"
          className="w-1 cursor-col-resize bg-[#e7e7e7] transition-colors hover:bg-[#7b35d8]"
        />

        {/* Right column: Extraction Inspector */}
        <Panel panelRef={rightPanelRef} defaultSize="40%" minSize="40%">
          <div className="flex h-full flex-col border-l border-[#e7e7e7] bg-white">
            {/* Inspector Header */}
            <div className="border-b border-[#e7e7e7] px-4 py-2.5">
              {/* Pill Tabs */}
              <div className="flex flex-col gap-2">
                <div className="grid w-full grid-cols-4 gap-1.5">
                  {(
                    [
                      { id: "markdown", label: "Markdown", icon: FileText },
                      { id: "json", label: "JSON", icon: FileCode2 },
                      { id: "diagrams", label: "Recovery", icon: Sparkles },
                      { id: "assets", label: "Images", icon: ImageIcon },
                    ] as const
                  ).map(({ id, label, icon: Icon }) => {
                    const active = activeTab === id;
                    return (
                      <button
                        key={id}
                        type="button"
                        onClick={() => setActiveTab(id)}
                        className={`inline-flex w-full items-center justify-center gap-1.5 rounded-full px-2 py-1 text-xs font-medium transition-colors ${
                          active
                            ? "bg-[#171717] text-white"
                            : "text-[#777777] hover:bg-[#f7f7f8] hover:text-[#171717]"
                        }`}
                      >
                        <Icon className="h-3 w-3" />
                        <span>{label}</span>
                      </button>
                    );
                  })}
                </div>

                {activeTab === "markdown" && payload && (
                  <div className="flex h-7 w-full items-center gap-1.5">
                    <div className="grid flex-[2] grid-cols-2 rounded-md border border-[#e7e7e7] bg-[#f7f7f8] p-0.5 text-xs">
                      {(["preview", "index"] as const).map((m) => (
                        <button
                          key={m}
                          type="button"
                          onClick={() => setMdMode(m)}
                          className={`rounded py-0.5 text-center font-medium capitalize transition-colors ${
                            mdMode === m
                              ? "bg-[#171717] text-white"
                              : "text-[#777777] hover:text-[#171717]"
                          }`}
                        >
                          {m}
                        </button>
                      ))}
                    </div>

                    <div className="grid flex-[3] grid-cols-3 rounded-md border border-[#e7e7e7] bg-[#f7f7f8] p-0.5 text-xs">
                      {(
                        [
                          { id: "full", label: "Rendered" },
                          { id: "blocks", label: "Blocks" },
                          { id: "raw", label: "Raw" },
                        ] as const
                      ).map(({ id, label }) => (
                        <button
                          key={id}
                          type="button"
                          onClick={() => setMdView(id)}
                          className={`rounded py-0.5 text-center font-medium transition-colors ${
                            mdView === id
                              ? "bg-[#171717] text-white"
                              : "text-[#777777] hover:text-[#171717]"
                          }`}
                        >
                          {label}
                        </button>
                      ))}
                    </div>

                    <button
                      type="button"
                      onClick={handleCopyMarkdown}
                      disabled={mdView !== "raw"}
                      tabIndex={mdView !== "raw" ? -1 : 0}
                      aria-hidden={mdView !== "raw"}
                      className={`inline-flex min-w-[74px] shrink-0 items-center justify-center gap-1 rounded-md border border-[#e7e7e7] bg-white px-2.5 py-1 text-xs font-medium text-[#171717] hover:bg-[#f7f7f8] ${
                        mdView !== "raw" ? "invisible pointer-events-none" : ""
                      }`}
                      title="Copy full Markdown"
                    >
                      <Copy className="h-3 w-3" />
                      <span>{copiedMd ? "Copied" : "Copy"}</span>
                    </button>
                  </div>
                )}
                {activeTab === "json" && payload && (
                  <div className="flex h-7 w-full items-center gap-1.5">
                    <input
                      type="text"
                      value={jsonSearch}
                      onChange={(e) => setJsonSearch(e.target.value)}
                      placeholder="Filter JSON lines..."
                      className="flex-1 rounded-md border border-[#e7e7e7] bg-[#f7f7f8] px-2.5 py-1 text-xs focus:border-[#7b35d8] focus:bg-white focus:outline-none"
                    />
                    <button
                      type="button"
                      onClick={() =>
                        void navigator.clipboard.writeText(
                          JSON.stringify(payload, null, 2),
                        )
                      }
                      className="inline-flex min-w-[74px] shrink-0 items-center justify-center gap-1 rounded-md border border-[#e7e7e7] bg-white px-2.5 py-1 text-xs font-medium text-[#171717] hover:bg-[#f7f7f8]"
                    >
                      <Copy className="h-3 w-3" />
                      <span>Copy</span>
                    </button>
                  </div>
                )}
              </div>
            </div>

            {/* Inspector Body */}
            <div className="flex-1 overflow-y-auto p-4">
              {!payload ? (
                <p className="text-xs text-[#777777]">
                  Waiting for parsed document payload...
                </p>
              ) : (
                <>
                  <div className={activeTab === "markdown" ? "" : "hidden"}>
                    <div
                      className={
                        mdView === "full"
                          ? "space-y-1 rounded-lg border border-[#e7e7e7] bg-white p-3 text-xs"
                          : "hidden"
                      }
                    >
                      {includedBlocks.map((block) => {
                        const mdText = block.markdown?.[mdMode] ?? block.text ?? "";
                        return (
                          <MemoRenderedBlock
                            key={block.id}
                            block={block}
                            mdText={mdText}
                            isSelected={block.id === highlightedBlockId}
                            linkable={hasLinkableProvenance && block.provenance?.page_no != null}
                            onClick={handleClickBlock}
                          />
                        );
                      })}
                    </div>
                    <pre
                      className={
                        mdView === "raw"
                          ? "max-h-[75vh] space-y-2 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-[#e7e7e7] bg-[#f7f7f8] p-3 font-mono text-[11px] leading-relaxed text-[#171717]"
                          : "hidden"
                      }
                    >
                      {includedBlocks.map((block) => {
                        const mdText = block.markdown?.[mdMode] ?? block.text ?? "";
                        return (
                          <MemoRawBlock
                            key={block.id}
                            block={block}
                            mdText={mdText}
                            isSelected={block.id === highlightedBlockId}
                            linkable={hasLinkableProvenance && block.provenance?.page_no != null}
                            onClick={handleClickBlock}
                          />
                        );
                      })}
                    </pre>
                    <div className={mdView === "blocks" ? "space-y-2" : "hidden"}>
                      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[#777777]">
                        <span className="tabular-nums">{visibleBlocks.length} blocks</span>
                        {excludedCount > 0 && (
                          <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-[#777777] hover:text-[#171717]">
                            <input
                              type="checkbox"
                              checked={showExcluded}
                              onChange={(e) => setShowExcluded(e.target.checked)}
                              className="h-3 w-3 rounded accent-[#7b35d8]"
                            />
                            <span>Show header/footer</span>
                          </label>
                        )}
                      </div>
                      {visibleBlocks.map((block) => {
                        const isExcluded = block.include_in_markdown === false;
                        const rawMd = isExcluded
                          ? (block.text ?? "")
                          : (block.markdown?.[mdMode] ?? block.text ?? "");
                        const mdText =
                          block.type === "comment" || block.type === "note" || block.type === "footnote"
                            ? rawMd.replace(/^>\s?/gm, "")
                            : rawMd;
                        return (
                          <MemoBlockCard
                            key={block.id}
                            block={block}
                            mdText={mdText}
                            isSelected={block.id === highlightedBlockId}
                            linkable={hasLinkableProvenance && block.provenance?.page_no != null}
                            onClick={handleClickBlock}
                          />
                        );
                      })}
                    </div>
                  </div>
                  {activeTab === "json" && <VirtualJsonViewer lines={filteredJsonLines} />}
                  {activeTab === "diagrams" && (
                <div className="space-y-2.5">
                  {diagramBlocks.length === 0 ? (
                    <p className="text-xs text-[#777777]">
                      No recovered visuals for this document.
                    </p>
                  ) : (
                    <>
                      {diagramBlocks.map((blk) => {
                        const rawImg =
                          typeof blk.payload?.image_path === "string"
                            ? blk.payload.image_path
                            : "";
                        const figStem = rawImg
                          ? (rawImg.split(/[\\/]/).pop() ?? rawImg).replace(/\.[^.]+$/, "")
                          : blk.id;
                        const canLink = hasLinkableProvenance && blk.provenance?.page_no != null;
                        const isSelected = canLink && blk.id === highlightedBlockId;
                        return (
                          <div
                            key={blk.id}
                            id={`recovery-block-${blk.id}`}
                            onClick={canLink ? () => handleClickBlock(blk) : undefined}
                            className={`${canLink ? "cursor-pointer" : ""} rounded-lg border p-3 ${
                              isSelected
                                ? "border-[#7b35d8] bg-[#f3ecfc]/40 ring-1 ring-[#7b35d8]"
                                : canLink
                                  ? "border-[#e7e7e7] hover:border-[#7b35d8]"
                                  : "border-[#e7e7e7]"
                            }`}
                          >
                            <div className="mb-1.5 flex items-center justify-between text-[11px] text-[#777777]">
                              <span className="font-mono font-semibold text-[#171717]">
                                {figStem}
                              </span>
                              {blk.provenance?.page_no && (
                                <span>Page {blk.provenance.page_no}</span>
                              )}
                            </div>
                            <MarkdownRenderer content={blk.markdown?.preview ?? ""} />
                          </div>
                        );
                      })}
                    </>
                  )}
                    </div>
                  )}
                  {activeTab === "assets" && (
                    <div className="space-y-2.5">
                  {imageAssets.length === 0 ? (
                    <p className="text-xs text-[#777777]">
                      No images extracted for this document.
                    </p>
                  ) : (
                    <>
                      <div className="grid grid-cols-1 gap-3">
                        {imageAssets.map((img) => {
                          const blk = img.block;
                          const canLink = Boolean(
                            hasLinkableProvenance && blk && blk.provenance?.page_no != null,
                          );
                          const isSelected = Boolean(canLink && blk?.id === highlightedBlockId);
                          return (
                            <div
                              key={img.name}
                              id={blk ? `asset-block-${blk.id}` : undefined}
                              onClick={canLink && blk ? () => handleClickBlock(blk) : undefined}
                              className={`${canLink ? "cursor-pointer" : ""} overflow-hidden rounded-lg border bg-[#f7f7f8] ${
                                isSelected
                                  ? "border-[#7b35d8] ring-1 ring-[#7b35d8]"
                                  : canLink
                                    ? "border-[#e7e7e7] hover:border-[#7b35d8]"
                                    : "border-[#e7e7e7]"
                              }`}
                            >
                              <div className="flex items-center justify-between border-b border-[#e7e7e7] bg-white px-3 py-1.5 text-[11px] font-medium text-[#171717]">
                                <span>{img.name.split(/[\\/]/).pop() ?? img.name}</span>
                                {blk?.provenance?.page_no && (
                                  <span className="text-[10px] font-normal text-[#777777]">
                                    Page {blk.provenance.page_no}
                                  </span>
                                )}
                              </div>
                              <div className="flex justify-center p-2">
                                <img
                                  src={img.url}
                                  alt={img.name}
                                  className="max-h-64 rounded object-contain"
                                />
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </>
                  )}
                    </div>
                  )}
                </>
              )}
            </div>
          </div>
        </Panel>
      </Group>
      </div>
    </div>
  );
}

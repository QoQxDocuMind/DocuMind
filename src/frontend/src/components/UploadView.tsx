import {
  ChevronDown,
  ChevronUp,
  RefreshCw,
  Trash2,
  UploadCloud,
} from "lucide-react";
import { useRef, useState } from "react";
import type { DocumentRecord } from "../types/ir";
import { CopyAllLogsButton, CopyDocLogsButton } from "./debug-logs/CopyAllLogsButton";
import { FileFormatIcon } from "./FileFormatIcon";
import { StatusPill } from "./StatusPill";

interface UploadViewProps {
  documents: DocumentRecord[];
  isUploading: boolean;
  uploadError: string | null;
  onUploadFiles: (
    files: File[],
    doEnrich: boolean,
    doAnnotate: boolean,
  ) => Promise<void>;
  onRefresh: () => void;
  onOpenDocument: (docId: string) => void;
  onDeleteDocument: (docId: string) => Promise<void>;
}

const ACCEPTED =
  ".pdf,.docx,.pptx,.xlsx,.doc,.ppt,.xls,.odt,.odp,.ods,.rtf,.csv,.tsv,.txt,.md,.html,.png,.jpg,.jpeg,.webp,.bmp,.tif,.tiff";

function formatDocDate(doc: DocumentRecord): string {
  const raw = doc.created_at ?? doc.finished_at ?? doc.logs?.[0]?.ts;
  if (!raw) return "Unknown date";
  const dt = new Date(raw);
  if (Number.isNaN(dt.getTime())) return "Unknown date";
  const dd = String(dt.getDate()).padStart(2, "0");
  const mm = String(dt.getMonth() + 1).padStart(2, "0");
  return `${dd}/${mm}/${dt.getFullYear()}`;
}

function groupDocumentsByDate(
  documents: DocumentRecord[],
): Array<{ dateLabel: string; docs: DocumentRecord[] }> {
  const groups: Array<{ dateLabel: string; docs: DocumentRecord[] }> = [];
  for (const doc of documents) {
    const dateLabel = formatDocDate(doc);
    const last = groups[groups.length - 1];
    if (last && last.dateLabel === dateLabel) {
      last.docs.push(doc);
    } else {
      groups.push({ dateLabel, docs: [doc] });
    }
  }
  return groups;
}

function StageStepper({ doc }: { doc: DocumentRecord }) {
  const stages = ["pre", "core", "post", "done"] as const;
  const idx = stages.indexOf(doc.stage as (typeof stages)[number]);

  return (
    <div className="flex items-center gap-1.5 text-[11px]">
      {(["pre", "core", "post"] as const).map((step, i) => {
        const isDone = doc.status === "done" || idx > i;
        const isActive = doc.status === "processing" && doc.stage === step;
        const isErr = doc.status === "error" && doc.stage === step;
        return (
          <div key={step} className="flex items-center gap-1">
            <span
              className={`rounded px-1.5 py-0.5 font-medium uppercase ${
                isErr
                  ? "bg-[#fff0f1] text-[#d93645]"
                  : isDone
                    ? "bg-[#edf9f0] text-[#27934a]"
                    : isActive
                      ? "bg-[#f3ecfc] text-[#7b35d8]"
                      : "bg-[#f7f7f8] text-[#777777]"
              }`}
            >
              {step}
            </span>
            {i < 2 && <span className="text-[#cccccc]">→</span>}
          </div>
        );
      })}
    </div>
  );
}

export function UploadView({
  documents,
  isUploading,
  uploadError,
  onUploadFiles,
  onRefresh,
  onOpenDocument,
  onDeleteDocument,
}: UploadViewProps) {
  const inputRef = useRef<HTMLInputElement | null>(null);
  const [selectedFiles, setSelectedFiles] = useState<File[]>([]);
  const [doAnnotate, setDoAnnotate] = useState(true);
  const [doEnrich, setDoEnrich] = useState(true);
  const [dragOver, setDragOver] = useState(false);
  const [expandedLogs, setExpandedLogs] = useState<Record<string, boolean>>({});
  const [deletingId, setDeletingId] = useState<string | null>(null);

  const handleFiles = (list: FileList | null) => {
    if (!list) return;
    setSelectedFiles(Array.from(list));
  };

  const handleSubmit = async () => {
    if (!selectedFiles.length) return;
    await onUploadFiles(selectedFiles, doEnrich, doAnnotate);
    setSelectedFiles([]);
    if (inputRef.current) inputRef.current.value = "";
  };

  const handleDelete = async (docId: string) => {
    setDeletingId(docId);
    try {
      await onDeleteDocument(docId);
    } finally {
      setDeletingId(null);
    }
  };

  return (
    <div className="h-full overflow-y-auto bg-[#f7f7f8] p-6">
      <div className="mx-auto max-w-5xl space-y-5">
        {/* Upload Card */}
        <div className="rounded-xl border border-[#e7e7e7] bg-white p-6 shadow-xs">
          <div className="flex flex-wrap items-center justify-between gap-4">
            <h1 className="text-base font-semibold text-[#171717]">
              Upload Documents
            </h1>
            <button
              type="button"
              onClick={onRefresh}
              className="inline-flex items-center gap-1.5 rounded-lg border border-[#e7e7e7] bg-white px-3 py-1.5 text-xs font-medium text-[#171717] hover:bg-[#f7f7f8]"
            >
              <RefreshCw className="h-3.5 w-3.5 text-[#777777]" />
              <span>Refresh</span>
            </button>
          </div>

          <div
            onDragOver={(e) => {
              e.preventDefault();
              setDragOver(true);
            }}
            onDragLeave={() => setDragOver(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragOver(false);
              handleFiles(e.dataTransfer.files);
            }}
            onClick={() => inputRef.current?.click()}
            className={`mt-5 flex cursor-pointer flex-col items-center justify-center rounded-xl border-2 border-dashed px-6 py-9 transition-colors ${
              dragOver
                ? "border-[#7b35d8] bg-[#f3ecfc]/40"
                : "border-[#dcdcdc] bg-[#f7f7f8]/60 hover:border-[#7b35d8]/60"
            }`}
          >
            <UploadCloud className="h-8 w-8 text-[#7b35d8]" />
            <p className="mt-2 text-sm font-medium text-[#171717]">
              Drop files here or click to browse
            </p>
            <p className="mt-1 text-xs text-[#777777]">
              PDF, DOCX, XLSX, PPTX, images, Markdown, HTML
            </p>
            <input
              ref={inputRef}
              type="file"
              multiple
              accept={ACCEPTED}
              className="hidden"
              onChange={(e) => handleFiles(e.target.files)}
            />
          </div>

          {/* Options & Submit Bar */}
          <div className="mt-4 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[#e7e7e7] bg-[#f7f7f8] px-4 py-3">
            <div className="flex flex-col gap-2">
              <label className="flex cursor-pointer items-center gap-2 text-xs text-[#171717]">
                <input
                  type="checkbox"
                  checked={doAnnotate}
                  onChange={(e) => setDoAnnotate(e.target.checked)}
                  className="h-3.5 w-3.5 rounded accent-[#7b35d8]"
                />
                <span className="font-medium">Annotate</span>
                <span className="text-[#777777]">
                  (xlsx, notes &amp; strikethrough)
                </span>
              </label>

              <label className="flex cursor-pointer items-center gap-2 text-xs text-[#171717]">
                <input
                  type="checkbox"
                  checked={doEnrich}
                  onChange={(e) => setDoEnrich(e.target.checked)}
                  className="h-3.5 w-3.5 rounded accent-[#7b35d8]"
                />
                <span className="font-medium">Enrich</span>
                <span className="text-[#777777]">
                  (figure, table &amp; formula)
                </span>
              </label>
            </div>

            {selectedFiles.length > 0 && (
              <div className="flex flex-wrap items-center gap-3">
                <span className="text-xs text-[#777777]">
                  {selectedFiles.length} file(s):{" "}
                  <span className="font-medium text-[#171717]">
                    {selectedFiles.map((f) => f.name).join(", ")}
                  </span>
                </span>
                <button
                  type="button"
                  onClick={() => void handleSubmit()}
                  disabled={isUploading}
                  className="rounded-lg bg-[#171717] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[#2d2d2d] disabled:opacity-50"
                >
                  {isUploading ? "Uploading..." : "Start"}
                </button>
              </div>
            )}
          </div>

          {uploadError && (
            <div className="mt-3 rounded-lg border border-[#f5c2c7] bg-[#fff0f1] px-3.5 py-2 text-xs text-[#d93645]">
              {uploadError}
            </div>
          )}
        </div>

        {/* Documents List */}
        <div className="rounded-xl border border-[#e7e7e7] bg-white shadow-xs">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[#e7e7e7] px-5 py-3.5">
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold text-[#171717]">Documents</h2>
              <span className="rounded-full bg-[#f7f7f8] px-2 py-0.5 text-[11px] font-medium text-[#777777]">
                {documents.length}
              </span>
            </div>
            <CopyAllLogsButton documents={documents} />
          </div>

          {documents.length === 0 ? (
            <div className="px-5 py-10 text-center text-xs text-[#777777]">
              No documents yet.
            </div>
          ) : (
            <div className="space-y-3 bg-[#f7f7f8]/60 p-3">
              {groupDocumentsByDate(documents).map(({ dateLabel, docs }) => (
                <div
                  key={dateLabel}
                  className="overflow-hidden rounded-lg border border-[#e7e7e7] bg-white"
                >
                  <div className="flex items-center justify-between border-b border-[#e7e7e7] bg-[#f7f7f8]/80 px-4 py-1.5 text-[11px] font-semibold tracking-wide text-[#555555]">
                    <span className="tabular-nums">{dateLabel}</span>
                    <span className="font-normal text-[#777777]">{docs.length}</span>
                  </div>
                  <div className="divide-y divide-[#e7e7e7]">
                    {docs.map((doc) => {
                const logs = doc.logs ?? [];
                const redFlags = doc.red_flags ?? [];
                const lastLog = logs[logs.length - 1];
                const isExpanded = Boolean(expandedLogs[doc.doc_id]);
                const latencySec =
                  doc.metrics?.total_latency_ms !== undefined
                    ? (doc.metrics.total_latency_ms / 1000).toFixed(1)
                    : null;
                const totalTokens = doc.metrics?.tokens?.total;
                const costUsd = doc.metrics?.cost_usd;

                return (
                  <div key={doc.doc_id} className="px-5 py-3.5 hover:bg-[#f7f7f8]/50">
                    <div className="flex flex-wrap items-center justify-between gap-4">
                      <div className="flex min-w-[240px] flex-1 items-start gap-3">
                        <div className="mt-0.5">
                          <FileFormatIcon filename={doc.filename || doc.doc_id} />
                        </div>
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="truncate text-xs font-semibold text-[#171717]">
                              {doc.filename || doc.doc_id}
                            </span>
                            <StatusPill status={doc.status === "processing" ? doc.stage : doc.status} compact />
                            {redFlags.map((flag) => (
                              <span
                                key={flag}
                                className="rounded bg-[#fff7ea] px-1.5 py-0.5 text-[10px] font-medium text-[#b87108]"
                              >
                                {flag}
                              </span>
                            ))}
                          </div>
                          {doc.error ? (
                            <p className="mt-1 text-[11px] text-[#d93645]">{doc.error}</p>
                          ) : lastLog ? (
                            <p className="mt-1 text-[11px] text-[#777777]">
                              [{lastLog.stage} / {lastLog.action}] {lastLog.message}
                            </p>
                          ) : null}
                        </div>
                      </div>

                      <StageStepper doc={doc} />

                      <div className="flex items-center gap-2.5">
                        {latencySec && (
                          <div className="text-right text-[11px] tabular-nums text-[#777777]">
                            <div>{latencySec}s</div>
                            {totalTokens ? (
                              <div>
                                {totalTokens.toLocaleString()} tok
                                {costUsd && costUsd > 0 ? ` · $${costUsd.toFixed(4)}` : ""}
                              </div>
                            ) : null}
                          </div>
                        )}

                        {logs.length > 0 && (
                          <div className="inline-flex items-center overflow-hidden rounded-md border border-[#e7e7e7] bg-white text-[11px]">
                            <button
                              type="button"
                              onClick={() =>
                                setExpandedLogs((prev) => ({
                                  ...prev,
                                  [doc.doc_id]: !prev[doc.doc_id],
                                }))
                              }
                              className="inline-flex items-center gap-1 px-2 py-1 text-[#777777] hover:bg-[#f7f7f8] hover:text-[#171717]"
                              title="Toggle pipeline logs"
                            >
                              <span>Logs ({logs.length})</span>
                              {isExpanded ? (
                                <ChevronUp className="h-3 w-3" />
                              ) : (
                                <ChevronDown className="h-3 w-3" />
                              )}
                            </button>
                            <CopyDocLogsButton doc={doc} />
                          </div>
                        )}

                        <button
                          type="button"
                          disabled={doc.status !== "done"}
                          onClick={() => onOpenDocument(doc.doc_id)}
                          className="rounded-md border border-[#e7e7e7] bg-white px-2.5 py-1 text-xs font-medium text-[#171717] hover:bg-[#f7f7f8] disabled:cursor-not-allowed disabled:opacity-40"
                        >
                          Inspect
                        </button>

                        <button
                          type="button"
                          disabled={deletingId === doc.doc_id}
                          onClick={() => void handleDelete(doc.doc_id)}
                          className="rounded-md border border-[#e7e7e7] bg-white p-1 text-[#777777] hover:border-[#f5c2c7] hover:bg-[#fff0f1] hover:text-[#d93645] disabled:opacity-40"
                          title="Delete document"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    </div>

                    {isExpanded && (
                      <div className="mt-3 space-y-2.5 rounded-lg border border-[#e7e7e7] bg-[#f7f7f8] p-3">
                        {doc.metrics && (
                          <div className="flex flex-wrap items-center gap-2 border-b border-[#e7e7e7] pb-2.5 text-[11px] text-[#333333]">
                            {doc.metrics.stages &&
                              (["pre", "core", "post"] as const).map((st) => {
                                const ms = doc.metrics?.stages?.[st]?.latency_ms;
                                if (ms === undefined) return null;
                                return (
                                  <span
                                    key={st}
                                    className="rounded border border-[#e7e7e7] bg-white px-2 py-0.5 tabular-nums"
                                  >
                                    <span className="font-semibold uppercase text-[#777777]">
                                      {st}:
                                    </span>{" "}
                                    {ms >= 1000 ? `${(ms / 1000).toFixed(2)}s` : `${Math.round(ms)}ms`}
                                  </span>
                                );
                              })}
                            {doc.metrics.tokens?.total ? (
                              <span className="rounded border border-[#e7e7e7] bg-white px-2 py-0.5 tabular-nums">
                                <span className="font-semibold text-[#777777]">Tokens:</span>{" "}
                                in {(doc.metrics.tokens.input ?? 0).toLocaleString()} · out{" "}
                                {(doc.metrics.tokens.output ?? 0).toLocaleString()}
                                {doc.metrics.tokens.thinking
                                  ? ` · think ${doc.metrics.tokens.thinking.toLocaleString()}`
                                  : ""}
                              </span>
                            ) : null}
                            {doc.metrics.model && (
                              <span className="rounded border border-[#e7e7e7] bg-white px-2 py-0.5 font-mono text-[10px] text-[#555555]">
                                {doc.metrics.model}
                              </span>
                            )}
                          </div>
                        )}
                        <div className="max-h-56 space-y-1 overflow-y-auto font-mono text-[11px] text-[#333333]">
                          {logs.map((entry, idx) => {
                            const prevTs = idx > 0 ? Date.parse(logs[idx - 1].ts) : NaN;
                            const curTs = Date.parse(entry.ts);
                            const timeLabel = Number.isNaN(curTs)
                              ? ""
                              : new Date(curTs).toLocaleTimeString([], {
                                  hour12: false,
                                  hour: "2-digit",
                                  minute: "2-digit",
                                  second: "2-digit",
                                });
                            const deltaSec =
                              !Number.isNaN(prevTs) && !Number.isNaN(curTs)
                                ? (curTs - prevTs) / 1000
                                : null;
                            const isErr = entry.stage === "error";
                            const isWarn =
                              !isErr && /warning|error|retry/i.test(entry.message);

                            return (
                              <div
                                key={`${entry.ts}-${idx}`}
                                className={`flex gap-2 ${
                                  isErr
                                    ? "text-[#d93645]"
                                    : isWarn
                                      ? "text-[#b87108]"
                                      : "text-[#333333]"
                                }`}
                              >
                                <span className="shrink-0 tabular-nums text-[#999999]">
                                  {timeLabel}
                                </span>
                                <span className="w-12 shrink-0 text-right tabular-nums text-[#999999]">
                                  {deltaSec !== null && deltaSec >= 0.1
                                    ? `+${deltaSec.toFixed(1)}s`
                                    : ""}
                                </span>
                                <span className="shrink-0 font-semibold text-[#666666]">
                                  [{entry.stage}/{entry.action}]
                                </span>
                                <span className="break-all">{entry.message}</span>
                              </div>
                            );
                          })}
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

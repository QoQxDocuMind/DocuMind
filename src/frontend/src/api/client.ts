import type {
  ConflictListResponse,
  ConflictStatus,
  DocumentIRPayload,
  DocumentRecord,
  Finding,
  UnifiedDocumentJSON,
  XlsxSheetsResponse,
} from "../types/ir";

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  if (!res.ok) {
    let detail = "";
    try {
      const data = (await res.json()) as { detail?: string };
      detail = data.detail || "";
    } catch {
      detail = await res.text();
    }
    throw new ApiError(res.status, detail || `HTTP ${res.status}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  // --- Demo Parsing Backend (/api/documents/...) ---
  health: () => requestJson<{ status: string }>("/health"),

  listDocuments: () => requestJson<DocumentRecord[]>("/api/documents"),

  getDocument: (docId: string) =>
    requestJson<DocumentRecord>(`/api/documents/${encodeURIComponent(docId)}`),

  uploadDocument: (file: File, doEnrich = true, doAnnotate = true) => {
    const form = new FormData();
    form.append("file", file);
    form.append("do_enrich", String(doEnrich));
    form.append("do_annotate", String(doAnnotate));
    return requestJson<DocumentRecord>("/api/documents", {
      method: "POST",
      body: form,
    });
  },

  getDocumentJson: (docId: string) =>
    requestJson<UnifiedDocumentJSON>(
      `/api/documents/${encodeURIComponent(docId)}/json`,
    ),

  getDocumentPreview: (docId: string) =>
    requestJson<{ doc_id: string; content: string }>(
      `/api/documents/${encodeURIComponent(docId)}/preview`,
    ),

  getDocumentIndex: (docId: string) =>
    requestJson<{ doc_id: string; content: string }>(
      `/api/documents/${encodeURIComponent(docId)}/index`,
    ),

  getDocumentSheets: (docId: string) =>
    requestJson<XlsxSheetsResponse>(
      `/api/documents/${encodeURIComponent(docId)}/sheets`,
    ),

  deleteDocument: (docId: string) =>
    requestJson<{ deleted: string }>(
      `/api/documents/${encodeURIComponent(docId)}`,
      { method: "DELETE" },
    ),

  // --- Legacy / Future Conflict endpoints (kept for ConflictDashboardView) ---
  getDocumentIR: (docId: string) =>
    requestJson<DocumentIRPayload>(`/api/documents/${encodeURIComponent(docId)}/ir`),

  getPdfPageUrl: (docId: string, pageNum: number, dpi = 150) =>
    `/api/documents/${encodeURIComponent(docId)}/pages/${pageNum}?dpi=${dpi}`,

  listConflicts: (
    jobId: string,
    filters?: {
      type?: string;
      file?: string;
      severity?: string;
      status?: string;
      min_confidence?: number;
    },
  ) => {
    const params = new URLSearchParams();
    if (filters?.type) params.set("type", filters.type);
    if (filters?.file) params.set("file", filters.file);
    if (filters?.severity) params.set("severity", filters.severity);
    if (filters?.status) params.set("status", filters.status);
    if (filters?.min_confidence !== undefined && filters.min_confidence > 0) {
      params.set("min_confidence", String(filters.min_confidence));
    }
    const qs = params.toString();
    return requestJson<ConflictListResponse>(
      `/api/jobs/${encodeURIComponent(jobId)}/conflicts${qs ? `?${qs}` : ""}`,
    );
  },

  updateConflict: (
    jobId: string,
    findingId: string,
    body: {
      status: ConflictStatus;
      resolved_source_file?: string;
      note?: string;
    },
  ) =>
    requestJson<Finding>(
      `/api/jobs/${encodeURIComponent(jobId)}/conflicts/${encodeURIComponent(findingId)}`,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      },
    ),

  getExportUrl: (jobId: string, format: "json" | "csv" | "markdown") =>
    `/api/jobs/${encodeURIComponent(jobId)}/export?format=${format}`,
};

export type PipelineStage =
  | "queued"
  | "parsing"
  | "recovery"
  | "indexing"
  | "completed"
  | "error";

export type PreviewMode = "pdf_pages" | "xlsx_sheets" | "docx_html" | "pptx_slides";
export type ConflictStatus = "open" | "confirmed" | "dismissed" | "resolved";

export interface SourceRef {
  file: string;
  page?: number | null;
  slide?: number | null;
  sheet?: string | null;
  cell?: string | null;
  paragraph_idx?: number | null;
  shape_name?: string | null;
  connector_id?: string | null;
  bbox?: number[] | null;
}

export interface NormalizedValue {
  value: unknown;
  unit?: string | null;
  qualifier?: string | null;
}

export interface DocumentMetadata {
  title?: string | null;
  pages_or_slides?: number | null;
  coordinate_unit: string;
  parser?: string | null;
  page_width?: number | null;
  page_height?: number | null;
  pages?: Array<{ number: number; width_pt: number; height_pt: number }>;
  slides?: Array<{ number: number; slide_id?: number; hidden?: boolean }>;
  [key: string]: unknown;
}

export interface IRElement {
  id: string;
  type: string;
  reading_order: number;
  level: number;
  parent_id?: string | null;
  text: string;
  bbox?: number[] | null;
  page?: number | null;
  source_ref?: SourceRef | null;
  confidence: number;
  table_id?: string | null;
  normalized?: NormalizedValue | null;
  metadata: Record<string, unknown>;
}

export interface TableCell {
  row: number;
  col: number;
  rowspan: number;
  colspan: number;
  text: string;
  is_header: boolean;
  is_merged: boolean;
  bbox?: number[] | null;
  header_path: string[];
}

export interface IRTable {
  id: string;
  num_rows: number;
  num_cols: number;
  cells: TableCell[];
  page?: number | null;
  bbox?: number[] | null;
  html?: string | null;
  markdown?: string | null;
  source_ref?: SourceRef | null;
  metadata: Record<string, unknown>;
}

export interface DiagramNode {
  id: string;
  text: string;
  shape_id?: unknown;
  bbox?: number[] | null;
  source_ref?: SourceRef | null;
}

export interface DiagramEdge {
  src: string;
  dst: string;
  direction: string;
  label?: string | null;
  connector_id?: unknown;
  source_ref?: SourceRef | null;
  confidence: number;
}

export interface IRDiagram {
  id: string;
  page?: number | null;
  bbox?: number[] | null;
  cropped_image?: string | null;
  nodes: DiagramNode[];
  edges: DiagramEdge[];
  merged_element_ids: string[];
  text_summary?: string | null;
  source_ref?: SourceRef | null;
  metadata: Record<string, unknown>;
}

export interface UnifiedDocumentIR {
  doc_id: string;
  doc_type: string;
  source_file?: string | null;
  metadata: DocumentMetadata;
  elements: IRElement[];
  tables: IRTable[];
  diagrams: IRDiagram[];
  edges: DiagramEdge[];
  findings: Finding[];
}

export interface DocumentJobItem {
  doc_id: string;
  file_name: string;
  doc_type: string;
  stage: PipelineStage;
  progress: number;
  message: string;
  element_count: number;
  table_count: number;
  diagram_count: number;
  pages_or_slides: number;
  error?: string | null;
}

export interface JobResponse {
  job_id: string;
  name: string;
  created_at: string;
  status: "running" | "completed" | "error";
  documents: DocumentJobItem[];
  conflict_count: number;
}

export interface MarkdownBlock {
  id: string;
  kind: string;
  markdown: string;
  element_id?: string | null;
  table_id?: string | null;
  diagram_id?: string | null;
  page?: number | null;
  confidence: number;
  source_ref?: SourceRef | null;
}

export interface AssetItem {
  id: string;
  kind: "diagram" | "image";
  title: string;
  page?: number | null;
  bbox?: number[] | null;
  node_count: number;
  edge_count: number;
  mermaid?: string | null;
  cropped_image?: string | null;
  source_ref?: SourceRef | null;
}

export interface DocumentIRPayload {
  doc_id: string;
  preview_mode: PreviewMode;
  ir: UnifiedDocumentIR;
  markdown: string;
  markdown_blocks: MarkdownBlock[];
  assets: AssetItem[];
}

export interface FindingEvidence {
  file: string;
  page?: number | null;
  slide?: number | null;
  sheet?: string | null;
  cell?: string | null;
  locator?: string | null;
  text?: string | null;
  raw?: string | null;
  normalized?: NormalizedValue | null;
  bbox?: number[] | null;
}

export interface Finding {
  finding_id: string;
  type: string;
  description: string;
  severity: string;
  status: ConflictStatus | string;
  confidence: number;
  entity?: string | null;
  evidence: FindingEvidence[];
  limitations?: string | null;
  resolved_source_file?: string | null;
  resolution_note?: string | null;
}

export interface ConflictListResponse {
  job_id: string;
  total: int_or_number;
  findings: Finding[];
}

type int_or_number = number;

// --- Demo Backend (/api/documents/...) types ---

export type DocStatus = "processing" | "done" | "error";
export type DocStage = "pre" | "core" | "post" | "done" | "error";

export interface DocLogEntry {
  ts: string;
  stage: string;
  action: string;
  message: string;
}

export interface DocMetrics {
  total_latency_ms?: number;
  stages?: Record<string, { latency_ms?: number }>;
  steps?: Record<string, Record<string, unknown>>;
  tokens?: {
    input?: number;
    output?: number;
    thinking?: number;
    total?: number;
  };
  cost_usd?: number;
  model?: string;
}

export interface DocumentRecord {
  doc_id: string;
  filename: string;
  saved_input?: string | null;
  status: DocStatus | string;
  stage: DocStage | string;
  do_enrich?: boolean;
  do_annotate?: boolean;
  red_flags: string[];
  logs: DocLogEntry[];
  metrics: DocMetrics | null;
  error: string | null;
  source_url: string | null;
  pdf_url: string | null;
  output_files: string[];
  created_at?: string | null;
  finished_at?: string | null;
}

export interface UnifiedPage {
  page_no: number;
  width: number;
  height: number;
  unit?: string;
}

export interface UnifiedProvenance {
  page_no?: number | null;
  page_end?: number | null;
  bbox?: [number, number, number, number] | number[] | null;
  extra_bboxes?: Array<{ page_no: number; bbox: number[] }> | null;
  source_backend?: string | null;
  source_label?: string | null;
  source_id?: string | null;
}

export interface UnifiedBlock {
  id: string;
  order: number;
  type: string;
  heading_path?: string[];
  text?: string;
  payload?: Record<string, unknown>;
  enrichment?: Record<string, unknown> | null;
  provenance?: UnifiedProvenance | null;
  include_in_markdown?: boolean;
  markdown?: {
    preview: string;
    index: string;
  };
}

export interface UnifiedDocumentJSON {
  schema_version?: string;
  document?: {
    doc_id?: string;
    source_file?: string;
    source_format?: string;
    parser_backend?: string;
    sheet_name?: string | null;
    num_pages?: number;
    languages?: string[];
    red_flags?: string[];
  };
  pages: UnifiedPage[];
  pdf_meta?: {
    mtime: number;
    pages: UnifiedPage[];
  };
  blocks: UnifiedBlock[];
}

export interface XlsxSheetMerge {
  row: number;
  col: number;
  rowspan: number;
  colspan: number;
}

export interface XlsxSheetInfo {
  name: string;
  mode: "grid" | "pdf";
  pdf_url?: string;
  pages?: UnifiedPage[];
  rows?: string[][];
  merges?: XlsxSheetMerge[];
  total_rows?: number;
  total_cols?: number;
}

export interface XlsxSheetsResponse {
  doc_id: string;
  sheets: XlsxSheetInfo[];
}


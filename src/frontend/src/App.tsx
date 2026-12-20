import { FileSearch, GitCompareArrows, Layers, Upload } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { api } from "./api/client";
import { ParsingReviewView } from "./components/ParsingReviewView";
import { UploadView } from "./components/UploadView";
import type { DocumentRecord } from "./types/ir";

type WorkspaceTab = "upload" | "review" | "conflicts";

function tabFromPath(pathname: string): WorkspaceTab {
  const seg = pathname.replace(/^\/+|\/+$/g, "").split("/")[0]?.toLowerCase();
  if (seg === "review") return "review";
  if (seg === "conflicts") return "conflicts";
  return "upload";
}

export function App() {
  const [documents, setDocuments] = useState<DocumentRecord[]>([]);
  const [activeTab, setActiveTabState] = useState<WorkspaceTab>(() => tabFromPath(window.location.pathname));
  const [selectedDocId, setSelectedDocId] = useState<string | null>(null);
  const [isUploading, setIsUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);

  const setActiveTab = useCallback((tab: WorkspaceTab) => {
    setActiveTabState(tab);
    const targetPath = `/${tab}`;
    if (window.location.pathname !== targetPath) {
      window.history.pushState(null, "", targetPath);
    }
  }, []);

  useEffect(() => {
    const onPopState = () => setActiveTabState(tabFromPath(window.location.pathname));
    window.addEventListener("popstate", onPopState);
    if (window.location.pathname === "/") {
      window.history.replaceState(null, "", `/${activeTab}`);
    }
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  const fetchDocuments = useCallback(async () => {
    try {
      const list = await api.listDocuments();
      setDocuments(list);
      setSelectedDocId((prev) => prev ?? list[0]?.doc_id ?? null);
    } catch {
      // Backend might be offline; keep current state
    }
  }, []);

  useEffect(() => {
    void fetchDocuments();
  }, [fetchDocuments]);

  // Poll every 1.5s while any document is still processing
  const hasProcessing = documents.some((d) => d.status === "processing");
  useEffect(() => {
    if (!hasProcessing) return;
    const timer = window.setInterval(() => {
      void fetchDocuments();
    }, 1500);
    return () => window.clearInterval(timer);
  }, [hasProcessing, fetchDocuments]);

  const handleUploadFiles = async (
    files: File[],
    doEnrich: boolean,
    doAnnotate: boolean,
  ) => {
    setIsUploading(true);
    setUploadError(null);
    try {
      const created: DocumentRecord[] = [];
      for (const file of files) {
        const rec = await api.uploadDocument(file, doEnrich, doAnnotate);
        created.push(rec);
      }
      setDocuments((prev) => {
        const createdIds = new Set(created.map((c) => c.doc_id));
        return [...created, ...prev.filter((d) => !createdIds.has(d.doc_id))];
      });
      if (created[0]) {
        setSelectedDocId(created[0].doc_id);
      }
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : String(err));
    } finally {
      setIsUploading(false);
    }
  };

  const handleDeleteDocument = async (docId: string) => {
    await api.deleteDocument(docId);
    setDocuments((prev) => prev.filter((d) => d.doc_id !== docId));
    setSelectedDocId((prev) => (prev === docId ? null : prev));
  };

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-white text-[#171717]">
      {/* Primary Dark Navigation Bar */}
      <header className="flex h-11 shrink-0 items-center justify-between bg-[#171717] px-4 text-xs text-white">
        <div className="flex items-center gap-4">
          <div className="flex items-center gap-2 font-semibold tracking-tight">
            <span className="flex h-6 w-6 items-center justify-center rounded-md bg-[#7b35d8] text-white">
              <Layers className="h-3.5 w-3.5" />
            </span>
            <span>DocuMind</span>
          </div>

          <nav className="flex items-center gap-1">
            {(
              [
                { id: "upload", label: "Upload", icon: Upload },
                { id: "review", label: "Review", icon: FileSearch },
                { id: "conflicts", label: "Conflicts", icon: GitCompareArrows },
              ] as const
            ).map(({ id, label, icon: Icon }) => {
              const active = activeTab === id;
              return (
                <button
                  key={id}
                  type="button"
                  onClick={() => setActiveTab(id)}
                  className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 font-medium whitespace-nowrap transition-colors ${
                    active
                      ? "bg-white/15 text-white"
                      : "text-white/65 hover:bg-white/10 hover:text-white"
                  }`}
                >
                  <Icon className="h-3.5 w-3.5" />
                  <span>{label}</span>
                </button>
              );
            })}
          </nav>
        </div>
      </header>

      {/* Main Content */}
      <main className="flex-1 overflow-hidden">
        {activeTab === "upload" && (
          <UploadView
            documents={documents}
            isUploading={isUploading}
            uploadError={uploadError}
            onUploadFiles={handleUploadFiles}
            onRefresh={() => void fetchDocuments()}
            onOpenDocument={(docId) => {
              setSelectedDocId(docId);
              setActiveTab("review");
            }}
            onDeleteDocument={handleDeleteDocument}
          />
        )}

        {activeTab === "review" && (
          <ParsingReviewView
            documents={documents}
            selectedDocId={selectedDocId}
            onSelectDoc={setSelectedDocId}
          />
        )}

        {activeTab === "conflicts" && (
          <div className="flex h-full flex-col items-center justify-center bg-[#f7f7f8] p-6 text-center">
            <GitCompareArrows className="h-8 w-8 text-[#777777]" />
            <p className="mt-3 text-sm font-medium text-[#171717]">
              Conflict Dashboard
            </p>
            <p className="mt-1 max-w-md text-xs text-[#777777]">
              Conflict checking is not connected yet.
            </p>
          </div>
        )}
      </main>
    </div>
  );
}

export default App;

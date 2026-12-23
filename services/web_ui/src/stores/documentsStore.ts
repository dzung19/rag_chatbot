import { create } from "zustand";
import type { DocumentInfo, DocumentStatusEventPayload } from "../types/api";
import type { UploadProgressItem } from "../types/chat";
import {
  fetchDocuments,
  uploadDocumentFile,
  deleteDocument,
  triggerSharePointSync,
  getSharePointAuthUrl,
} from "../api/endpoints";
import { useToastStore } from "./toastStore";

let documentsFetchInFlight: Promise<void> | null = null;
let documentEventSource: EventSource | null = null;
let eventSourceSubscribers = 0;

const UPLOAD_DONE_DISMISS_MS = 4000;
const UPLOAD_FAILED_DISMISS_MS = 6000;
const uploadDismissTimers = new Map<string, ReturnType<typeof setTimeout>>();

interface DocumentsState {
  documents: DocumentInfo[];
  isLoading: boolean;
  isSyncing: boolean;
  uploads: UploadProgressItem[];

  fetchDocuments: (silent?: boolean) => Promise<void>;
  uploadFiles: (files: File[]) => Promise<void>;
  dismissUpload: (id: string) => void;
  deleteDocument: (id: string) => Promise<void>;
  syncSharePoint: () => Promise<void>;
  initDocumentEvents: () => () => void;
  handleDocumentStatusUpdate: (payload: DocumentStatusEventPayload) => void;
}

function clearUploadDismissTimer(id: string) {
  const existing = uploadDismissTimers.get(id);
  if (existing) {
    clearTimeout(existing);
    uploadDismissTimers.delete(id);
  }
}

export const useDocumentsStore = create<DocumentsState>()((set, get) => {
  const scheduleUploadDismiss = (id: string, delayMs: number) => {
    clearUploadDismissTimer(id);
    const timer = setTimeout(() => {
      uploadDismissTimers.delete(id);
      set((state) => ({
        uploads: state.uploads.filter((u) => u.id !== id),
      }));
    }, delayMs);
    uploadDismissTimers.set(id, timer);
  };

  return {
  documents: [],
  isLoading: false,
  isSyncing: false,
  uploads: [],

  dismissUpload: (id: string) => {
    clearUploadDismissTimer(id);
    set((state) => ({
      uploads: state.uploads.filter((u) => u.id !== id),
    }));
  },

  initDocumentEvents: () => {
    eventSourceSubscribers++;

    if (!documentEventSource) {
      const es = new EventSource("/api/v1/documents/events");
      documentEventSource = es;

      es.addEventListener("document_status", (event: MessageEvent) => {
        try {
          const payload = JSON.parse(event.data) as DocumentStatusEventPayload;
          get().handleDocumentStatusUpdate(payload);
        } catch (err) {
          console.error("Failed to parse document status event:", err);
        }
      });

      es.onerror = (err) => {
        // EventSource will automatically retry in the background
        console.debug("Document SSE connection issue, retrying...", err);
      };
    }

    return () => {
      eventSourceSubscribers = Math.max(0, eventSourceSubscribers - 1);
      if (eventSourceSubscribers === 0 && documentEventSource) {
        documentEventSource.close();
        documentEventSource = null;
      }
    };
  },

  handleDocumentStatusUpdate: (payload: DocumentStatusEventPayload) => {
    const {
      document_id,
      filename,
      status,
      stage,
      chunks_processed,
      total_chunks,
      chunks_count,
      error,
    } = payload;

    // 1. Update existing document in table state
    set((state) => {
      const exists = state.documents.some((d) => d.document_id === document_id);
      if (exists) {
        return {
          documents: state.documents.map((d) =>
            d.document_id === document_id
              ? {
                  ...d,
                  status: (status === "completed" ||
                  status === "failed" ||
                  status === "processing" ||
                  status === "pending"
                    ? status
                    : d.status) as DocumentInfo["status"],
                  chunk_count:
                    typeof chunks_count === "number" && chunks_count > 0
                      ? chunks_count
                      : typeof total_chunks === "number" && total_chunks > 0
                        ? total_chunks
                        : d.chunk_count,
                  error_message: error || d.error_message,
                }
              : d
          ),
        };
      }
      return state;
    });

    // 2. Compute percentage progress for upload progress queue items
    let computedProgress: number | null = null;
    if (status === "completed") {
      computedProgress = 100;
    } else if (status === "pending" || stage === "queued") {
      computedProgress = 15;
    } else if (status === "processing") {
      if (stage === "parsing") {
        computedProgress = 35;
      } else if (
        typeof chunks_processed === "number" &&
        typeof total_chunks === "number" &&
        total_chunks > 0
      ) {
        computedProgress = Math.min(
          99,
          40 + Math.round((chunks_processed / total_chunks) * 60)
        );
      } else {
        computedProgress = 45;
      }
    }

    const toSchedule: Array<{ id: string; delayMs: number }> = [];

    set((state) => ({
      uploads: state.uploads.map((u) => {
        if (u.filename === filename) {
          if (status === "completed") {
            if (u.status !== "done") {
              toSchedule.push({ id: u.id, delayMs: UPLOAD_DONE_DISMISS_MS });
            }
            return { ...u, status: "done", progress: 100 };
          }
          if (status === "failed") {
            if (u.status !== "failed") {
              toSchedule.push({ id: u.id, delayMs: UPLOAD_FAILED_DISMISS_MS });
            }
            return { ...u, status: "failed", error: error || "Processing failed" };
          }
          if (status === "cancelled") {
            if (u.status !== "failed") {
              toSchedule.push({ id: u.id, delayMs: UPLOAD_FAILED_DISMISS_MS });
            }
            return { ...u, status: "failed", error: "Cancelled" };
          }
          if (computedProgress !== null) {
            return {
              ...u,
              status: "uploading",
              progress: Math.max(u.progress, computedProgress),
            };
          }
        }
        return u;
      }),
    }));

    for (const entry of toSchedule) {
      scheduleUploadDismiss(entry.id, entry.delayMs);
    }

    // If new document not yet in list or status changed, sync list silently
    const exists = get().documents.some((d) => d.document_id === document_id);
    if (!exists) {
      void get().fetchDocuments(true);
    }

    // 3. Real-time push notification toast
    if (status === "completed") {
      useToastStore
        .getState()
        .pushToast(
          `Tài liệu "${filename}" đã được xử lý thành công (${chunks_count ?? 0} chunks).`,
          "success"
        );
    } else if (status === "failed") {
      useToastStore
        .getState()
        .pushToast(
          `Xử lý tài liệu "${filename}" thất bại: ${error || "Lỗi không xác định"}`,
          "error"
        );
    } else if (status === "cancelled") {
      useToastStore
        .getState()
        .pushToast(`Quá trình xử lý tài liệu "${filename}" đã bị hủy.`, "info");
    }
  },

  fetchDocuments: async (silent = false) => {
    // Các nơi gọi đồng thời dùng chung request đang chạy.
    if (documentsFetchInFlight) {
      return documentsFetchInFlight;
    }

    if (!silent) {
      set({ isLoading: true });
    }

    documentsFetchInFlight = (async () => {
      try {
        const data = await fetchDocuments();

        set({
          documents: data.documents || [],
        });
      } catch (err: unknown) {
        const message =
          err instanceof Error
            ? err.message
            : "Failed to load documents";

        if (silent) {
          console.warn("Failed to refresh documents:", message);
        } else {
          useToastStore.getState().pushToast(message, "error");
        }
      } finally {
        if (!silent) {
          set({ isLoading: false });
        }
      }
    })().finally(() => {
      documentsFetchInFlight = null;
    });

    return documentsFetchInFlight;
  },

  uploadFiles: async (files: File[]) => {
    if (!files.length) return;

    // Create queue items
    const newItems: UploadProgressItem[] = files.map((file) => ({
      id: Math.random().toString(36).slice(2, 9),
      filename: file.name,
      progress: 0,
      status: "queued",
    }));

    set((state) => ({ uploads: [...newItems, ...state.uploads] }));

    for (let i = 0; i < files.length; i++) {
      const file = files[i];
      const item = newItems[i];

      // Set uploading
      set((state) => ({
        uploads: state.uploads.map((u) =>
          u.id === item.id ? { ...u, status: "uploading", progress: 10 } : u
        ),
      }));

      try {
        const res = await uploadDocumentFile(file);
        if (res?.status === "completed") {
          set((state) => ({
            uploads: state.uploads.map((u) =>
              u.id === item.id ? { ...u, status: "done", progress: 100 } : u
            ),
          }));
          scheduleUploadDismiss(item.id, UPLOAD_DONE_DISMISS_MS);
          useToastStore
            .getState()
            .pushToast(`Tài liệu "${file.name}" đã tồn tại và được tái sử dụng.`, "success");
        } else if (res?.status === "failed") {
          set((state) => ({
            uploads: state.uploads.map((u) =>
              u.id === item.id ? { ...u, status: "failed", error: res.message || "Processing failed" } : u
            ),
          }));
          scheduleUploadDismiss(item.id, UPLOAD_FAILED_DISMISS_MS);
        } else {
          useToastStore.getState().pushToast(`Đã tải lên "${file.name}", đang xử lý trong nền...`, "info");
        }
      } catch (err: unknown) {
        const errorMsg = err instanceof Error ? err.message : "Upload failed";
        set((state) => ({
          uploads: state.uploads.map((u) =>
            u.id === item.id ? { ...u, status: "failed", error: errorMsg } : u
          ),
        }));
        scheduleUploadDismiss(item.id, UPLOAD_FAILED_DISMISS_MS);
        useToastStore.getState().pushToast(`Failed to upload "${file.name}": ${errorMsg}`, "error");
      }
    }

    // Refresh documents list after batch upload to show pending/processing state
    await get().fetchDocuments(true);
  },

  deleteDocument: async (documentId: string) => {
    try {
      await deleteDocument(documentId);
      set((state) => ({
        documents: state.documents.filter((d) => d.document_id !== documentId),
      }));
      useToastStore.getState().pushToast("Document deleted", "success");
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to delete document";
      useToastStore.getState().pushToast(msg, "error");
    }
  },

  syncSharePoint: async () => {
    set({ isSyncing: true });
    try {
      await triggerSharePointSync();
      useToastStore
        .getState()
        .pushToast(
          "SharePoint sync started in background. Documents will appear shortly.",
          "info"
        );
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "";
      if (msg === "O365_AUTH_REQUIRED") {
        try {
          const authData = await getSharePointAuthUrl();
          if (authData.url) {
            window.location.href = authData.url;
            return;
          }
        } catch {
          useToastStore.getState().pushToast("Failed to retrieve Microsoft login URL.", "error");
        }
      } else {
        useToastStore
          .getState()
          .pushToast(msg || "Failed to trigger sync. Check Azure credentials.", "error");
      }
    } finally {
      set({ isSyncing: false });
    }
  },
  };
});

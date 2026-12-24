import React, { useState } from "react";
import { Copy, Check, RefreshCw, ThumbsUp, ThumbsDown, FileSpreadsheet, Loader2 } from "lucide-react";
import { useChatStore } from "../../stores/chatStore";
import { useToastStore } from "../../stores/toastStore";
import { exportCompareExcelApi } from "../../api/endpoints";
import type { Source } from "../../types/api";
import styles from "./MessageActions.module.css";

interface MessageActionsProps {
  conversationId: string;
  messageId: string;
  content: string;
  sources?: Source[];
  feedback?: "up" | "down";
  feedbackPending?: boolean;
  feedbackPendingAction?: "up" | "down";
  feedbackSaving?: boolean;
  canRate: boolean;
}

function sanitizeFilenamePart(raw: string): string {
  return raw
    .replace(/[\\/:*?"<>|\r\n]+/g, "_")
    .replace(/\s+/g, "_")
    .replace(/_+/g, "_")
    .replace(/^_+|_+$/g, "")
    .slice(0, 80);
}

function buildExportDocumentName(sources?: Source[], content?: string): string {
  if (sources && sources.length > 0) {
    const uniqueNames: string[] = [];
    const seen = new Set<string>();
    for (const src of sources) {
      const fn = (src.filename || "").trim();
      if (!fn || fn.toLowerCase() === "unknown") continue;
      const base = fn.replace(/\.[^/.]+$/, "").trim();
      const key = base.toLowerCase();
      if (base && !seen.has(key)) {
        seen.add(key);
        uniqueNames.push(base);
      }
      if (uniqueNames.length >= 2) break;
    }
    if (uniqueNames.length > 0) {
      const sanitized = sanitizeFilenamePart(uniqueNames.join("_"));
      if (sanitized) return sanitized;
    }
  }

  if (content) {
    const billMatch = content.match(
      /\|\s*\d+\s*\|\s*(?:Số\s*Bill|Số\s*B\/L|Bill\s*No\.?)\s*\|\s*([^|\n]+)\|/i
    );
    if (billMatch && billMatch[1]) {
      const candidate = billMatch[1].replace(/\*\*/g, "").trim();
      if (candidate && candidate !== "-" && candidate !== "N/A") {
        const sanitized = sanitizeFilenamePart(candidate);
        if (sanitized) return sanitized;
      }
    }
  }

  return new Date().toISOString().slice(0, 10).replace(/-/g, "");
}

export const MessageActions: React.FC<MessageActionsProps> = ({
  conversationId,
  messageId,
  content,
  sources,
  feedback,
  feedbackPending,
  feedbackPendingAction,
  feedbackSaving,
  canRate,
}) => {
  const { regenerate, setFeedback, isStreaming } = useChatStore();
  const { pushToast } = useToastStore();
  const [copied, setCopied] = useState(false);
  const [isExporting, setIsExporting] = useState(false);

  // Check if content contains comparison tables (Table 1: TỔNG HỢP ĐIỂM ĐÚNG or Table 2: ĐIỂM CẦN XỬ LÝ)
  const isCompareReport =
    /##\s*1\.\s*TỔNG HỢP ĐIỂM ĐÚNG/i.test(content) ||
    /##\s*2\.\s*ĐIỂM CẦN XỬ LÝ/i.test(content) ||
    /Tổng số điểm đúng:\s*\d+/i.test(content);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(content);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // Ignore
    }
  };

  const handleRegenerate = () => {
    if (!isStreaming) {
      regenerate(messageId);
    }
  };

  const handleExportExcel = async () => {
    if (isExporting) return;
    setIsExporting(true);
    try {
      const docName = buildExportDocumentName(sources, content);
      const exportName = `Ket_qua_doi_chieu_BL_${docName}`;
      const documentIds = [...new Set(
        (sources || []).map((source) => source.document_id).filter((id): id is string => !!id)
      )];
      const blob = await exportCompareExcelApi(
        content, exportName, documentIds.length === 2 ? documentIds : []
      );
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${exportName}.xlsx`;
      document.body.appendChild(a);
      a.click();
      window.URL.revokeObjectURL(url);
      document.body.removeChild(a);
      pushToast("Xuất file Excel thành công.", "success");
    } catch (err) {
      console.error("Export Excel error:", err);
      pushToast("Xuất file Excel thất bại. Vui lòng thử lại sau.", "error");
    } finally {
      setIsExporting(false);
    }
  };

  return (
    <div className={styles.actionBar}>
      {isCompareReport && (
        <button
          className={styles.excelBtn}
          onClick={handleExportExcel}
          disabled={isExporting}
          title="Xuất kết quả đối chiếu ra file Excel (2 sheet)"
          aria-label="Xuất kết quả đối chiếu ra file Excel"
        >
          {isExporting ? <Loader2 size={13} className="spin" /> : <FileSpreadsheet size={13} />}
          <span>{isExporting ? "Đang xuất..." : "Xuất Excel"}</span>
        </button>
      )}

      <button
        className={styles.actionBtn}
        onClick={handleCopy}
        title="Copy response"
        aria-label="Copy response"
      >
        {copied ? (
          <Check size={14} color="var(--badge-green-text)" />
        ) : (
          <Copy size={14} />
        )}
      </button>

      <button
        className={styles.actionBtn}
        onClick={handleRegenerate}
        disabled={isStreaming}
        title="Regenerate response"
        aria-label="Regenerate response"
      >
        <RefreshCw size={14} />
      </button>

      <button
        className={`${styles.actionBtn} ${feedback === "up" ? styles.active : ""}`}
        onClick={() => void setFeedback(conversationId, messageId, "up")}
        disabled={!canRate || feedbackSaving}
        aria-pressed={feedback === "up"}
        title="Good response"
        aria-label="Thumbs up"
      >
        <ThumbsUp size={14} />
      </button>

      <button
        className={`${styles.actionBtn} ${feedback === "down" ? styles.active : ""}`}
        onClick={() => void setFeedback(conversationId, messageId, "down")}
        disabled={!canRate || feedbackSaving}
        aria-pressed={feedback === "down"}
        title="Bad response"
        aria-label="Thumbs down"
      >
        <ThumbsDown size={14} />
      </button>
      {feedbackPending && !feedbackSaving && (
        <span role="status">
          Đánh giá chưa được lưu. Bấm lại {feedbackPendingAction === "up" ? "Like" : "Dislike"} để thử lưu.
        </span>
      )}
    </div>
  );
};

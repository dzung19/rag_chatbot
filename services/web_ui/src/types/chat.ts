import type { Source } from "./api";

export type MessageRole = "user" | "assistant";

export type MessageStatus = "streaming" | "done" | "error" | "stopped";

export interface ChatMessage {
  id: string;
  serverMessageId?: string;
  turnId?: string;
  role: MessageRole;
  content: string;
  sources: Source[];
  status: MessageStatus;
  feedback?: "up" | "down";
  feedbackPending?: boolean;
  feedbackPendingAction?: "up" | "down";
  feedbackSaving?: boolean;
  createdAt: number;
}

export interface Conversation {
  id: string;
  title: string;
  messages: ChatMessage[];
  updatedAt: number;
  selectedDocumentIds?: string[];
}

export interface UploadProgressItem {
  id: string;
  filename: string;
  progress: number;
  status: "queued" | "uploading" | "done" | "failed";
  error?: string;
}

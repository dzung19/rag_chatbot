Kế hoạch Triển khai Phase 1 — Event-Driven Ingestion & OneDrive Sync với RabbitMQ
1. Mục tiêu & Bài toán giải quyết

Chuyển đổi toàn bộ luồng Upload tài liệu (Gateway → Ingestion), Đồng bộ OneDrive/Local (OneDrive Connector → Ingestion) và Thông báo trạng thái thời gian thực (Ingestion → Gateway → Web UI) từ mô hình gọi REST đồng bộ sang kiến trúc Message-Driven bất đồng bộ qua RabbitMQ.

Các vấn đề hiện tại được giải quyết triệt để
Nghẽn HTTP & Timeout khi OCR: Hiện hàm upload_document trong main.py chạy toàn bộ PyMuPDF + RapidOCR + Chunking ngay bên trong HTTP request trước khi trả kết quả, sau đó mới đẩy phần Embedding vào BackgroundTasks (lưu trên RAM, mất trắng job nếu container restart).
Nguy cơ tràn RAM/CPU khi đồng bộ hàng loạt: main.py của onedrive-connector bắn tuần tự requests.post(..., timeout=60.0) không có hàng đợi ưu tiên; nếu người dùng upload 2 file B/L để đối chiếu đúng lúc OneDrive đang đồng bộ 50 file quy định, hệ thống bị tranh chấp CPU gay gắt.
Callback ngược giòn (Brittle Callback): ingestion đang gọi ngược HTTP POST /internal/documents/{id}/notify sang main.py của gateway. Nếu gateway restart hoặc chạy nhiều replica, thông báo SSE tới trình duyệt sẽ bị rớt.
2. Kiến trúc Phase 1
Sơ đồ luồng tổng thể (Claim-Check + Priority Queue + Pub/Sub Events)

IMPORTANT

Claim-Check Pattern (Không nhét file nhị phân vào RabbitMQ): File gốc (có thể tới 50MB) được ghi trực tiếp vào Docker volume dùng chung uploaded_docs (/app/uploaded_docs/{document_id}{ext}). Message đi qua RabbitMQ chỉ chứa JSON metadata nhẹ (< 1 KB), giúp broker cực nhanh và tốn rất ít RAM.

Luồng chống Race Condition khi đính kèm file trực tiếp trong khung Chat

Trong chatStore.ts, khi người dùng đính kèm 2 file B/L vào khung chat và bấm Gửi ngay, UI gọi uploadDocumentFile rồi gọi liền POST /api/v1/chat với selected_document_ids. Khi chuyển sang bất đồng bộ (202 Accepted), ta xử lý mượt bằng 2 cơ chế kết hợp:

3. Thiết kế Topology RabbitMQ & Message Schema
3.1. Exchanges & Queues
Thành phần Tên Loại / Cấu hình chính Mục đích
Command Exchange rag.commands direct, durable=True Nhận lệnh xử lý tài liệu
Main Job Queue ingest.jobs durable=True, x-max-priority=10, x-dead-letter-exchange=rag.dlx Hàng đợi chính cho worker OCR/Embedding (priority=9 cho người dùng, priority=2 cho OneDrive sync)
Retry Queue ingest.jobs.retry durable=True, message TTL động (5s → 20s → 60s), DLX quay về rag.commands Chờ thử lại khi Ollama / Qdrant / DB tạm nghẽn
Dead-Letter Exchange & Queue rag.dlx → ingest.jobs.dlq fanout → durable=True Lưu các message thất bại sau 3 lần retry hoặc file lỗi định dạng để kiểm tra trên RabbitMQ UI
Event Exchange rag.events topic, durable=True Phát sự kiện document.status.* và document.deleted tới gateway (và các service khác ở Phase 3)
3.2. Cấu trúc Message (shared/messaging/schemas.py)
python
class IngestJobMessage(BaseModel):
    job_id: str
    document_id: str
    filename: str
    safe_filename: str          # "<document_id>.<ext>" trong /app/uploaded_docs
    file_type: DocumentType
    file_size_bytes: int
    content_hash: str
    source: Literal["upload", "onedrive", "local_sync"] = "upload"
    priority: int = Field(default=9, ge=1, le=10)
    retry_count: int = 0
    request_id: str | None = None
    enqueued_at: str
class DocumentStatusEvent(BaseModel):
    document_id: str
    filename: str
    status: Literal["pending", "processing", "completed", "failed", "cancelled"]
    stage: Literal["queued", "parsing", "embedding", "done", "error"] = "queued"
    text_ready: bool = False
    chunks_processed: int = 0
    total_chunks: int = 0
    chunks_count: int = 0
    error: str | None = None
    timestamp: str
4. Chi tiết các Hạng mục Công việc (Step-by-Step Tasks)
Task 1: Bổ sung hạ tầng RabbitMQ & Cấu hình dùng chung
Files chỉnh sửa:
docker-compose.yml
.env.example
config.py
Chi tiết thực hiện:
Thêm service rabbitmq (rabbitmq:3.13-management-alpine) vào docker-compose.yml:
Mở port 5672:5672 (AMQP) và 15672:15672 (Management Dashboard).
Gắn volume bền vững rabbitmq_data:/var/lib/rabbitmq và healthcheck rabbitmq-diagnostics -q ping.
Gắn chung volume uploaded_docs:/app/uploaded_docs cho cả gateway, onedrive-connector và ingestion.
Bổ sung vào Settings trong shared/config.py và .env.example:
RABBITMQ_URL=amqp://rag_mq:rag_mq_password@rabbitmq:5672/
INGEST_WORKER_PREFETCH=1 (bảo vệ CPU/RAM khi OCR và Embed chạy cùng máy)
INGEST_MAX_RETRIES=3
DOC_READY_WAIT_TIMEOUT=180
Task 2: Xây dựng Module Messaging & Đưa StateStore lên shared/
Files tạo mới / chỉnh sửa:
Tạo mới shared/messaging/__init__.py
Tạo mới shared/messaging/schemas.py
Tạo mới shared/messaging/rabbitmq.py (aio-pika robust connection, khai báo topology idempotent, hàm publish_ingest_job, publish_status_event, consume_ingest_jobs, subscribe_status_events)
Tạo mới shared/file_validation.py (tách các hàm _validate_file_extension, _validate_magic_bytes, _compute_hash từ services/ingestion/main.py ra dùng chung cho gateway và onedrive-connector)
Đưa state_store.py lên shared/state_store.py (giữ re-export ở services/ingestion/state_store.py để tương thích ngược 100%).
Thêm aio-pika>=9.4.0 vào requirements.txt của gateway, ingestion, onedrive_connector.
Task 3: Tách Ingestion Worker trên services/ingestion
Files tạo mới / chỉnh sửa:
Tạo mới services/ingestion/worker.py
Chỉnh sửa main.py
Chi tiết thực hiện:
Viết IngestionWorker trong services/ingestion/worker.py chạy trong lifespan của rag-ingestion (hoặc có thể tách thành container worker độc lập chỉ bằng cách đổi command trong Docker Compose):
Đặt channel.set_qos(prefetch_count=settings.ingest_worker_prefetch).
Bước 1: Kiểm tra store.is_cancelled(document_id) → nếu đã bị xóa trong lúc chờ hàng đợi thì xóa file tạm và ack().
Bước 2: Phát event processing (stage="parsing"), chạy parse + OCR + chunk, lưu full_documents và document_chunks vào PostgreSQL & SQLite.
Bước 3: Phát ngay event processing (stage="embedding", text_ready=True, total_chunks=...) để mở khóa tức thì cho các tác vụ đọc toàn văn như business-compare.
Bước 4: Gọi Ollama tạo vector theo batch, lưu vào Qdrant, cập nhật trạng thái completed trong DB, phát event completed qua rag.events rồi ack().
Phân loại lỗi Retry vs DLQ:
Lỗi tạm thời (httpx.RequestError, TimeoutException, lỗi kết nối Qdrant/Postgres): nếu retry_count < settings.ingest_max_retries, đẩy sang ingest.jobs.retry với TTL tăng dần (5000ms, 20000ms, 60000ms). Quá số lần thử → chuyển vào ingest.jobs.dlq, đánh dấu DB failed và phát event failed.
Lỗi dữ liệu vĩnh viễn (ValueError không trích xuất được chữ, file rỗng/hỏng): đánh dấu failed, đẩy bản ghi vào ingest.jobs.dlq để lưu vết và không retry vô ích.
Thay thế hàm _notify_gateway (gọi HTTP ngược) bằng publish_status_event qua rag.events.
Giữ endpoint POST /ingest/upload ở chế độ mỏng (chỉ validate + ghi file + publish vào RabbitMQ) để đảm bảo tương thích ngược nếu có script nội bộ gọi trực tiếp port 8001.
Cập nhật /ingest/health kiểm tra thêm kết nối RabbitMQ.
Task 4: Chuyển Gateway sang bất đồng bộ (Producer + Event Subscriber)
Files chỉnh sửa:
main.py
Chi tiết thực hiện:
Trong lifespan của gateway: khởi tạo kết nối aio-pika và chạy subscriber lắng nghe rag.events (document.status.*) → đẩy thẳng vào document_broadcaster.broadcast(...) để phục vụ SSE /api/v1/documents/events cho trình duyệt.
Refactor POST /api/v1/documents/upload:
Validate định dạng, dung lượng, magic bytes ngay tại gateway.
Tính content_hash và kiểm tra trùng lặp nguyên tử qua StateStore (nếu đã tồn tại bản sạch trong DB → trả ngay 200 OK tái sử dụng như logic hiện tại).
Nếu là file mới: ghi xuống /app/uploaded_docs/{document_id}{ext}, gọi store.claim_document(..., status="pending"), publish IngestJobMessage(priority=9, source="upload") vào rag.commands và trả 202 Accepted (status="pending") trong vài mili-giây (không còn gọi HTTP sang ingestion).
Refactor GET /api/v1/documents và GET /api/v1/documents/{id}/status đọc trực tiếp từ StateStore (giúp trang quản lý tài liệu vẫn mở nhanh ngay cả khi worker ingestion đang bận 100% CPU chạy OCR).
Cập nhật /api/v1/health hiển thị trạng thái kết nối của rabbitmq.
Task 5: Chuyển OneDrive Connector sang đẩy hàng đợi ưu tiên thấp
Files chỉnh sửa:
main.py
Chi tiết thực hiện:
Thay lời gọi requests.post(ingestion_url, timeout=60.0) bằng luồng:
Tính SHA-256 trước → kiểm tra StateStore.get_document_by_hash: nếu file trên SharePoint/Local chưa thay đổi và đã completed thì bỏ qua ngay lập tức (tăng tốc các lần sync định kỳ thứ Sáu lên hàng chục lần).
Với file mới/thay đổi: lưu vào /app/uploaded_docs/{document_id}{ext}, claim_document và publish IngestJobMessage(priority=2, source="onedrive").
Cập nhật _sync_status phân biệt rõ files_enqueued, files_skipped_unchanged, errors.
Task 6: Đảm bảo mượt trải nghiệm Chat đính kèm file (rag_engine & web_ui)
Files chỉnh sửa:
main.py
documentsStore.ts
Chi tiết thực hiện:
Trong services/rag_engine/main.py: thêm helper await _wait_for_selected_documents(selected_document_ids, mode) trước khi truy vấn:
Nếu đang dùng skill business-compare: chỉ cần bảng full_documents đã có bản ghi cho đủ các ID (tức worker vừa xong bước OCR/Parse, text_ready=True) là chạy đối chiếu ngay, không bắt người dùng chờ bước tạo Embedding.
Nếu đang dùng các skill hỏi đáp RAG thông thường: chờ trạng thái completed (kiểm tra mỗi 0.5s, tối đa DOC_READY_WAIT_TIMEOUT=180s); nếu failed thì báo lỗi rõ tên file hỏng.
Trong documentsStore.ts: cập nhật handleDocumentStatusUpdate hiển thị thêm tiến độ phần trăm dựa trên chunks_processed / total_chunks từ sự kiện SSE processing.
5. Kế hoạch Kiểm thử & Xác minh (Verification Plan)
Unit & Integration Tests (tests/test_phase1_rabbitmq.py):
Kiểm tra khai báo topology Exchanges/Queues idempotent.
Kiểm tra thứ tự ưu tiên: đẩy 5 job priority=2 (OneDrive) rồi đẩy 1 job priority=9 (Chat upload) → xác nhận worker lấy job priority=9 xử lý ngay sau job đang chạy.
Kiểm tra Retry & DLQ: giả lập Ollama trả lỗi 503 2 lần rồi hồi phục ở lần 3 → job vẫn completed; giả lập lỗi đủ 3 lần → message nằm trong ingest.jobs.dlq và trạng thái DB chuyển failed.
Kiểm tra Deduplication: upload lại cùng 1 file PDF trả kết quả tức thì không tạo job trùng trên RabbitMQ.
Kiểm chứng End-to-End trực tiếp trên Docker Compose:
Dựng stack với rabbitmq, kiểm tra RabbitMQ Management UI (http://localhost:15672) và /api/v1/health.
Upload cặp chứng từ 824761.pdf + 824761b.pdf trực tiếp trong khung Chat và bấm đối chiếu ngay → xác nhận Gateway trả 202 tức thì, Ingestion chạy OCR từ queue ưu tiên 9, RAG Engine bắt đầu đối chiếu ngay khi text_ready=True và SSE cập nhật tiến độ completed trên giao diện.

NOTE

Khả năng mở rộng (Horizontal Scaling): Sau Phase 1, nếu muốn tăng tốc xử lý hàng loạt trên máy nhiều nhân CPU, bạn chỉ cần chạy docker compose up --scale ingestion=2 — RabbitMQ sẽ tự động chia tải công việc giữa các worker mà không cần sửa thêm bất kỳ dòng code nào.
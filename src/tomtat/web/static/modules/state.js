// Quản lý trạng thái dùng chung toàn ứng dụng (shared state store)

export const store = {
  FILES: [],
  RPD_STATUS: [],
  LLM_PROVIDER: "gemini",
  PROVIDER_INFO: null,
  PROXY_PROBE: null,
  CURRENT_STEM: null,
  CURRENT_STATE: null,
  CURRENT_UNITS: null,
  CURRENT_VERSIONS: [],
  SELECTIONS: {}, // {doc_n: Set(id)}
  RUNNING_STEMS: new Set(), // tập các stem đang được AI xử lý (batch hoặc rerun)
  LOCAL_RERUN_STEMS: new Set(), // tập các stem đang được tab này chạy rerunStep
  QUEUED_STEMS: new Set(), // tập các stem đang chờ lượt khi đã chạy đủ số luồng cho phép
  LOCAL_QUEUED_STEMS: new Set(), // khóa lạc quan trong lúc chờ API /rerun phản hồi
  QUEUED_STEPS: {}, // {stem: "label" | "extract" | "abstract" | "judge" | "all"}
  QUEUED_POSITIONS: {}, // {stem: 1, 2, ...}
  QUEUED_OUTAGE_STEMS: new Set(), // tập các stem đang chờ hạ nhiệt bão 503 trong hàng chờ rerun
  QUEUED_OUTAGE_S: {}, // {stem: số giây còn lại chờ hạ nhiệt bão 503}
  OUTAGE_PAUSE_REMAINING_S: 0, // số giây tạm nghỉ bão 503 còn lại (batch hoặc rerun đơn lẻ)
  OUTAGE_PAUSE_REASON: "",
  PENDING_RERUN_JOBS: new Map(), // stem -> { jobId, step, labelVi, notifiedStart, notifiedOutage }
  SEEN_RERUN_JOB_IDS: new Set(), // các jobId đã xử lý hoàn tất/toast trên tab này
  ALLOWED_WORKERS: 3, // số luồng song song tối đa hiện cho phép (theo trạng thái chạy thực tế trên server)
  MAX_WORKERS: 3, // trần cứng số luồng tối đa của cấu hình hiện hành (pool_scaling.max_workers)
  STOPPING_STEMS: new Set(), // tập các stem đã bấm Dừng và đang đợi luồng dừng hẳn
  RUNNING_STEPS: {}, // {stem: "inspect" | "label" | "extract" | "abstract" | "judge"}
  RUNNING_ENDPOINTS: {}, // {stem: "TK#1 :4981" | "TK#2 :4982" | "chờ TK rảnh"}
  PROXY_ENDPOINTS: [], // trạng thái trực tiếp từng tài khoản Proxy (in_flight, active_stem, disabled...)
  BATCH_ACTIVE: false,
  BATCH_STOPPED: false,
  BATCH_PROGRESS_TEXT: "",
  CUSTOM_EDITED: false,
  SORT_ORDER: "desc", // Mặc định: file ở cuối sẽ lên đầu, file đầu sẽ về cuối
};

export function isStemRunning(stem) {
  return Boolean(stem && (store.RUNNING_STEMS.has(stem) || store.LOCAL_RERUN_STEMS.has(stem)));
}

export function isStemQueued(stem) {
  return Boolean(
    stem &&
      !isStemRunning(stem) &&
      (store.QUEUED_STEMS.has(stem) || store.LOCAL_QUEUED_STEMS.has(stem))
  );
}

export function isStemBusy(stem) {
  return isStemRunning(stem) || isStemQueued(stem);
}

export function isStemOutageQueued(stem) {
  return Boolean(stem && isStemQueued(stem) && store.QUEUED_OUTAGE_STEMS.has(stem));
}

export function formatPauseVi(sec) {
  const s = Math.max(1, Math.round(Number(sec) || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return m > 0 ? (r > 0 ? `${m}p${r}s` : `${m}p`) : `${r}s`;
}

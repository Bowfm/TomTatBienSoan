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
  EXCERPTS: {}, // {doc_n: {uid: [span1, ...]}} — phần trích lọc đang dùng cho từng câu
  EXCERPT_MEMORY: {}, // {doc_n: {uid: [span1, ...]}} — nhớ phần trích 1 phần khi bỏ tick rồi tick lại
  RUNNING_STEMS: new Set(), // tập các stem đang được AI xử lý (batch hoặc rerun)
  LOCAL_RERUN_STEMS: new Set(), // tập các stem đang được tab này chạy rerunStep
  QUEUED_STEMS: new Set(), // tập các stem đang chờ lượt khi đã chạy đủ số luồng cho phép
  LOCAL_QUEUED_STEMS: new Set(), // khóa lạc quan trong lúc chờ API /rerun phản hồi
  QUEUED_STEPS: {}, // {stem: "label" | "extract" | "abstract" | "judge" | "all"}
  QUEUED_POSITIONS: {}, // {stem: 1, 2, ...}
  QUEUED_OUTAGE_STEMS: new Set(), // tập các stem đang chờ hạ nhiệt bão 503 trong hàng chờ rerun
  QUEUED_PROXY_LOCK_STEMS: new Set(), // tập các stem đang chờ tài khoản Proxy tự mở khóa theo giờ hẹn
  QUEUED_OUTAGE_S: {}, // {stem: số giây còn lại chờ hạ nhiệt bão 503 hoặc chờ mở khóa Proxy}
  OUTAGE_PAUSE_REMAINING_S: 0, // số giây tạm nghỉ bão 503 còn lại (batch hoặc rerun đơn lẻ)
  OUTAGE_PAUSE_REASON: "",
  PROXY_LOCK_PAUSE_REMAINING_S: 0, // số giây tạm nghỉ chờ tài khoản Proxy tự mở khóa theo giờ hẹn
  PROXY_LOCK_PAUSE_REASON: "",
  PROXY_LOCK_PAUSE_LABEL: "",
  PROXY_LOCK_PAUSE_UNTIL_VI: "",
  PENDING_RERUN_JOBS: new Map(), // stem -> { jobId, step, labelVi, notifiedStart, notifiedOutage }
  SEEN_RERUN_JOB_IDS: new Set(), // các jobId đã xử lý hoàn tất/toast trên tab này
  ALLOWED_WORKERS: 3, // số luồng song song tối đa hiện cho phép (theo trạng thái chạy thực tế trên server)
  MAX_WORKERS: 3, // trần cứng số luồng tối đa của cấu hình hiện hành (pool_scaling.max_workers)
  STOPPING_STEMS: new Set(), // tập các stem đã bấm Dừng và đang đợi luồng dừng hẳn
  RUNNING_STEPS: {}, // {stem: "inspect" | "label" | "extract" | "abstract" | "judge"}
  RUNNING_ENDPOINTS: {}, // {stem: "TK#1 :4981" | "TK#2 :4982" | "chờ TK rảnh"}
  PROXY_ENDPOINTS: [], // trạng thái trực tiếp từng tài khoản Proxy (in_flight, active_stem, disabled...)
  PROXY_MODEL_OUTAGES: [], // trạng thái mạch ngắt nghẽn model Proxy (model, state, remaining_s, until_epoch...)
  BATCH_ACTIVE: false,
  BATCH_MODE: "pipeline", // "pipeline" | "judge"
  BATCH_STOPPED: false,
  BATCH_PENDING_STEMS: new Set(), // các stem đang nằm trong hàng đợi _batch_pending của batch đang chạy
  PIPELINE_BATCH_ACTIVE: false, // làn Chạy AI chính đang chạy
  JUDGE_BATCH_ACTIVE: false, // làn Chấm bù G-Eval đang chạy (có thể song song cùng Chạy AI)
  JUDGE_BATCH_STOPPED: false,
  JUDGE_PENDING_STEMS: new Set(), // các stem đang chờ trong làn Chấm bù G-Eval
  BATCH_PROGRESS_TEXT: "",
  JUDGE_PROGRESS_TEXT: "", // dòng tiến độ thứ 2 khi cả 2 làn cùng chạy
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
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) return m > 0 ? `${h}g${String(m).padStart(2, "0")}p` : `${h}g`;
  return m > 0 ? (r > 0 ? `${m}p${r}s` : `${m}p`) : `${r}s`;
}

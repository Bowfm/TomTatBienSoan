// Hằng số và ngữ cảnh trạng thái dùng chung cho các submodule của Editor
export const editorCtx = {
  checkTimer: null,
  autoSaveSeq: 0,
  autoSavePromise: null,
  assembleSeq: 0,
  previewVersionHandler: null,
  ensureTrackingHandler: null,
  lastRenderedStem: null,
  selectFileReqSeq: 0,
  skipNextAiControls: false,
  approvingInFlight: false,
};

export const STEP_NAMES_VI = {
  inspect: "Đọc cấu trúc",
  label: "Gán nhãn",
  label_extract: "Gán nhãn & Trích chọn",
  extract: "Trích chọn",
  extract_abstract: "Trích chọn & Biên soạn",
  from_extract: "Từ Trích chọn → hết",
  abstract: "Biên soạn",
  from_abstract: "Từ Biên soạn → hết",
  judge: "Chấm G-Eval",
  all: "Chạy lại cả bài",
};

export const STALE_PART_NAMES_VI = {
  extract: "Bản trích chọn",
  abstract: "Bản biên soạn",
  judge: "Điểm G-Eval",
};

export const VERSION_SOURCE_VI = {
  "ai:pipeline": "🤖 AI toàn bài",
  "ai:label": "🤖 AI gán nhãn",
  "ai:label_extract": "🤖 AI gán nhãn & trích chọn",
  "ai:extract": "🤖 AI trích chọn",
  "ai:extract_abstract": "🤖 AI trích chọn & biên soạn",
  "ai:from_extract": "🤖 AI từ trích chọn → hết",
  "ai:abstract": "🤖 AI biên soạn",
  "ai:from_abstract": "🤖 AI từ biên soạn → hết",
  "ai:judge": "🤖 AI chấm G-Eval",
  user: "👤 Lưu thủ công",
  approve: "✅ Đã duyệt",
  restore: "↩ Khôi phục",
  "auto:before_ai": "🛡 Tự lưu trước AI",
  "auto:before_restore": "🛡 Tự lưu trước rollback",
};

export function registerPreviewVersionHandler(fn) {
  editorCtx.previewVersionHandler = fn;
}

export function registerEnsureTrackingHandler(fn) {
  editorCtx.ensureTrackingHandler = fn;
}


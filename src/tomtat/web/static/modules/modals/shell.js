// Tiện ích khung hộp thoại dùng chung cho các modal
export function setPreviewModalWide(wide) {
  const box = document.querySelector("#preview-modal .modal-box");
  if (box) box.classList.toggle("modal-box-wide", Boolean(wide));
}


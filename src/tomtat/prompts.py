"""Nạp mẫu prompt từ thư mục prompts\\ (Jinja2) và định nghĩa JSON Schema cho Gemini."""
from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, Undefined

from . import STYLE_SLUGS, STYLES

LABEL_SCHEMA = {
    "type": "object",
    "properties": {
        "label": {
            "type": "string",
            "enum": STYLES,
            "description": "Nhãn phong cách chức năng chung của toàn bài.",
        },
        "per_doc": {
            "type": "array",
            "description": "Phân loại phong cách cho từng văn bản gốc.",
            "items": {
                "type": "object",
                "properties": {
                    "doc": {"type": "integer", "description": "Số thứ tự văn bản (1..n)."},
                    "label": {"type": "string", "enum": STYLES},
                    "reason": {"type": "string", "description": "Dấu hiệu nhận biết ngắn gọn."},
                },
                "required": ["doc", "label", "reason"],
            },
        },
        "confidence": {
            "type": "string",
            "enum": ["cao", "trung_binh", "thap"],
            "description": "Mức độ chắc chắn của nhãn đã chọn.",
        },
        "reason": {
            "type": "string",
            "description": "Lý do ngắn gọn bằng tiếng Việt cho nhãn chung.",
        },
    },
    "required": ["label", "per_doc", "confidence", "reason"],
}

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "selections": {
            "type": "array",
            "description": "Danh sách đơn vị câu/đề mục được chọn theo từng văn bản.",
            "items": {
                "type": "object",
                "properties": {
                    "doc": {"type": "integer", "description": "Số thứ tự văn bản (1..n)."},
                    "ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Danh sách id đơn vị được chọn theo thứ tự tăng dần.",
                    },
                    "excerpts": {
                        "type": "array",
                        "description": (
                            "Tùy chọn: chỉ liệt kê các id trong `ids` mà bạn chỉ muốn lấy MỘT PHẦN "
                            "ý chính (bỏ các vế phụ/dẫn dắt/ví dụ không phải ý chính trong câu). "
                            "Mọi id chọn nguyên cả câu KHÔNG cần đưa vào `excerpts`."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "integer",
                                    "description": "id đơn vị cần trích lọc phần ý chính (thuộc `ids`).",
                                },
                                "spans": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": (
                                        "Một hoặc nhiều đoạn NGUYÊN VĂN 100% (chép chính xác từng ký tự, "
                                        "không thêm/sửa chữ, không cắt giữa từ) nằm trong đơn vị `id` "
                                        "theo đúng thứ tự gốc."
                                    ),
                                },
                            },
                            "required": ["id", "spans"],
                        },
                    },
                },
                "required": ["doc", "ids"],
            },
        },
        "note": {
            "type": "string",
            "description": "Ghi chú ngắn về cách chọn và ước tính tổng số từ.",
        },
    },
    "required": ["selections", "note"],
}

LABEL_EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        **LABEL_SCHEMA["properties"],
        **EXTRACT_SCHEMA["properties"],
    },
    "required": [*LABEL_SCHEMA["required"], *EXTRACT_SCHEMA["required"]],
}

ABSTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "abstract": {
            "type": "string",
            "description": (
                "Văn bản tóm tắt biên soạn hoàn chỉnh (ngắt đoạn bằng xuống dòng thực sự, "
                "tuyệt đối không viết ký tự \\n theo nghĩa đen, thực thể HTML/XML như &#10; hay thẻ <br>/Markdown)."
            ),
        },
        "note": {
            "type": "string",
            "description": (
                "Ghi chú ngắn về cách biên soạn hoặc cách đã sửa lỗi "
                "(nếu văn bản có quan điểm nhạy cảm/gây tranh cãi: nêu rõ thuộc nhóm trung lập thận trọng "
                "cho cáo buộc chưa kiểm chứng hoặc đối tượng không phải Việt Nam, giữ nguyên lập trường đấu tranh "
                "phù hợp chủ trương của Đảng, hay nhóm phản động/xuyên tạc nhắm trực tiếp vào Đảng Cộng sản Việt Nam "
                "và Nhà nước Việt Nam — chỉ nhóm này mới định khung phê phán cô đọng 1–2 lần, dẫn ngôi thứ ba xuyên suốt "
                "(không lặp dày ≥ 3 cụm phê phán ngoài gốc và không đặt ở tiêu đề), đặt ngoặc kép cụm từ "
                "quy chụp và tự rà soát từng câu độc lập)."
            ),
        },
    },
    "required": ["abstract", "note"],
}

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "extract_ok": {
            "type": "boolean",
            "description": (
                "Đánh giá Bản trích chọn có bao quát đủ các điều/khoản/ý trọng tâm của văn bản gốc, "
                "không bỏ sót phần sau chuỗi đánh số, không cắt cụt giữa mệnh đề và không dính nhiễu OCR "
                "(số trang lẻ, tiêu đề đầu trang, chú thích cắt cụt) hay không (true = đạt, false = cần sửa)."
            ),
        },
        "extract_issue": {
            "type": "string",
            "description": (
                "Nếu extract_ok=false: chỉ rõ các điều/khoản/ý trọng tâm bị bỏ sót hoặc chỗ cắt cụt/nhiễu OCR cần sửa "
                "(kèm gợi ý dùng excerpts trích lọc ngắn từng khoản nếu cần); nếu extract_ok=true trả về chuỗi rỗng \"\"."
            ),
        },
        "issues": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Phải phân tích và liệt kê TRƯỚC mọi vấn đề cụ thể phát hiện được "
                "(bịa ý/suy diễn/tự đặt tổng số ngoài gốc hoặc tự bịa luận điểm phản bác ngoài nguồn, "
                "rút gọn làm lệch quan hệ bổ ngữ/mục đích/mẫu số so sánh, lược mất từ tình thái/lượng từ/động từ định hướng, "
                "treo chủ ngữ hoặc nhập nhằng chủ thể, sai hoặc làm tròn số liệu, "
                "đổi dấu phẩy thập phân, đổi lập trường — gồm trung lập hóa quan điểm đấu tranh phù hợp chủ trương của Đảng; "
                "áp nhầm giọng phê phán gay gắt thay vì trung lập, thận trọng cho cáo buộc chưa kiểm chứng/tin giả hoặc "
                "quan điểm độc hại/nhạy cảm hướng về đối tượng khác không phải Việt Nam; hoặc trung lập hóa quá mức, "
                "'tuột' chủ ngữ dẫn, thiếu ngoặc kép cụm từ quy chụp — hoặc ngược lại lạm dụng lặp dày ≥ 3 cụm phê phán "
                "ngoài bản gốc / đặt từ phê phán ở tiêu đề gây tụt G-Eval & BARTScore — với nội dung phản động/xuyên tạc nhắm trực tiếp vào "
                "Đảng Cộng sản Việt Nam và Nhà nước Việt Nam — lẫn phát ngôn với sự kiện, "
                "bỏ sót ý chính/query, tách thừa dòng trống sai số khối đa văn bản, lỗi mạch văn hoặc sai quy tắc phong cách). "
                "Mỗi mục ghi rõ `[Tiêu chí] chỗ sai -> cách sửa ngắn gọn`; trả về [] nếu hoàn hảo."
            ),
        },
        "summary": {
            "type": "string",
            "description": (
                "Nhận xét đối chiếu tổng quát ngắn gọn cả Bản trích chọn và đủ 4 tiêu chí Bản biên soạn "
                "(Phù hợp / Liền mạch / Trung thực / Trôi chảy) trước khi chốt điểm."
            ),
        },
        "relevance": {"type": "number", "description": "Điểm mức độ phù hợp (1.0-5.0, bước 0.5), chốt sau khi đã liệt kê issues/summary."},
        "coherence": {"type": "number", "description": "Điểm mức độ liền mạch (1.0-5.0, bước 0.5), chốt sau khi đã liệt kê issues/summary."},
        "consistency": {"type": "number", "description": "Điểm tính nhất quán/trung thực (1.0-5.0, bước 0.5), chốt sau khi đã liệt kê issues/summary."},
        "fluency": {"type": "number", "description": "Điểm độ trôi chảy & chuẩn phong cách (1.0-5.0, bước 0.5), chốt sau khi đã liệt kê issues/summary."},
    },
    "required": ["issues", "summary", "relevance", "coherence", "consistency", "fluency"],
}

DISTILL_RULES_SCHEMA = {
    "type": "object",
    "properties": {
        "label_rules": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Tối đa 10 quy tắc ngắn gọn (1 câu/mục) phân biệt 5 phong cách chức năng rút ra từ các ca người duyệt đã sửa nhãn.",
        },
        "extract_rules": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Tối đa 6 quy tắc ngắn gọn về cách trích chọn cô đọng tối ưu ROUGE-2 rút ra từ đối chiếu bài Đạt vs Trượt.",
        },
        "abstract_rules": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Tối đa 8 quy tắc ngắn gọn về hành văn, độ súc tích và cách gom ý khi biên soạn rút ra từ các bài đã duyệt/chỉnh sửa.",
        },
        "style_rules": {
            "type": "object",
            "description": "Quy tắc bổ sung riêng theo từng phong cách chức năng (tối đa 3 mục/phong cách).",
            "properties": {
                s: {"type": "array", "items": {"type": "string"}}
                for s in STYLES
            },
        },
        "judge_calibration_notes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Tối đa 5 lưu ý ngắn giúp giám khảo G-Eval nội bộ soi sát hơn các tiêu chí mà hệ thống chấm thật phạt nặng.",
        },
        "summary": {
            "type": "string",
            "description": "Tóm tắt ngắn 1-2 câu về những kinh nghiệm cốt lõi vừa đúc kết được.",
        },
    },
    "required": ["label_rules", "abstract_rules", "summary"],
}


class PromptRenderer:
    def __init__(self, prompts_dir: Path):
        self.dir = Path(prompts_dir)
        self.env = Environment(
            loader=FileSystemLoader(str(self.dir), encoding="utf-8"),
            undefined=Undefined,
            trim_blocks=True,
            lstrip_blocks=True,
            autoescape=False,
        )

    def system(self) -> str:
        return (self.dir / "system.md").read_text(encoding="utf-8").strip()

    def style_guide(self, style: str) -> str:
        slug = STYLE_SLUGS.get(style)
        if not slug:
            return ""
        p = self.dir / "styles" / f"{slug}.md"
        return p.read_text(encoding="utf-8").strip() if p.exists() else ""

    def render(self, template_name: str, **ctx) -> str:
        tpl = self.env.get_template(template_name)
        return tpl.render(**ctx).strip()

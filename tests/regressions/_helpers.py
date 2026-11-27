"""Helpers và fixtures dùng chung cho toàn bộ bộ test hồi quy trong `tests/regressions/`."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import time

from helpers import PROJECT_ROOT, read_frontend_source
from tomtat.config import Config, load_config
from tomtat.llm import MockClient
from tomtat.web import create_app

__all__ = [
    "PROJECT_ROOT",
    "read_frontend_source",
    "_make_batch_cfg",
    "_run_batch_and_measure",
    "_setup_version_test_env",
    "_make_bug_073_vaccine_doc_data",
    "_build_bug_095_single_para_data",
    "_FakeResp",
    "_make_proxy_cfg",
]



def _make_batch_cfg(tmp_path, monkeypatch, max_workers):
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: [f"key_{i}" for i in range(48)])
    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["workers"] = 2
    if max_workers is None:
        cfg.pop("max_workers", None)
    else:
        cfg["max_workers"] = max_workers
    monkeypatch.setattr(cfg, "reload", lambda: None)  # giữ nguyên cấu hình test, không nạp lại từ đĩa
    return cfg


def _run_batch_and_measure(cfg, monkeypatch, stems, concurrency):
    import threading
    import time as _time

    import tomtat.services.batch_service as bs

    state = {"cur": 0, "peak": 0}
    lock = threading.Lock()

    def fake_process_file(docx_path, cfg_, client, **kw):
        with lock:
            state["cur"] += 1
            state["peak"] = max(state["peak"], state["cur"])
        _time.sleep(0.15)
        with lock:
            state["cur"] -= 1

    monkeypatch.setattr(bs, "process_file", fake_process_file)
    mgr = bs.BatchManager(
        cfg,
        client_factory=lambda _c, force_mock=False: object(),
        files_resolver=lambda _c: {},
    )
    res = mgr.start(stems, concurrency=concurrency)
    assert res["ok"], res
    workers = mgr.executor._max_workers
    deadline = _time.time() + 10
    while mgr.status()["active"] and _time.time() < deadline:
        _time.sleep(0.02)
    st = mgr.status()
    assert not st["active"]
    assert st["done_count"] == len(stems) and st["err_count"] == 0
    return workers, state["peak"]


def _setup_version_test_env(tmp_path, monkeypatch):
    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: None)
    inp = tmp_path / "input" / "M54629.docx"
    inp.parent.mkdir(parents=True, exist_ok=True)
    inp.write_bytes((cfg.root / "samples" / "M54629.docx").read_bytes())
    return cfg, inp


def _make_bug_073_vaccine_doc_data(cfg: dict) -> tuple[dict, dict[str, int]]:
    """Tạo dữ liệu văn bản lịch tiêm chủng mô phỏng chính xác cấu trúc S86170 (mục đánh số liền câu + gạch đầu dòng con)."""
    from tomtat.units import build_units, compute_budget

    paras = [
        "Quá tuyệt❤️❤️",
        "📌📌Lịch tiêm phòng đầy đủ cho trẻ từ 0 - 24 tháng tuổi mà Cha Mẹ Cần Phải Ghi Nhớ",
        "Vắc-xin giúp bảo vệ sức khỏe của trẻ bằng cách ngăn ngừa các bệnh truyền nhiễm nghiêm trọng.",
        (
            "1. Giai đoạn sơ sinh - Tiêm vắc-xin phòng viêm gan B (mũi 1) trong vòng 24 giờ đầu sau sinh "
            "hoặc càng sớm càng tốt nếu con bị hoãn chưa tiêm được vắc-xin trong vòng 24 giờ sau sinh. "
            "- Tiêm vắc-xin phòng bệnh Lao trong vòng 30 ngày đầu sau sinh."
        ),
        (
            "2. Giai đoạn 1 tháng tuổi Tiêm vắc-xin phòng bệnh viêm gan B (mũi 2) nếu mẹ có mang virus viêm gan B. "
            "Nếu mẹ không mang virus viêm gan B thì tiêm lúc 2 tháng tuổi trong vắc-xin kết hợp 6 trong 1 hoặc 5 trong 1."
        ),
        (
            "3. Giai đoạn 6 tuần đến 2 tháng tuổi - Uống vắc-xin phòng tiêu chảy do Rotavirus (liều 1) "
            "và tiêm vắc-xin phòng viêm phổi, viêm màng não, viêm tai giữa do phế cầu (mũi 1). "
            "- Tiêm vắc-xin phòng bệnh viêm gan B (mũi 2) và phòng bạch hầu - ho gà - uốn ván - bại liệt - viêm màng não mủ do Haemophilus influenzae (mũi 1) lúc trẻ tròn 2 tháng tuổi. "
            "Có thể sử dụng vắc-xin 6 trong 1 (Chương trình tiêm chủng dịch vụ) hoặc 5 trong 1 trong Chương trình tiêm chủng mở rộng và uống thêm bại liệt liều 1."
        ),
        (
            "4. Giai đoạn 3 tháng tuổi - Uống vắc-xin phòng tiêu chảy do Rotavirus (liều 2) - Tiêm vắc-xin phòng viêm phổi, viêm màng não, viêm tai giữa do phế cầu (mũi 2) "
            "- Tiêm vắc-xin phòng bệnh viêm gan B (mũi 3) và phòng bạch hầu - ho gà - uốn ván - bại liệt - viêm màng não mủ do Haemophilus influenzae (mũi 2). "
            "Có thể sử dụng vắc-xin 6 trong 1 mũi 2 hoặc 5 trong 1 + uống vắc-xin phòng bại liệt liều 2 theo Chương trình tiêm chủng mở rộng."
        ),
        (
            "5. Giai đoạn 4 tháng tuổi - Uống vắc-xin phòng tiêu chảy do Rotavirus (liều 3 nếu dùng Rotateq) - Tiêm vắc-xin phòng viêm phổi, viêm màng não, viêm tai giữa do phế cầu (mũi 3) "
            "- Tiêm vắc-xin phòng bệnh viêm gan B (mũi 4) và phòng bạch hầu - ho gà - uốn ván - bại liệt - viêm màng não mủ do Haemophilus influenzae (mũi 3). "
            "Có thể sử dụng vắc-xin 6 trong 1 mũi 3 hoặc 5 trong 1 + uống vắc-xin phòng bại liệt liều 3 theo Chương trình tiêm chủng mở rộng."
        ),
        (
            "6. Giai đoạn 5 tháng tuổi: Tiêm 1 liều vắc-xin phòng bại liệt nếu 2-3-4 tháng tuổi sử dụng vắc-xin 5 trong 1 và uống bại liệt tại Phường/xã. "
            "7. Giai đoạn 6 tháng tuổi: - Tiêm vắc-xin phòng bệnh cúm (mũi 1). "
            "Mũi 2 tiêm sau mũi 1 một tháng, sau đó tiêm nhắc lại hàng năm. "
            "- Tiêm vắc-xin phòng viêm màng não do não mô cầu B,C gồm 2 mũi cách nhau tối thiểu 6-8 tuần."
        ),
        (
            "8. Giai đoạn 9 -12 tháng tuổi Tiêm vắc-xin phòng bệnh sởi hoặc vắc-xin phòng sởi - quai bị - rubella (MMR mũi 1). "
            "Nếu mũi 1 tiêm lúc 9 đến dưới 12 tháng thì tiêm nhắc MMR sau 6 tháng và nhắc lại sau 4 năm. "
            "Khi có dịch sởi, vắc-xin MVVAC có thể tiêm từ 6 tháng tuổi để bảo vệ sớm cho trẻ. "
            "- Nếu không được tiêm vắc-xin có thành phần kháng nguyên sởi trước 1 tuổi thì 12 tháng tiêm MMR mũi 1, sau 6 tháng tiêm tăng cường và 4 năm sau nhắc mũi 2. "
            "- Vắc-xin phòng viêm não Nhật Bản Imojev có thể tiêm từ 9 tháng tuổi gồm 2 mũi cách nhau 1-2 năm. "
            "Có thể tiêm cùng ngày với vắc-xin phòng sởi hoặc tiêm cách tối thiểu 1 tháng."
        ),
        (
            "9. Giai đoạn 12 - 24 tháng tuổi - Tiêm vắc-xin phòng bệnh viêm não Nhật Bản B: chọn 1 trong 2 loại vắc-xin nếu chưa tiêm Imojev (mũi 1). "
            "- Vắc-xin Imojev tiêm mũi 1 và nhắc mũi 2 sau 1-2 năm. "
            "- Vắc-xin Jevax tiêm mũi 1, mũi 2 sau 1-2 tuần và mũi 3 sau 1 năm. "
            "Sau đó cứ 3 năm tiêm nhắc lại 1 lần ít nhất đến 15 tuổi. "
            "- Tiêm vắc-xin phòng bệnh thủy đậu (mũi 1), mũi 2 tiêm nhắc lại sau 4 năm. "
            "- Tiêm vắc-xin phòng bệnh viêm gan A (mũi 1). "
            "Mũi 2 tiêm nhắc lại sau 6 - 12 tháng. "
            "- Tiêm vắc-xin phòng bệnh viêm gan B và bạch hầu - ho gà - uốn ván - bại liệt - viêm màng não mủ do Haemophilus influenzae mũi 4 lúc 18 tháng và hoàn thành trước 24 tháng. "
            "- Tiêm vắc-xin phòng thương hàn từ tròn 24 tháng, mũi 2 nhắc lại sau 3 năm. "
            "CÁC BÀ MẸ LƯU Ý ĐỂ ĐEM CON TIÊM PHÒNG ĐÚNG LỊCH ĐÚNG ĐỘ TUỔI NHÉ."
        ),
    ]
    units = build_units(paras)
    total = sum(u["words"] for u in units)
    data = {
        "file": "S86170_test.docx",
        "kind": "S",
        "query": "",
        "docs": [{"n": 1, "row": 1, "words": total, "units": units}],
        "budget": compute_budget(total, cfg),
        "ai_extract": "",
        "ai_abstract": "",
    }
    anchors: dict[str, int] = {}
    for u in units:
        t = u["text"]
        for k in range(1, 10):
            if t.startswith(f"{k}. "):
                anchors[f"m{k}"] = u["id"]
        if t.startswith("- Tiêm vắc-xin phòng bệnh Lao"):
            anchors["lao"] = u["id"]
        if t.startswith("- Tiêm vắc-xin phòng bệnh thủy đậu"):
            anchors["thuy_dau"] = u["id"]
    return data, anchors


def _build_bug_095_single_para_data(cfg: dict) -> dict:
    """Tạo dữ liệu 1 đoạn (`para=1`) gồm 10 đơn vị không dấu câu / sau chấm chữ thường như S98259."""
    from tomtat.units import compute_budget, split_unit_in_data

    pieces = [
        "dưới thời trước Việt Nam có rất nhiều chương trình truyền hình đặc sắc luôn thu hút khán giả",
        "các sản phẩm công nghệ thông tin mới được tạo ra cùng nhiều trò chơi giải trí quen thuộc",
        "những Nhà Văn hóa của 63tinh thành là nền móng dưới thời kỳ hiện đại hóa đất nước",
        "khu vực miền Bắc có nhiều công trình hạ tầng giao thông mới được triển khai đồng bộ",
        "tóm lại là đất nước Việt Nam có được cuộc sống bình thường như hôm nay nhờ nhiều yếu tố lịch sử .",
        "nói tóm lại là giai đoạn sau dựa trên những nền tảng kinh tế xã hội đã có để chọn lọc phát triển",
        "sau mười năm chấn chỉnh bộ máy nhà nước đã lập lại kỷ cương pháp luật vững chắc hơn.",
        "phần bình luận cá nhân dài dòng kể lại nhiều chi tiết phụ bên lề không thật sự cần thiết",
        "trong suy nghĩ của tác giả mỗi giai đoạn phát triển đều có ưu điểm và hạn chế cần đánh giá khách quan.",
        "nói tóm lại là đất nước Việt Nam có nhiều nhân tài với thế mạnh quản lý riêng biệt .",
    ]
    full_text = " ".join(pieces)
    total_w = len(full_text.split())
    data = {
        "file": "S98259_sim.docx",
        "kind": "S",
        "query": "",
        "docs": [
            {
                "n": 1,
                "row": 1,
                "words": total_w,
                "units": [{"id": 1, "para": 1, "text": full_text, "words": total_w}],
            }
        ],
        "ai_extract": "",
        "ai_abstract": "",
        "budget": compute_budget(total_w, cfg),
    }
    # Mô phỏng đúng thao tác người dùng tách thủ công bằng ✂ (mọi đơn vị giữ nguyên para=1)
    cur_uid = 1
    for part in pieces[:-1]:
        data, (_, next_uid) = split_unit_in_data(data, 1, cur_uid, len(part), cfg)
        cur_uid = next_uid
    return data


class _FakeResp:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = "", headers: dict | None = None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (json.dumps(payload, ensure_ascii=False) if payload is not None else "")
        self.content = self.text.encode("utf-8")
        self.headers = headers or {}

    def json(self):
        if self._payload is not None:
            return self._payload
        return json.loads(self.text)


def _make_proxy_cfg(tmp_path: Path, **oc_overrides) -> Config:
    base = load_config()
    cfg = Config(copy.deepcopy(dict(base)))
    cfg.root = tmp_path
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(base.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    (tmp_path / "input").mkdir(exist_ok=True)
    (tmp_path / "output").mkdir(exist_ok=True)
    (tmp_path / "work").mkdir(exist_ok=True)
    cfg["llm"] = {"provider": "openai_compat"}
    oc = copy.deepcopy(cfg.get("openai_compat") or {})
    oc.update({
        "base_url": "http://127.0.0.1:4981/openai/v1",
        "api_key": "",
        "model": "gemini-4-neon",
        "fallback_models": [],
        "min_interval_s": 0.0,
        "jitter_s": [0.0, 0.0],
        "backoff_base_s": 0.0,
        "backoff_max_s": 0.0,
        "max_retries": 2,
        "strict_model": True,
        "max_workers": 1,
    })
    oc.update(oc_overrides)
    cfg["openai_compat"] = oc
    return cfg

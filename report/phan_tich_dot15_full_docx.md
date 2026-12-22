# Báo cáo Phân tích Định lượng Tập Đạt vs Không Đạt

- **Tổng bài đã chấm có `.docx`:** **907** | Đạt: **678** (**74.75%**) | Không đạt: **229** (25.25%)
- **Phân rã tổ hợp tiêu chí trượt:** `rouge`: 138, `geval`: 69, `geval, rouge`: 21, `bartscore`: 1

## 1. Theo phong cách chức năng
| Phong cách | Tổng | Đạt | Trượt | Tỷ lệ Đạt | Trượt ROUGE | Trượt G-Eval |
|---|---:|---:|---:|---:|---:|---:|
| sinh hoạt hằng ngày | 235 | 157 | 78 | **66.8%** | 53 (22.6%) | 29 (12.3%) |
| khoa học | 274 | 210 | 64 | **76.6%** | 55 (20.1%) | 11 (4.0%) |
| chính luận | 91 | 48 | 43 | **52.8%** | 22 (24.2%) | 31 (34.1%) |
| báo chí - công luận | 302 | 260 | 42 | **86.1%** | 28 (9.3%) | 18 (6.0%) |
| hành chính - công vụ | 5 | 3 | 2 | **60.0%** | 1 (20.0%) | 1 (20.0%) |

## 2. Theo bậc độ dài văn bản gốc
| Độ dài gốc (từ) | Tổng | Đạt | Trượt | Tỷ lệ Đạt | Trượt ROUGE | Trượt G-Eval |
|---|---:|---:|---:|---:|---:|---:|
| 500-999 | 57 | 49 | 8 | **86.0%** | 2 (3.5%) | 6 (10.5%) |
| 1000-1499 | 513 | 434 | 79 | **84.6%** | 42 (8.2%) | 40 (7.8%) |
| 1500-2499 | 257 | 171 | 86 | **66.5%** | 63 (24.5%) | 31 (12.1%) |
| 2500-3999 | 63 | 23 | 40 | **36.5%** | 36 (57.1%) | 10 (15.9%) |
| >=4000 | 17 | 1 | 16 | **5.9%** | 16 (94.1%) | 3 (17.6%) |

## 3. Theo tỷ lệ nén (compress)
| Mức nén | Tổng | Đạt | Trượt | Tỷ lệ Đạt | Trượt ROUGE | Trượt G-Eval |
|---|---:|---:|---:|---:|---:|---:|
| 20-25% | 2 | 2 | 0 | **100.0%** | 0 (0.0%) | 0 (0.0%) |
| 25-30% | 19 | 16 | 3 | **84.2%** | 3 (15.8%) | 2 (10.5%) |
| 30-35% | 121 | 97 | 24 | **80.2%** | 14 (11.6%) | 13 (10.7%) |
| 35-40% | 467 | 358 | 109 | **76.7%** | 69 (14.8%) | 46 (9.8%) |
| 40-45% | 255 | 172 | 83 | **67.5%** | 64 (25.1%) | 27 (10.6%) |
| >=45% | 43 | 33 | 10 | **76.7%** | 9 (20.9%) | 2 (4.7%) |

## 4. Theo số từ trích chọn (extract_words)
| Số từ trích chọn | Tổng | Đạt | Trượt | Tỷ lệ Đạt | Trượt ROUGE | Trượt G-Eval |
|---|---:|---:|---:|---:|---:|---:|
| <250 từ | 18 | 15 | 3 | **83.3%** | 1 (5.6%) | 2 (11.1%) |
| 250-349 từ | 36 | 32 | 4 | **88.9%** | 1 (2.8%) | 3 (8.3%) |
| 350-419 từ | 155 | 141 | 14 | **91.0%** | 5 (3.2%) | 10 (6.5%) |
| 420-499 từ | 227 | 194 | 33 | **85.5%** | 16 (7.0%) | 16 (7.0%) |
| 500-699 từ | 254 | 192 | 62 | **75.6%** | 38 (15.0%) | 30 (11.8%) |
| >=700 từ | 217 | 104 | 113 | **47.9%** | 98 (45.2%) | 29 (13.4%) |

## 5. Theo tỷ lệ B/T (abstract/extract)
| Tỷ lệ B/T | Tổng | Đạt | Trượt | Tỷ lệ Đạt | Trượt ROUGE | Trượt G-Eval |
|---|---:|---:|---:|---:|---:|---:|
| <45% | 34 | 20 | 14 | **58.8%** | 13 (38.2%) | 1 (2.9%) |
| 45-55% | 93 | 60 | 33 | **64.5%** | 25 (26.9%) | 9 (9.7%) |
| 55-62% | 417 | 315 | 102 | **75.5%** | 62 (14.9%) | 49 (11.8%) |
| 62-70% | 363 | 283 | 80 | **78.0%** | 59 (16.2%) | 31 (8.5%) |

## 6. Theo mật độ cụm phê phán ngoài bản gốc
| Cụm phê phán thêm | Tổng | Đạt | Trượt | Tỷ lệ Đạt | Trượt ROUGE | Trượt G-Eval |
|---|---:|---:|---:|---:|---:|---:|
| 0 cụm | 766 | 620 | 146 | **80.9%** | 127 (16.6%) | 26 (3.4%) |
| 1-2 cụm | 14 | 10 | 4 | **71.4%** | 3 (21.4%) | 2 (14.3%) |
| >=3 cụm hoặc tiêu đề | 127 | 48 | 79 | **37.8%** | 29 (22.8%) | 62 (48.8%) |

## 7. Theo trạng thái gợi ý ai_extract
| Gợi ý AI | Tổng | Đạt | Trượt | Tỷ lệ Đạt | Trượt ROUGE | Trượt G-Eval |
|---|---:|---:|---:|---:|---:|---:|
| Không có ai_extract chuẩn | 445 | 310 | 135 | **69.7%** | 97 (21.8%) | 50 (11.2%) |
| Có ai_extract chuẩn | 462 | 368 | 94 | **79.7%** | 62 (13.4%) | 40 (8.7%) |

## 8. Theo từng ngày nộp bài
| Thư mục ngày | Tổng | Đạt | Trượt | Tỷ lệ Đạt | Trượt ROUGE | Trượt G-Eval |
|---|---:|---:|---:|---:|---:|---:|
| 2026-11-19 | 34 | 29 | 5 | **85.3%** | 5 (14.7%) | 0 (0.0%) |
| 2026-11-20 | 47 | 38 | 9 | **80.8%** | 7 (14.9%) | 2 (4.3%) |
| 2026-11-21 | 73 | 67 | 6 | **91.8%** | 4 (5.5%) | 2 (2.7%) |
| 2026-11-22 | 98 | 65 | 33 | **66.3%** | 27 (27.6%) | 7 (7.1%) |
| 2026-11-23 | 75 | 56 | 19 | **74.7%** | 16 (21.3%) | 3 (4.0%) |
| 2026-11-25 | 95 | 72 | 23 | **75.8%** | 19 (20.0%) | 5 (5.3%) |
| 2026-11-26 | 112 | 81 | 31 | **72.3%** | 17 (15.2%) | 22 (19.6%) |
| 2026-11-27 | 115 | 84 | 31 | **73.0%** | 17 (14.8%) | 17 (14.8%) |
| 2026-11-28 | 144 | 101 | 43 | **70.1%** | 29 (20.1%) | 19 (13.2%) |
| 2026-12-01 | 114 | 85 | 29 | **74.6%** | 18 (15.8%) | 13 (11.4%) |

## 9. Top đặc trưng phân tách mạnh nhất cho lỗi ROUGE-2
| Đặc trưng | AUC (Fail > OK) | Độ mạnh | Chiều lệch | Trung vị Trượt | Trung vị Đạt (p25–p75) |
|---|---:|---:|---|---:|---:|
| `extract_words` | 0.810 | 0.620 | Trượt CAO hơn | 774.0 | 484.5 (414.0–609.0) |
| `total_words` | 0.781 | 0.563 | Trượt CAO hơn | 1986.0 | 1236.0 (1082.0–1582.0) |
| `r2_est_current` | 0.320 | 0.360 | Trượt THẤP hơn | 46.69 | 55.425 (47.28–65.47) |
| `r2_vs_ai_extract` | 0.359 | 0.282 | Trượt THẤP hơn | 51.45 | 59.97 (48.73–72.2) |
| `r2_submodular` | 0.372 | 0.255 | Trượt THẤP hơn | 40.26 | 45.185 (39.04–52.02) |
| `r2_global` | 0.405 | 0.191 | Trượt THẤP hơn | 40.73 | 44.695 (37.28–52.63) |
| `compress` | 0.593 | 0.185 | Trượt CAO hơn | 0.3927 | 0.3821 (0.3574–0.4077) |
| `r2_vs_ai_precision` | 0.411 | 0.179 | Trượt THẤP hơn | 56.51 | 68.325 (51.51–86.4) |
| `ai_extract_compress` | 0.427 | 0.147 | Trượt THẤP hơn | 0.3487 | 0.4249 (0.3021–0.5916) |
| `r2_vs_ai_extract_raw` | 0.427 | 0.145 | Trượt THẤP hơn | 56.23 | 59.725 (51.2–70.19) |
| `has_sane_ai_extract` | 0.428 | 0.145 | Trượt THẤP hơn | 0.0 | 1.0 (0.0–1.0) |
| `matched_unit_ratio` | 0.549 | 0.098 | Trượt CAO hơn | 0.3663 | 0.3504 (0.3077–0.3962) |

## 10. Top đặc trưng phân tách mạnh nhất cho lỗi G-Eval
| Đặc trưng | AUC (Fail > OK) | Độ mạnh | Chiều lệch | Trung vị Trượt | Trung vị Đạt (p25–p75) |
|---|---:|---:|---|---:|---:|
| `critical_added` | 0.815 | 0.629 | Trượt CAO hơn | 7.0 | 0.0 (0.0–0.0) |
| `third_person_markers` | 0.792 | 0.583 | Trượt CAO hơn | 8.0 | 1.0 (0.0–4.0) |
| `uni_src_cov` | 0.214 | 0.572 | Trượt THẤP hơn | 0.9178 | 0.9804 (0.9558–0.9908) |
| `novel_word_ratio` | 0.786 | 0.572 | Trượt CAO hơn | 0.0822 | 0.0196 (0.0092–0.0442) |
| `quote_pair_count` | 0.777 | 0.553 | Trượt CAO hơn | 7.0 | 0.0 (0.0–2.0) |
| `avg_sent_words` | 0.770 | 0.541 | Trượt CAO hơn | 45.26 | 33.0 (27.23–39.67) |
| `bart_est_current` | 0.232 | 0.536 | Trượt THẤP hơn | -1.21 | -1.0 (-1.13–-0.92) |
| `uni_ext_cov` | 0.235 | 0.530 | Trượt THẤP hơn | 0.8664 | 0.9459 (0.8962–0.9726) |
| `bi_src_cov` | 0.243 | 0.514 | Trượt THẤP hơn | 0.5845 | 0.7017 (0.625–0.7578) |
| `novel_bigram_ratio` | 0.757 | 0.514 | Trượt CAO hơn | 0.4155 | 0.2983 (0.2422–0.375) |
| `local_warning_count` | 0.733 | 0.466 | Trượt CAO hơn | 2.0 | 1.0 (1.0–1.0) |
| `bi_ext_cov` | 0.269 | 0.462 | Trượt THẤP hơn | 0.5481 | 0.6678 (0.569–0.7352) |

## 11. Tương quan Spearman với điểm `rouge` thật (trên tập bài trượt)
| Đặc trưng | Số mẫu | Spearman ρ |
|---|---:|---:|
| `extract_words` | 229 | **-0.572** |
| `total_words` | 229 | **-0.526** |
| `r2_est_current` | 229 | **+0.275** |
| `r2_submodular` | 229 | **+0.262** |
| `r2_vs_ai_recall` | 229 | **-0.230** |
| `r2_global` | 229 | **+0.200** |
| `compress` | 229 | **-0.162** |
| `r2_vs_ai_precision` | 229 | **+0.153** |
| `lead3_selected_ratio` | 229 | **+0.143** |
| `r2_vs_ai_extract` | 94 | **+0.137** |
| `matched_unit_ratio` | 229 | **-0.067** |
| `excerpt_unit_ratio` | 229 | **+0.046** |

## 12. Backtest bộ kiểm tra cơ học hiện hành (sau BUG-151..154)
| Nhóm bài | Tổng | Bắt được bằng ERROR | Tỷ lệ bắt ERROR | Top mã lỗi / cảnh báo |
|---|---:|---:|---:|---|
| Đạt thật (False Positive check) | 678 | 37 | 5.5% | ERR: `geval_low`:24, `improper_abbreviation`:21, `rouge2_low`:13, `foreign_script`:2 | WARN: `compress_edge`:489, `excessive_critical_framing`:48, `missing_section_heading`:38, `missing_excerpt_period`:27 |
| Tất cả Không đạt | 229 | 13 | 5.7% | ERR: `rouge2_low`:10, `geval_low`:3, `improper_abbreviation`:2, `foreign_word`:1 | WARN: `compress_edge`:207, `excessive_critical_framing`:79, `suspicious_file`:29, `missing_section_heading`:20 |
| Trượt ROUGE-2 | 159 | 10 | 6.3% | ERR: `rouge2_low`:8, `geval_low`:2, `foreign_word`:1, `improper_abbreviation`:1 | WARN: `compress_edge`:151, `excessive_critical_framing`:29, `suspicious_file`:27, `missing_section_heading`:17 |
| Trượt G-Eval | 90 | 6 | 6.7% | ERR: `rouge2_low`:5, `geval_low`:1, `improper_abbreviation`:1 | WARN: `compress_edge`:75, `excessive_critical_framing`:62, `suspicious_file`:5, `missing_excerpt_period`:4 |

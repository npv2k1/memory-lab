# Benchmark LongMemEval-S và LoCoMo

Đo **truy xuất** (không gọi LLM) của memory-lab trên hai bộ benchmark memory hội thoại dài, điểm tách theo loại câu hỏi. Mỗi hội thoại được nạp vào một `FileStore` tạm riêng rồi xoá khi xong, nên không đụng memory thật và chạy lại cho kết quả giống nhau.

## Dữ liệu (không kèm trong repo)

- **LoCoMo:** `data/locomo10.json` trong github.com/snap-research/locomo (10 hội thoại, 1.986 câu hỏi).
- **LongMemEval-S:** `longmemeval_s_cleaned.json` trong dataset Hugging Face `xiaowu0162/longmemeval-cleaned` (500 câu hỏi, mỗi câu một haystack ~50 session).

## Chạy

```bash
uv run python -m memory_lab.experiments.longmem --dataset locomo --path data/locomo10.json --out locomo.json
uv run python -m memory_lab.experiments.longmem --dataset longmemeval --path data/longmemeval_s_cleaned.json \
  --strategy hybrid --embedding settings --limit 50 --out lme-hybrid.json
```

- `--strategy`: `zero_token` (mặc định), `graph`, `vector`, `hybrid`.
- `--embedding hashing` (mặc định): embedder băm từ, chạy offline, chỉ để thử nhanh; `settings` dùng `EMBEDDING_BASE_URL/EMBEDDING_MODEL/EMBEDDING_API_KEY` như app.
- `--limit` giới hạn số hội thoại, `--questions` giới hạn tổng số câu hỏi.

## Cách nạp và chấm

- Mỗi lượt (turn) là một memory: `session_id` = id session, `timestamp` = ngày của session (+1 giây mỗi lượt để giữ thứ tự), `metadata.bench_turn_id` = id lượt.
- LoCoMo: id lượt là `dia_id` (`D1:3`), session là `D1`; ảnh được thêm caption `[shared image: ...]`. Loại câu hỏi: 1 multi_hop, 2 temporal, 3 open_domain, 4 single_hop, 5 adversarial.
- LongMemEval: session theo `haystack_session_ids`, lượt bằng chứng là lượt có `has_answer`.
- Câu hỏi abstention (LongMemEval `*_abs`, LoCoMo category 5) không có bằng chứng để tìm nên bị bỏ khỏi điểm truy xuất, chỉ đếm số lượng.
- Chỉ số với mỗi k: `session_recall_any@k`, `session_recall_all@k`, `turn_recall@k` (tỉ lệ lượt bằng chứng tìm thấy), `turn_recall_all@k`, `turn_ndcg@k`. Kèm thời gian nạp và p50/p95 thời gian search.

QA đầy đủ (reader + judge LLM) chưa có; sẽ bật bằng cấu hình sau.

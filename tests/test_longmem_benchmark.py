import json

from memory_lab.experiments.longmem import BenchmarkConfig, load_locomo, load_longmemeval, run_benchmark
from memory_lab.experiments.longmem.__main__ import main
from memory_lab.experiments.longmem.datasets import parse_locomo_date, parse_longmemeval_date
from memory_lab.experiments.longmem.runner import format_report

LONGMEMEVAL = [
    {
        "question_id": "q1",
        "question_type": "single-session-user",
        "question": "Which database did I pick for the billing service?",
        "answer": "Postgres",
        "question_date": "2023/06/01 (Thu) 10:00",
        "haystack_session_ids": ["s_noise", "s_answer"],
        "haystack_dates": ["2023/05/01 (Mon) 09:00", "2023/05/20 (Sat) 02:21"],
        "haystack_sessions": [
            [
                {"role": "user", "content": "Can you suggest a hiking trail near Da Lat?"},
                {"role": "assistant", "content": "Try the Langbiang mountain trail."},
            ],
            [
                {"role": "user", "content": "I picked Postgres as the database for the billing service.", "has_answer": True},
                {"role": "assistant", "content": "Postgres is a solid choice for billing."},
            ],
        ],
        "answer_session_ids": ["s_answer"],
    },
    {
        "question_id": "q2_abs",
        "question_type": "single-session-user",
        "question": "What is my cat called?",
        "answer": "You never mentioned a cat.",
        "haystack_session_ids": ["s1"],
        "haystack_dates": ["2023/05/01 (Mon) 09:00"],
        "haystack_sessions": [[{"role": "user", "content": "I like green tea."}]],
        "answer_session_ids": [],
    },
]

LOCOMO = [
    {
        "sample_id": "conv-x",
        "conversation": {
            "speaker_a": "Lan",
            "speaker_b": "Minh",
            "session_1_date_time": "1:56 pm on 8 May, 2023",
            "session_1": [
                {"speaker": "Lan", "dia_id": "D1:1", "text": "I adopted a corgi named Mochi yesterday!"},
                {"speaker": "Minh", "dia_id": "D1:2", "text": "Congrats! Corgis are great."},
            ],
            "session_2_date_time": "10:00 am on 15 June, 2023",
            "session_2": [
                {"speaker": "Lan", "dia_id": "D2:1", "text": "I ran a marathon in Hanoi last weekend.",
                 "blip_caption": "a medal on a table"},
                {"speaker": "Minh", "dia_id": "D2:2", "text": "Impressive, how long did it take?"},
            ],
        },
        "qa": [
            {"question": "What is the name of Lan's dog?", "answer": "Mochi", "evidence": ["D1:1"], "category": 4},
            {"question": "Where did Lan run a marathon?", "answer": "Hanoi", "evidence": ["D2:1"], "category": 2},
            {"question": "What did Minh win?", "evidence": ["D2:1"], "category": 5, "adversarial_answer": "a medal"},
        ],
    }
]


def test_date_parsers():
    assert parse_longmemeval_date("2023/05/20 (Sat) 02:21") == "2023-05-20T02:21:00Z"
    assert parse_locomo_date("1:56 pm on 8 May, 2023") == "2023-05-08T13:56:00Z"
    assert parse_locomo_date("garbage") is None


def test_longmemeval_loader(tmp_path):
    path = tmp_path / "lme.json"
    path.write_text(json.dumps(LONGMEMEVAL))
    convs = load_longmemeval(path)
    assert len(convs) == 2
    q = convs[0].questions[0]
    assert q.evidence_session_ids == ["s_answer"] and q.evidence_turn_ids == ["s_answer:0"]
    assert convs[0].sessions[1].timestamp == "2023-05-20T02:21:00Z"
    assert convs[1].questions[0].abstention is True


def test_locomo_loader(tmp_path):
    path = tmp_path / "locomo.json"
    path.write_text(json.dumps(LOCOMO))
    (conv,) = load_locomo(path)
    assert [s.id for s in conv.sessions] == ["D1", "D2"]
    assert conv.sessions[1].turns[0].content.endswith("[shared image: a medal on a table]")
    assert [q.question_type for q in conv.questions] == ["single_hop", "temporal", "adversarial"]
    assert conv.questions[1].evidence_session_ids == ["D2"]
    assert conv.questions[2].abstention is True


def test_runner_scores_by_question_type_in_isolated_stores(tmp_path):
    lme = tmp_path / "lme.json"
    lme.write_text(json.dumps(LONGMEMEVAL))
    report = run_benchmark(load_longmemeval(lme), BenchmarkConfig(ks=[1, 5], work_dir=tmp_path))
    assert report["questions"] == 2 and report["abstention_questions_skipped"] == 1
    row = report["by_question_type"]["single-session-user"]
    assert row["count"] == 1
    assert row["session_recall_any@1"] == 1.0 and row["turn_recall@5"] == 1.0
    assert "single-session-user" in format_report(report)
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("longmem-")]  # temp stores removed

    loc = tmp_path / "locomo.json"
    loc.write_text(json.dumps(LOCOMO))
    report = run_benchmark(load_locomo(loc), BenchmarkConfig(strategy="hybrid", ks=[3], work_dir=tmp_path))
    assert set(report["by_question_type"]) == {"single_hop", "temporal"}
    assert report["overall"]["session_recall_any@3"] == 1.0


def test_cli_writes_report(tmp_path, capsys):
    path = tmp_path / "locomo.json"
    path.write_text(json.dumps(LOCOMO))
    out = tmp_path / "report.json"
    assert main(["--dataset", "locomo", "--path", str(path), "--k", "2", "--out", str(out)]) == 0
    assert json.loads(out.read_text())["dataset"] == "locomo"
    assert "| **overall** |" in capsys.readouterr().out

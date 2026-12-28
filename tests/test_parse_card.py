"""탑툰챗·티즈 카드 텍스트 파서 회귀 테스트: python -m pytest tests/ 또는 python tests/test_parse_card.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collector import parse_card  # noqa: E402

CASES = [
    # 앞쪽 수치 (~2026-12-21 표기)
    ("MULTI VOICE 23만 1.4만 여사친은 SOLO", ["MULTI", "VOICE"], [230000, 14000], "여사친은 SOLO"),
    ("640만 18만 신아영", [], [6400000, 180000], "신아영"),
    # 뒤쪽 수치 (2026-12-28~ 표기)
    ("NEW 서다온 1.1천 75", ["NEW"], [1100, 75], "서다온"),
    ("下北愛梨 意外と大胆なキャンパスの女神 117万 4.8万", [], [1170000, 48000], "下北愛梨 意外と大胆なキャンパスの女神"),
    ('EP+ Sun-yeong Ahn "Please..." 12K 1.1K', ["EP+"], [12000, 1100], 'Sun-yeong Ahn "Please..."'),
    ("救助船が到着するまで、あと93年 1.5万 2456", [], [15000, 2456], "救助船が到着するまで、あと93年"),
    # 티즈 배지
    ("댓글이벤트 4.8K+ 백다운 회사", ["댓글이벤트"], [4800], "백다운 회사"),
    ("무료대화 10.3K+ 도시라의 모험", ["무료대화"], [10300], "도시라의 모험"),
    # 수치 없음 / 해시태그 제거
    ("詳細を見る", [], [], "詳細を見る"),
    ("# 覗き見 # 従順 酒井純子", [], [], "覗き見 従順 酒井純子"),
]


def test_parse_card():
    for text, flags, nums, title in CASES:
        f, n, t = parse_card(text)
        assert f == flags and [round(x) for x in n] == nums and t == title, (text, f, n, t)


if __name__ == "__main__":
    test_parse_card()
    print("ok", len(CASES))

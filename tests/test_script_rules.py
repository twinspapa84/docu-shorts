# -*- coding: utf-8 -*-
"""대본 검증 규칙 테스트 — 벤치마킹 반영분(2026-12-04).

실행:  python -m unittest discover -s tests -v
네트워크 없이 돈다(원문 대조용 문장을 테스트 안에 둔다).
"""

import json
import os
import sys
import unittest
from unittest import mock

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import main  # noqa: E402
import topic_finder  # noqa: E402

WIKI = (
    "The Phantom of Heilbronn was a presumed female serial killer whose existence was "
    "inferred from DNA evidence found at crime scenes across Austria, France and Germany "
    "from 1993 to 2009. The six murders among these included that of police officer "
    "Michèle Kiesewetter in Heilbronn, Germany, on 25 April 2007. "
    "The only connection between the crimes was DNA belonging to the same unidentified "
    "woman, which was recovered from 40 crime scenes. In March 2009, investigators "
    "concluded that the supposed serial killer did not exist, and the DNA belonged to a "
    "woman who worked at a factory that made the cotton swabs used for collecting DNA samples. "
    "The existence of the Phantom had been doubted earlier, but in March 2009, the case took "
    "a new turn when, while trying to identify a corpse, investigators found the Phantom's "
    "female DNA in fingerprints on a male asylum seeker's application. They subsequently "
    "came to the conclusion that there was no mysterious criminal and the laboratory results "
    "were due to contamination of the cotton swabs used for DNA probing. The cotton swabs "
    "used by many state police departments were found to have been contaminated before "
    "shipping. It was found that the contaminated swabs all came from the same factory, "
    "which employed several Eastern European women who fit the type the DNA was assumed to match."
)

SAMPLE_PATH = os.path.join(BASE_DIR, "samples", "phantom_of_heilbronn.json")


def _c(narration, quote="DNA belonging to the same unidentified woman"):
    return {"narration": narration, "image_prompt": "empty room, no people",
            "source_quote": quote}


def _script(cut6, pinned="40개 현장을 이어 준 게 면봉이었다는 거, 솔직히 소름 아닌가요?"):
    return {
        "title": "40개 현장의 유전자, 주인은 한 번도 현장에 없었다",
        "cuts": [
            _c("40개 현장에 같은 여자의 유전자가 남아 있었다."),
            _c("1993년부터 2009년까지 독일과 오스트리아, 프랑스에서 살인과 절도가 이어졌다. "
               "그 현장마다 같은 여자의 유전자가 찍혀 있었다."),
            _c("2007년 4월 25일, 하일브론에서 경찰관 미셸 키제베터가 총에 맞아 숨졌다. "
               "그 사건 현장에서도 같은 유전자가 나왔다."),
            _c("그런데 2009년 3월, 남성 망명 신청서 지문에서도 그 여자의 유전자가 나왔다. "
               "서류를 낸 사람은 남자였다."),
            _c("수사팀은 그제서야 결론을 바꿨다. 그런 여자는 없었고, 유전자는 면봉을 만든 공장 직원의 것이었다."),
            _c(cut6),
        ],
        "pinned_comment": pinned,
    }


class ScriptRulesTest(unittest.TestCase):
    def test_sample_script_passes(self):
        with open(SAMPLE_PATH, encoding="utf-8") as handle:
            raw = json.load(handle)
        script = main._normalize_script(raw)
        self.assertEqual(main._issues(script, WIKI), [])

    def test_vote_ending_is_rejected(self):
        script = _script("사건은 2009년에 끝났지만 범인은 없었다. 1이면 우연, 2면 조작, 댓글로 남겨 주세요.")
        problems = main.validate(script, WIKI)
        self.assertTrue(any("투표" in p for p in problems), problems)

    def test_subscribe_request_is_rejected(self):
        script = _script("사건은 2009년에 끝났다. 40개 현장을 이어 준 것은 면봉이었다. 구독과 좋아요 부탁드립니다.")
        problems = main.validate(script, WIKI)
        self.assertTrue(any("투표" in p or "요청" in p for p in problems), problems)

    def test_reframing_ending_passes(self):
        script = _script("사건은 2009년에 끝났지만 범인은 끝까지 없었다. 40개 현장을 이어 준 것은 범인이 아니라 면봉이었다.")
        self.assertEqual(main.validate(script, WIKI), [])

    def test_pinned_comment_must_be_a_question(self):
        script = _script("사건은 2009년에 끝났지만 범인은 끝까지 없었다. 40개 현장을 이어 준 것은 범인이 아니라 면봉이었다.",
                         pinned="1이면 우연, 2면 조작, 댓글로 남겨 주세요.")
        problems = main.validate(script, WIKI)
        self.assertTrue(any("고정댓글" in p for p in problems), problems)

    def test_missing_pinned_comment_is_reported(self):
        script = _script("사건은 2009년에 끝났지만 범인은 끝까지 없었다. 40개 현장을 이어 준 것은 범인이 아니라 면봉이었다.",
                         pinned="")
        self.assertTrue(any("고정댓글" in p for p in main.validate(script, WIKI)))

    def test_quote_must_exist_in_source(self):
        script = _script("사건은 2009년에 끝났지만 범인은 끝까지 없었다. 40개 현장을 이어 준 것은 범인이 아니라 면봉이었다.")
        script["cuts"][2]["source_quote"] = "the killer confessed in court and was sentenced to life"
        self.assertTrue(any("source_quote" in p for p in main.validate(script, WIKI)))


class LatinAllowListTest(unittest.TestCase):
    """한국어에서 쓰는 약어(DNA·CCTV 등)는 영문 누출이 아니다 (2026-12-04 수정)."""

    ENDING = "사건은 2009년에 끝났지만 범인은 끝까지 없었다. 40개 현장을 이어 준 것은 범인이 아니라 면봉이었다."

    def _english_issues(self, script):
        return [msg for _, msg in main._issues(script, None) if "영문" in msg]

    def test_dna_is_not_an_english_leak(self):
        script = _script(self.ENDING)
        script["cuts"][0]["narration"] = "남성 지문에서 여성 DNA가 나왔다."
        script["cuts"][2]["narration"] = (
            "2007년 4월 25일, 하일브론에서 경찰관이 총에 맞았다. 그 현장의 DNA도 같은 여자 것이었다."
        )
        self.assertEqual(self._english_issues(script), [])

    def test_common_abbreviations_are_allowed(self):
        script = _script(self.ENDING)
        script["cuts"][4]["narration"] = (
            "수사팀은 CCTV와 GPS 기록, AI 분석까지 동원했다. 그런데 남은 건 면봉 하나였다."
        )
        self.assertEqual(self._english_issues(script), [])

    def test_real_english_words_are_still_rejected(self):
        script = _script(self.ENDING)
        script["cuts"][1]["narration"] += " contemporaries"
        self.assertTrue(self._english_issues(script))

    def test_abbreviation_glued_to_english_is_still_rejected(self):
        script = _script(self.ENDING)
        script["cuts"][1]["narration"] += " AIDS"
        self.assertTrue(self._english_issues(script))


class TotalRepairTargetsTest(unittest.TestCase):
    """총량만 어긋날 때 고른 컷 전부에 힌트가 들어가야 한다 (KeyError: 3 수정)."""

    def test_total_only_problem_fills_hint_for_every_target(self):
        cuts = [{"narration": "가" * n, "image_prompt": "empty room"}
                for n in (16, 40, 40, 40, 40, 42)]
        calls = {}

        def fake_issues(script, wiki_text=None):
            return [(None, "전체 216자(공백 제외 245~305자 목표)")]

        def fake_repair(client, script, idx, problems, topic, wiki_text):
            calls[idx] = list(problems)
            return True

        with mock.patch.object(main, "_issues", side_effect=fake_issues), \
                mock.patch.object(main, "_get_client", return_value=None), \
                mock.patch.object(main, "_extract_facts", return_value=[]), \
                mock.patch.object(main, "_chat_json", return_value={
                    "title": "제목",
                    "cuts": [dict(c) for c in cuts],
                    "pinned_comment": "이 사건 어떻게 보세요?",
                }), \
                mock.patch.object(main, "_repair_cut", side_effect=fake_repair):
            with self.assertRaises(main.ScriptValidationError):
                main.generate_docu_script("t", "", wiki_text="")

        self.assertEqual(sorted(calls), [1, 2], calls)
        self.assertTrue(all(hint for hint in calls.values()))


class TopicFinderTest(unittest.TestCase):
    def test_twist_score_prefers_resolved_case(self):
        resolved = ("The Phantom of Heilbronn was a presumed serial killer. In March 2009, "
                    "investigators concluded that the supposed serial killer did not exist, "
                    "and the DNA belonged to a woman who worked at a swab factory.")
        unsolved = ("John Doe disappeared in 1998. His car was found near the river. "
                    "The case remains unsolved.")
        self.assertGreater(topic_finder._twist_score(resolved), 0.4)
        self.assertEqual(topic_finder._twist_score(unsolved), 0.0)

    def test_works_and_concepts_are_filtered(self):
        self.assertTrue(topic_finder._wiki_meta("Last Breath (2025 film)"))
        self.assertTrue(topic_finder._wiki_meta("Dead Sea (film)"))
        self.assertFalse(topic_finder._wiki_meta("Phantom of Heilbronn"))
        self.assertIn("exoneration", topic_finder.WIKI_CONCEPT_TITLES)

    def test_offline_pick_still_works(self):
        info = topic_finder.pick_topic(allow_network=False, use_history=False)
        self.assertTrue(info.get("source_url"))
        self.assertIn(info.get("source"), {"backup", "backup_recycled"})


if __name__ == "__main__":
    unittest.main()

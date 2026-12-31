import re
import unittest

import chunk_review as cr
import post_comment as pc


SAMPLE_DIFF = """diff --git a/package-lock.json b/package-lock.json
index 111..222 100644
--- a/package-lock.json
+++ b/package-lock.json
@@ -1,2 +1,2 @@
-old
+new
diff --git a/README.md b/README.md
index 111..222 100644
--- a/README.md
+++ b/README.md
@@ -1,1 +1,1 @@
+hello
diff --git a/src/service.py b/src/service.py
index 111..222 100644
--- a/src/service.py
+++ b/src/service.py
@@ -1,2 +1,3 @@
 def run(items):
+    return items[0]
diff --git a/src/auth.ts b/src/auth.ts
index 111..222 100644
--- a/src/auth.ts
+++ b/src/auth.ts
@@ -1,2 +1,3 @@
 export function verify(token: string) {
+  return token.length > 0;
 }
"""


class ChunkReviewTests(unittest.TestCase):
    def test_filters_lockfiles_and_docs_and_keeps_code(self):
        chunks, reviewed, skipped, capped, truncated = cr.split_and_chunk(SAMPLE_DIFF)
        self.assertEqual(reviewed, ["src/service.py", "src/auth.ts"])
        self.assertEqual(skipped, ["package-lock.json", "README.md"])
        self.assertEqual(capped, [])
        self.assertEqual(truncated, [])
        self.assertEqual(len(chunks), 1)

    def test_respects_max_chunks_and_reports_capped_files(self):
        chunks, reviewed, skipped, capped, _ = cr.split_and_chunk(
            SAMPLE_DIFF, max_lines=1, max_chunks=1
        )
        self.assertEqual(len(chunks), 1)
        self.assertEqual(reviewed, ["src/service.py"])
        self.assertEqual(capped, ["src/auth.ts"])

    def test_include_and_extra_exclude_regex(self):
        _, reviewed, skipped, _, _ = cr.split_and_chunk(
            SAMPLE_DIFF,
            include_re=re.compile(r"^src/"),
            extra_exclude_re=re.compile(r"auth\.ts$"),
        )
        self.assertEqual(reviewed, ["src/service.py"])
        self.assertIn("src/auth.ts", skipped)

    def test_handles_quoted_and_spaced_paths_and_records_truncation(self):
        big_line = "+" + ("x" * 30000) + "\n"
        diff = (
            'diff --git "a/src/my file.py" "b/src/my file.py"\n'
            '--- "a/src/my file.py"\n'
            '+++ "b/src/my file.py"\n'
            "@@ -1,1 +1,2 @@\n"
            + big_line * 2
            + 'diff --git a/src/old name.py "b/src/new\\344\\270\\255.py"\n'
            + '--- a/src/old name.py\n'
            + '+++ "b/src/new\\344\\270\\255.py"\n'
            + "@@ -1 +1 @@\n+x = 1\n"
        )
        chunks, candidates, skipped, capped, truncated = cr.split_and_chunk(diff, max_lines=200)
        self.assertEqual(candidates, ["src/my file.py", "src/new中.py"])
        self.assertEqual(truncated, ["src/my file.py"])
        self.assertIn("[diff truncated]", chunks[0][0][1])

    def test_sanitize_strictly_requires_section_mark_and_blocks_cot(self):
        text, ok = cr.sanitize_response(
            "<thinking >internal reasoning</thinking >\n===最终结论===\n可以合并 — 未发现实质问题"
        )
        self.assertTrue(ok)
        self.assertEqual(text, "可以合并 — 未发现实质问题")

        # Rejects missing standalone SECTION_MARK, length truncation, dangling bullets, or inline draft markers
        for bad in (
            "So I'm given block 1's preliminary findings and I need to analyze them...",
            "<thinking >内部思考过程</thinking >让我先分析一下这个 diff",
            "可以合并 — 未发现实质问题",  # missing SECTION_MARK
            "先草拟一下 ===最终结论=== 可以合并",  # inline marker inside prose, not standalone line
            "===最终结论===\n- [重要]",  # dangling truncated severity bullet
            "===最终结论===\nLet me check the diff carefully first",
            "<think>unclosed reasoning without conclusion",
        ):
            cleaned, is_ok = cr.sanitize_response(bad)
            self.assertFalse(is_ok, f"should reject: {bad!r}")
            self.assertEqual(cleaned, "")

        # Rejects finish_reason=length even when text looks partially valid
        cleaned_len, ok_len = cr.sanitize_response(
            "===最终结论===\n需要作者确认\n- [重要] a.py:1 — 截断了一半",
            finish_reason="length",
        )
        self.assertFalse(ok_len)
        self.assertEqual(cleaned_len, "")

    def test_render_report_never_claims_reviewed_when_chunks_fail(self):
        all_failed = cr.render_report(
            model="test-model",
            sha="abcdef1",
            parts=[(0, ["a.py", "b.py"], "filtered", "（空正文）")],
            merged_final=None,
            skipped=[],
            capped=[],
            truncated=[],
            max_chunks=6,
        )
        self.assertIn("AI 审查未完成", all_failed)
        self.assertIn("0/1 块成功", all_failed)
        self.assertNotIn("已审 2 个代码文件", all_failed)
        self.assertIn("`a.py`", all_failed)

        partial = cr.render_report(
            model="test-model",
            sha="abcdef1",
            parts=[
                (0, ["a.py"], "ok", "可以合并 — 本块未发现问题"),
                (1, ["b.py"], "error", "（模型调用失败：TimeoutError）"),
            ],
            merged_final=None,
            skipped=["README.md"],
            capped=[],
            truncated=["a.py"],
            max_chunks=6,
        )
        self.assertIn("部分完成", partial)
        self.assertIn("已审 1/2 个代码文件", partial)
        self.assertIn("未完成审查", partial)
        self.assertNotIn("✅", partial)
        self.assertIn("`b.py`", partial)
        self.assertIn("截断 1 个超大文件", partial)

    def test_render_report_all_clean_is_compact(self):
        names1 = [f"src/very/long/path/file_{i}.js" for i in range(22)]
        report = cr.render_report(
            model="grok-4.7",
            sha="d898392",
            parts=[
                (0, names1, "ok", "可以合并 — 本块未发现问题。"),
                (1, ["b.py", "c.py"], "ok", "可以合并 — 本块未发现问题"),
            ],
            merged_final=None,
            skipped=["a.lock"] * 5,
            capped=[],
            truncated=[],
            max_chunks=6,
        )
        self.assertIn("### ✅ AI 审查：可以合并 — 未发现问题", report)
        self.assertIn("已审 24 个代码文件（2 块）", report)
        self.assertNotIn("汇总合并阶段", report)
        self.assertNotIn("汇总步骤未成功", report)
        # 文件名只出现在折叠区里，不进标题
        for line in report.splitlines():
            if line.startswith("#"):
                self.assertNotIn("file_0", line)
        self.assertIn("<details><summary>审查范围（24 个文件）</summary>", report)
        self.assertIn("**块 1（22 个文件）**", report)

    def test_render_report_findings_merge_failed_lists_only_findings(self):
        report = cr.render_report(
            model="m",
            sha="abc1234",
            parts=[
                (0, ["a.py"], "ok", "需要作者确认\n- [重要] a.py:f — 未判空 — 崩溃 — 加判空"),
                (1, ["b.py"], "ok", "有阻塞问题\n- [阻塞] b.py:g — 金额单位错 — 多发钱 — 改单位"),
                (2, ["c.py"], "ok", "可以合并 — 本块未发现问题"),
            ],
            merged_final=("filtered", "（空）"),
            skipped=[],
            capped=[],
            truncated=[],
            max_chunks=6,
        )
        self.assertIn("### 🔴 AI 审查：有阻塞问题", report)
        self.assertIn("汇总步骤未成功", report)
        self.assertIn("- [阻塞] b.py:g", report)
        self.assertIn("- [重要] a.py:f", report)
        self.assertNotIn("本块未发现问题", report)

    def test_body_has_findings(self):
        self.assertFalse(cr.body_has_findings("可以合并 — 本块未发现问题"))
        self.assertTrue(cr.body_has_findings("需要作者确认\n- [小问题] x.py:1 — a — b — c"))

    def test_find_sticky_comment_requires_bot_author_and_prefix(self):
        comments = [
            {"id": 10, "user": {"login": "alice"}, "body": f"quoting {pc.MARKER}"},
            {"id": 11, "user": {"login": "alice"}, "body": f"{pc.MARKER}\nfake"},
            {"id": 12, "body": f"{pc.MARKER}\nmissing user"},
            {"id": 13, "user": {"login": ""}, "body": f"{pc.MARKER}\nempty login"},
            {"id": 42, "user": {"login": "github-actions[bot]"}, "body": f"{pc.MARKER}\n**AI 审查**"},
        ]
        self.assertEqual(pc.find_sticky_comment_id(comments), 42)
        self.assertIsNone(pc.find_sticky_comment_id(comments[:4]))


if __name__ == "__main__":
    unittest.main()

"""核心逻辑单元测试（不依赖真实页面）。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from elsCourseTool.learner import (
    CourseState,
    course_is_expired,
    is_picture_item_name,
    parse_course_state,
    parse_viewing_name,
)
from elsCourseTool.auth import infer_login_state
from elsCourseTool.links import (
    Target,
    api_host_for,
    course_url_from_column,
    parse_targets,
)
from elsCourseTool.progress import ProgressStore
from elsCourseTool.config import Config

BASE = "https://elearningbluefe.e-chinalife.com"


class TestParseCourseState(unittest.TestCase):
    def test_full_state(self):
        text = "学习状态 未完成 已学习时长 0.0 分钟，应学习时长 10 分钟 已学习内容0.0%，应学习内容100.0%"
        s = parse_course_state(text)
        self.assertIsNotNone(s)
        self.assertAlmostEqual(s.learned_min, 0.0)
        self.assertAlmostEqual(s.required_min, 10.0)
        self.assertAlmostEqual(s.learned_pct, 0.0)
        self.assertAlmostEqual(s.required_pct, 100.0)
        self.assertFalse(s.done)

    def test_done_state(self):
        text = "学习状态 完成 已学习时长 10.0 分钟，应学习时长 10 分钟 已学习内容100.0%，应学习内容100.0%"
        s = parse_course_state(text)
        self.assertTrue(s.done)

    def test_partial_state_returns_none(self):
        text = "乱七八糟没有关键字段"
        self.assertIsNone(parse_course_state(text))

    def test_done_tolerance(self):
        # 时长差 0.02 分钟（1.2 秒）在容差内视为完成
        s = CourseState(learned_min=9.98, required_min=10.0, learned_pct=100.0)
        self.assertTrue(s.done)

    def test_done_markers(self):
        # 课程完成后的页面文案不再有「已学习时长…分钟」，需按标志识别
        text = "学习状态 已完成 恭喜你已完成该门课程学习 100% 已学内容/总内容"
        s = parse_course_state(text)
        self.assertIsNotNone(s)
        self.assertTrue(s.done)
        # 无标志也无数值字段 → None
        self.assertIsNone(parse_course_state("某页面没有相关状态"))

    def test_time_marker_does_not_override_partial_progress(self):
        # 真实页面：进度区静态文案「学习时长已达标」出现在未完成页
        # （内容仅 50%），不能据此判定完成——数字字段优先
        text = ("学习状态 未完成 已学习时长 46.0 分钟，应学习时长 46 分钟 "
                "已学习内容50.0%，应学习内容100.0% 学习时长已达标")
        s = parse_course_state(text)
        self.assertIsNotNone(s)
        self.assertFalse(s.done)
        self.assertAlmostEqual(s.learned_pct, 50.0)

    def test_done_markers_whitespace_variants(self):
        # 完成标志的空白差异（换行/半角空格/全角空格）不应影响识别，
        # 否则完成态会被误判为「轮询时无法解析课程状态」
        for text in (
            "学习状态 已完成",          # 半角空格
            "学习状态\n已完成",         # 换行
            "学习状态　已完成",         # 全角空格
            "已学习内容 100% 学习时长已达标",
        ):
            s = parse_course_state(text)
            self.assertIsNotNone(s, text)
            self.assertTrue(s.done, text)


class TestCourseIsExpired(unittest.TestCase):
    def test_expired_no_study_button(self):
        # 页面显示「已结束」且没有学习入口按钮 → 过期
        text = "2025年诚信小视频 8分钟/8分钟 学习状态 未完成 已学习内容0.0% 已结束"
        self.assertTrue(course_is_expired(text))

    def test_ended_marker_with_study_button_not_expired(self):
        # 即便页面出现「已结束」，只要有学习入口按钮就不算过期
        text = "某活动已结束 去学习 已学习内容0.0%"
        self.assertFalse(course_is_expired(text))

    def test_study_button_without_ended_marker_not_expired(self):
        text = "去学习 已学习内容0.0% 应学习内容100.0%"
        self.assertFalse(course_is_expired(text))

    def test_continue_study_button_not_expired(self):
        text = "已结束 继续学习 已学习内容50.0%"
        self.assertFalse(course_is_expired(text))

    def test_plain_text_not_expired(self):
        self.assertFalse(course_is_expired("普通课程页面 没有相关标记"))


class TestParseTargets(unittest.TestCase):
    def test_mixed_targets(self):
        lines = [
            f"{BASE}/els/learner-studentpc-fe/columnDetail/123",
            f"{BASE}/els/learner-studentpc-fe/courseDetail/MOBILE/456",
            "# 注释行",
            "",
            f"{BASE}/els/learner-studentpc-fe/courseDetail/MOBILE/456",  # 去重
        ]
        targets = parse_targets(lines, BASE)
        self.assertEqual(len(targets), 2)
        self.assertEqual(targets[0].kind, "column")
        self.assertEqual(targets[1].kind, "course")

    def test_invalid_lines_skipped(self):
        targets = parse_targets(["not a url", "https://other-site.com/x"], BASE)
        # 非平台 URL 会被当作 course 尝试（无妨），但纯垃圾行应被忽略
        self.assertEqual(len(targets), 1)

    def test_course_url_keeps_column_domain(self):
        # 课程 URL 必须沿用专栏链接域名（greenfe），不能回落到 base_url（bluefe），
        # 否则登录会话所在域名与实际打开的课程页不一致，全部跳转登录页
        column = "https://elearninggreenfe.e-chinalife.com/els/learner-studentpc-fe/columnDetail/26385022082"
        url = course_url_from_column(column, "26636569143")
        self.assertEqual(
            url,
            "https://elearninggreenfe.e-chinalife.com/els/learner-studentpc-fe/courseDetail/MOBILE/26636569143",
        )


class TestPictureHelpers(unittest.TestCase):
    def test_is_picture_item_name(self):
        # 图片章节：菜单名以图片扩展名结尾
        for name in ("xxx.jpg", "xxx.jpeg", "xxx.png", "xxx.bmp", "xxx.gif", "ABC.JPG"):
            self.assertTrue(is_picture_item_name(name), name)
        # 非图片章节
        for name in ("xxx.mp4", "xxx.pdf", "课程视频", ""):
            self.assertFalse(is_picture_item_name(name), name)
        # 含「图片」标记（如详情页「图片：xxx.jpg」）
        self.assertTrue(is_picture_item_name("图片：课程资料"))

    def test_parse_viewing_name(self):
        # 图片查看器文案「正在观看：<章节名>」
        text = "返回并保存\n1分钟 已学完\n正在观看：\n新单投保准备 知识点速记.png\n\n下载APP"
        self.assertEqual(parse_viewing_name(text), "新单投保准备 知识点速记.png")
        # 视频是「正在播放」，不应被当作正在观看的图片
        self.assertEqual(parse_viewing_name("正在播放：demo.mp4"), "")
        self.assertEqual(parse_viewing_name("没有查看器文案"), "")


class TestApiHostFor(unittest.TestCase):
    def test_fe_to_se(self):
        # 学员端域名 elearning{env}fe → API 域名 elearning{env}se
        self.assertEqual(
            api_host_for("elearningbluefe.e-chinalife.com"),
            "elearningbluese.e-chinalife.com",
        )
        self.assertEqual(
            api_host_for("elearninggreenfe.e-chinalife.com"),
            "elearninggreense.e-chinalife.com",
        )

    def test_unknown_host_returns_none(self):
        # 不含 fe 后缀的未知域名 → None，由调用方回退
        self.assertIsNone(api_host_for("unknown.example.com"))


class TestProgressStore(unittest.TestCase):
    def test_pending_filter(self):
        cfg = Config(progress_file="test_progress.json")
        store = ProgressStore(cfg)
        # 清理旧数据
        if store.path.exists():
            store.path.unlink()
        store = ProgressStore(cfg)
        try:
            store.set_status("u1", "done")
            store.set_status("u2", "expired")
            # done 与 expired 都不再算待刷
            urls = store.pending_urls(["u1", "u2", "u3"])
            self.assertEqual(urls, ["u3"])
            store.set_status("u3", "done")
            self.assertEqual(store.pending_urls(["u1", "u2", "u3"]), [])
        finally:
            if store.path.exists():
                store.path.unlink()


class TestInferLoginState(unittest.TestCase):
    def test_login_page_text(self):
        # 登录页出现登录特征词 → 未登录
        self.assertFalse(infer_login_state("欢迎使用国寿e学 手机号登录 获取验证码 立即登录"))
        self.assertFalse(infer_login_state("扫码登录 请使用e家APP扫码"))

    def test_logged_in_text(self):
        # 学员端出现已登录特征词 → 已登录
        self.assertTrue(infer_login_state("学习中心 我的课程 学习进度 个人中心"))

    def test_no_signals_returns_false(self):
        # 无任何特征 → 保守判未登录（宁可重新登录，不可误存无效 cookie）
        self.assertFalse(infer_login_state(""))

    def test_logged_in_keyword_takes_precedence(self):
        # 已登录页面顶部可能含"退出登录"（带"登录"字样），学员端特征必须优先
        self.assertTrue(infer_login_state("退出登录 学习中心 我的课程"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

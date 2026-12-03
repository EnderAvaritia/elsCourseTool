"""多账号多实例功能单元测试（不依赖真实页面，也不写真实项目文件）。"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from elsCourseTool.accounts import (
    check_isolation,
    find_account_config,
    scaffold_account,
    validate_account_name,
)
from elsCourseTool.config import Config


class AccountTestBase(unittest.TestCase):
    """把 PROJECT_ROOT 重定向到临时目录，避免测试污染真实项目文件。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._patchers = [
            mock.patch("elsCourseTool.config.PROJECT_ROOT", self.root),
            mock.patch("elsCourseTool.accounts.PROJECT_ROOT", self.root),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        self._tmp.cleanup()


class TestScaffoldAccount(AccountTestBase):
    def test_creates_isolated_config_and_links(self):
        cfg_path, links_path = scaffold_account("alice")
        self.assertEqual(cfg_path.name, "config.alice.yaml")
        self.assertEqual(links_path.name, "links.alice.txt")
        self.assertTrue(cfg_path.exists())
        self.assertTrue(links_path.exists())

        cfg = Config.load(cfg_path)
        self.assertEqual(cfg.auth_file, "auth.alice.json")
        self.assertEqual(cfg.progress_file, "progress.alice.json")
        self.assertEqual(cfg.links_file, "links.alice.txt")
        self.assertEqual(cfg.log_dir, "logs/alice")

    def test_refuses_to_overwrite_existing_config(self):
        scaffold_account("bob")
        with self.assertRaises(FileExistsError):
            scaffold_account("bob")

    def test_does_not_clobber_existing_links_file(self):
        # 先删配置再重建时，不应覆盖已写入链接的 links.<name>.txt
        scaffold_account("carol")
        links_path = self.root / "links.carol.txt"
        links_path.write_text("https://example.com/course/1\n", encoding="utf-8")
        (self.root / "config.carol.yaml").unlink()
        scaffold_account("carol")
        self.assertEqual(
            links_path.read_text(encoding="utf-8"),
            "https://example.com/course/1\n",
        )

    def test_invalid_name_raises(self):
        for bad in ("a b", "a/b", "中文名", "a" * 33, "", ".hidden"):
            with self.assertRaises(ValueError, msg=f"name={bad!r}"):
                scaffold_account(bad)


class TestValidateAccountName(AccountTestBase):
    def test_valid_names(self):
        for good in ("alice", "user_1", "acc-2", "A1"):
            self.assertIsNone(validate_account_name(good), msg=good)

    def test_invalid_names(self):
        for bad in ("a b", "", "a/b", "中文", ".x", "a" * 33):
            self.assertIsNotNone(validate_account_name(bad), msg=bad)


class TestFindAccountConfig(AccountTestBase):
    def test_found_and_missing(self):
        scaffold_account("dave")
        self.assertIsNotNone(find_account_config("dave"))
        self.assertIsNone(find_account_config("nobody"))


class TestConfigLoadMerge(AccountTestBase):
    def test_account_config_inherits_base(self):
        (self.root / "config.yaml").write_text(
            "workers: 7\npoll_interval: 15\nheadless: false\n",
            encoding="utf-8",
        )
        cfg_path, _ = scaffold_account("eve")
        cfg = Config.load(cfg_path)
        # 未覆盖的配置项继承 config.yaml
        self.assertEqual(cfg.workers, 7)
        self.assertEqual(cfg.poll_interval, 15.0)
        self.assertFalse(cfg.headless)
        # 账号配置覆盖的文件路径生效
        self.assertEqual(cfg.auth_file, "auth.eve.json")
        self.assertEqual(cfg.log_dir, "logs/eve")

    def test_local_overrides_base_then_account(self):
        (self.root / "config.yaml").write_text("workers: 7\n", encoding="utf-8")
        (self.root / "config.local.yaml").write_text("workers: 9\n", encoding="utf-8")
        cfg_path, _ = scaffold_account("frank")
        cfg = Config.load(cfg_path)
        # config.local.yaml 覆盖 config.yaml，账号配置未涉及 workers
        self.assertEqual(cfg.workers, 9)

    def test_load_without_specified_file_uses_base(self):
        (self.root / "config.yaml").write_text("workers: 3\n", encoding="utf-8")
        cfg = Config.load()
        self.assertEqual(cfg.workers, 3)


class TestCheckIsolation(AccountTestBase):
    def test_isolated_account_has_no_conflicts(self):
        cfg_path, _ = scaffold_account("grace")
        cfg = Config.load(cfg_path)
        self.assertEqual(check_isolation(cfg, "grace"), [])

    def test_default_config_conflicts_on_all_fields(self):
        self.assertEqual(
            check_isolation(Config(), "x"),
            ["auth_file", "progress_file", "links_file", "log_dir"],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)

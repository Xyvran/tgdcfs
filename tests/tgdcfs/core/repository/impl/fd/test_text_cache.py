import os
import stat

from tgdcfs.core.repository.impl.fd.text_cache import FDTextCache, cache_file_name


class TestFDTextCache:
    def test_a_text_survives_a_reopen(self, tmp_path):
        path = str(tmp_path / "fd.sqlite")
        cache = FDTextCache(path)
        cache.put("tg:1", 42, '{"a": 1}')
        cache.close()

        assert FDTextCache(path).get("tg:1", 42) == '{"a": 1}'

    def test_keys_are_per_store(self, tmp_path):
        cache = FDTextCache(str(tmp_path / "fd.sqlite"))
        cache.put("tg:1", 42, "one")
        cache.put("tg:2", 42, "two")

        assert cache.get("tg:1", 42) == "one"
        assert cache.get("tg:2", 42) == "two"
        assert cache.get("tg:1", 43) is None

    def test_a_changed_text_replaces_the_old_one(self, tmp_path):
        cache = FDTextCache(str(tmp_path / "fd.sqlite"))
        cache.put("tg:1", 42, "old")
        cache.put("tg:1", 42, "new")

        assert cache.get("tg:1", 42) == "new"

    def test_empty_texts_are_not_kept(self, tmp_path):
        cache = FDTextCache(str(tmp_path / "fd.sqlite"))
        cache.put("tg:1", 42, "")

        assert cache.get("tg:1", 42) is None

    def test_the_file_is_private(self, tmp_path):
        path = str(tmp_path / "fd.sqlite")
        FDTextCache(path)

        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    def test_a_damaged_file_is_replaced(self, tmp_path):
        path = str(tmp_path / "fd.sqlite")
        with open(path, "wb") as f:
            f.write(b"this is not a database" * 100)

        cache = FDTextCache(path)
        cache.put("tg:1", 1, "text")

        assert cache.get("tg:1", 1) == "text"

    def test_a_closed_cache_reads_nothing(self, tmp_path):
        cache = FDTextCache(str(tmp_path / "fd.sqlite"))
        cache.put("tg:1", 1, "text")
        cache.close()

        assert cache.get("tg:1", 1) is None
        cache.put("tg:1", 2, "ignored")

    def test_file_names_are_safe(self):
        assert cache_file_name("tg:-100123") == "fd-texts-tg--100123.sqlite"

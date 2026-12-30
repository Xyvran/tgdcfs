import pytest

from tgdcfs.config import FilesystemConfig, MetadataConfig, MetadataType

GH = {"repo": "me/meta", "commit": "main", "access_token": "t"}
GL = {"project": "me/meta", "branch": "main", "access_token": "t"}


def long_form(**extra) -> dict:
    data = {
        "name": "media",
        "backends": {
            "pin": {"type": "pinned_message"},
            "gh": {"type": "github_repo", "github_repo": GH},
            "gl": {"type": "gitlab_repo", "gitlab_repo": GL},
        },
    }
    data.update(extra)
    return data


class TestShortForm:
    def test_pinned_by_default(self):
        cfg = MetadataConfig.from_dict({"name": "fs"})

        assert cfg.type == MetadataType.PINNED_MESSAGE
        assert not cfg.replicated
        assert [r.path for r in cfg.routes] == ["/"]

    def test_github(self):
        cfg = MetadataConfig.from_dict({"type": "github_repo", "github_repo": GH})

        assert cfg.type == MetadataType.GITHUB_REPO
        assert cfg.github_repo is not None and cfg.github_repo.repo == "me/meta"

    def test_gitlab_defaults_to_gitlab_com(self):
        cfg = MetadataConfig.from_dict({"type": "gitlab_repo", "gitlab_repo": GL})

        assert cfg.gitlab_repo is not None
        assert cfg.gitlab_repo.url == "https://gitlab.com"
        assert cfg.gitlab_repo.ssl_verify is True

    def test_self_hosted_gitlab(self):
        cfg = MetadataConfig.from_dict(
            {
                "type": "gitlab_repo",
                "gitlab_repo": {
                    **GL,
                    "url": "https://git.example.com/",
                    "ssl_verify": "/etc/ca.pem",
                },
            }
        )

        assert cfg.gitlab_repo is not None
        assert cfg.gitlab_repo.url == "https://git.example.com"
        assert cfg.gitlab_repo.ssl_verify == "/etc/ca.pem"

    def test_gitlab_needs_its_settings(self):
        with pytest.raises(ValueError, match="branch"):
            MetadataConfig.from_dict(
                {"type": "gitlab_repo", "gitlab_repo": {"project": "x"}}
            )

    def test_a_filesystem_without_metadata_block(self):
        fs = FilesystemConfig.from_dict("fs", {"primary": "tg"})

        assert fs.metadata.type == MetadataType.PINNED_MESSAGE
        assert fs.metadata.name == "fs"


class TestLongForm:
    def test_every_backend_on_one_route_writer_first(self):
        cfg = MetadataConfig.from_dict(long_form(writer="gh", redundancy="triple"))

        assert cfg.replicated
        (route,) = cfg.routes
        assert route.path == "/"
        assert route.backends == ["gh", "pin", "gl"]
        assert cfg.type == MetadataType.GITHUB_REPO
        assert cfg.auto_promote is True
        assert cfg.flush_interval_seconds == 5.0

    def test_first_backend_writes_by_default(self):
        cfg = MetadataConfig.from_dict(long_form())

        assert cfg.routes[0].backends[0] == "pin"

    def test_routes(self):
        cfg = MetadataConfig.from_dict(
            long_form(
                redundancy="single",
                routes={"/Privat/": ["gl", "pin"], "/": "gh"},
            )
        )

        assert [(r.path, r.backends) for r in cfg.routes] == [
            ("/", ["gh"]),
            ("/Privat", ["gl", "pin"]),
        ]
        assert cfg.routes[1].segments == ["Privat"]

    def test_timings(self):
        cfg = MetadataConfig.from_dict(
            long_form(flush_interval_seconds=0.5, health_interval_seconds="10")
        )

        assert cfg.flush_interval_seconds == 0.5
        assert cfg.health_interval_seconds == 10.0

    @pytest.mark.parametrize(
        "extra, message",
        [
            ({"redundancy": "quad"}, "unknown level"),
            ({"writer": "nope"}, "unknown backend"),
            (
                {"redundancy": "mirror", "routes": {"/": ["gh", "pin"], "/P": ["gl"]}},
                "at least 2",
            ),
            ({"routes": {"/P": ["gh", "pin", "gl"]}}, "route for '/'"),
            ({"routes": {"/": ["gh", "pin"], "/P": ["gh"]}}, "exactly one subtree"),
            ({"routes": {"/": ["gh"]}}, "not used by any route"),
            ({"routes": {"/": ["gh", "pin", "gl"], "P": ["x"]}}, "must start with"),
            ({"routes": {"/": ["gh", "pin", "gl"], "/a/../b": ["x"]}}, "clean"),
            ({"routes": {"/": ["gh", "zz", "pin", "gl"]}}, "unknown backend"),
            ({"routes": {"/": ["gh", "pin", "gl"]}, "writer": "gh"}, "drop 'writer'"),
            ({"flush_interval_seconds": 0}, "greater than 0"),
            ({"type": "github_repo"}, "belong into"),
        ],
    )
    def test_mistakes_are_refused(self, extra, message):
        with pytest.raises(ValueError, match=message):
            MetadataConfig.from_dict(long_form(**extra))

    def test_two_pinned_backends_cannot_coexist(self):
        with pytest.raises(ValueError, match="only one pinned_message"):
            MetadataConfig.from_dict(
                {
                    "backends": {
                        "a": {"type": "pinned_message"},
                        "b": {"type": "pinned_message"},
                    }
                }
            )

    def test_one_repo_twice_is_refused(self):
        with pytest.raises(ValueError, match="overwrite each other"):
            MetadataConfig.from_dict(
                {
                    "backends": {
                        "a": {"type": "github_repo", "github_repo": GH},
                        "b": {"type": "github_repo", "github_repo": GH},
                    }
                }
            )

    def test_through_the_filesystem_block(self):
        fs = FilesystemConfig.from_dict(
            "media",
            {"primary": "tg", "metadata": long_form(writer="gl")},
        )

        assert fs.metadata.routes[0].backends[0] == "gl"
        assert fs.metadata.name == "media"


GITHUB = {
    "type": "github_repo",
    "github_repo": {"repo": "o/r", "commit": "main", "access_token": "t"},
}


class TestSeveralInstances:
    def test_off_by_default(self):
        config = MetadataConfig.from_dict(GITHUB)
        assert config.watch is None
        assert config.announce_changes is False

    def test_short_and_long_form(self):
        config = MetadataConfig.from_dict({**GITHUB, "watch": True})
        assert config.watch is not None
        assert config.watch.interval_seconds == 10
        assert config.watch.webhook is None

        config = MetadataConfig.from_dict(
            {
                **GITHUB,
                "watch": {
                    "interval_seconds": 30,
                    "webhook": {
                        "url": "http://hook:1/x",
                        "headers": {"X-Token": 5},
                        "on_start": False,
                    },
                },
            }
        )
        assert config.watch is not None and config.watch.webhook is not None
        assert config.watch.interval_seconds == 30
        assert config.watch.webhook.headers == {"X-Token": "5"}
        assert config.watch.webhook.on_start is False

        off = {**GITHUB, "watch": {"enabled": False}}
        assert MetadataConfig.from_dict(off).watch is None

    @pytest.mark.parametrize(
        "watch, message",
        [
            ("yes", "true, false or a mapping"),
            ({"interval_seconds": 1}, "at least 2"),
            ({"interval_seconds": "x"}, "number of seconds"),
            ({"webhook": "ftp://x"}, "http://"),
            ({"webhook": {"headers": {}, "url": ""}}, "http://"),
        ],
    )
    def test_bad_values(self, watch, message):
        with pytest.raises(ValueError, match=message):
            MetadataConfig.from_dict({**GITHUB, "watch": watch})

    def test_a_replicated_tree_cannot_be_watched(self):
        backends = {"gh": GITHUB, "pin": {"type": "pinned_message"}}
        with pytest.raises(ValueError, match="single metadata backend"):
            MetadataConfig.from_dict({"backends": backends, "watch": True})
        # The writing side may be replicated.
        config = MetadataConfig.from_dict(
            {"backends": backends, "announce_changes": True}
        )
        assert config.announce_changes

    def test_both_need_github(self):
        with pytest.raises(ValueError, match="github_repo"):
            MetadataConfig.from_dict({"type": "pinned_message", "watch": True})
        with pytest.raises(ValueError, match="github_repo"):
            MetadataConfig.from_dict({"announce_changes": True})

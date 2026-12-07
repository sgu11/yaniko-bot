"""Regression checks for lab isolation drift and secret-free inspection."""
import copy
import ast
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "hermes_isolation", Path(__file__).parents[1] / "scripts/yaniko/verify-isolation.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.mounts = module.expected_mounts("/srv/yaniko-bot/data", "/etc/yaniko-bot")
        self.image_id = "sha256:" + "a" * 64
        self.info = {
            "id": "container-id", "image": self.image_id, "running": True,
            "user": "10000:10000", "ports": {},
            "log_driver": "none",
            "mounts": [{"Type": "bind", "Source": source, "Destination": target,
                        "RW": rw, "Propagation": "rprivate"}
                       for target, (source, rw) in self.mounts.items()],
            "host": {
                "ReadonlyRootfs": True, "SecurityOpt": ["no-new-privileges:true"],
                "CapDrop": ["ALL"], "CapAdd": [], "Privileged": False,
                "Memory": 2560 * 1024**2, "MemorySwap": 2560 * 1024**2,
                "NanoCpus": 2 * 10**9, "PidsLimit": 256, "NetworkMode": "none",
                "IpcMode": "private", "CgroupnsMode": "private",
                "RestartPolicy": {"Name": "no"}, "Tmpfs": {
                    "/tmp": "rw,nosuid,nodev,noexec,size=268435456,mode=1777",
                    "/run": "rw,nosuid,nodev,noexec,size=16777216,mode=0755",
                },
            },
        }

    def check(self, info=None, rootless=None):
        return module.inspect_checks(info or self.info, rootless if rootless is not None else ["name=rootless"], self.image_id, 10000, self.mounts)

    def test_accepted_baseline(self):
        self.assertTrue(all(self.check().values()))

    def test_security_boundary_drift_fails_closed(self):
        changes = {
            "ReadonlyRootfs": False, "SecurityOpt": ["seccomp=unconfined"],
            "CapDrop": [], "CapAdd": ["SYS_ADMIN"], "Privileged": True,
            "Memory": 0, "MemorySwap": -1, "NanoCpus": 0, "PidsLimit": -1,
            "NetworkMode": "bridge", "PidMode": "host", "IpcMode": "host",
            "UTSMode": "host", "CgroupnsMode": "host", "PublishAllPorts": True,
            "Devices": [{"PathOnHost": "/dev/kvm"}], "RestartPolicy": {"Name": "always"},
            "Tmpfs": {"/tmp": "rw,size=268435456"},
        }
        for key, value in changes.items():
            with self.subTest(field=key):
                info = copy.deepcopy(self.info)
                info["host"][key] = value
                self.assertFalse(all(self.check(info).values()))

    def test_mount_escape_and_writeable_config_rejected(self):
        for replacement in (
            {"Source": "/home/operator"}, {"RW": True},
            {"Type": "volume"}, {"Propagation": "rshared"},
        ):
            with self.subTest(replacement=replacement):
                info = copy.deepcopy(self.info)
                info["mounts"][2].update(replacement)
                self.assertFalse(self.check(info)["exact_mounts"])
        info = copy.deepcopy(self.info)
        info["mounts"].append({"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock", "RW": True})
        self.assertFalse(self.check(info)["exact_mounts"])

    def test_bounded_tmpfs_normalization_and_missing_or_excessive_size(self):
        self.info["host"]["Tmpfs"]["/tmp"] = "mode=01777,size=256m,noexec,nodev,nosuid,rw"
        self.info["host"]["Tmpfs"]["/run"] = "rw,nosuid,nodev,noexec,size=16384k,mode=755"
        self.assertTrue(self.check()["bounded_tmpfs"])
        for options in (
            "rw,nosuid,nodev,noexec,mode=1777",
            "rw,nosuid,nodev,noexec,size=257m,mode=1777",
            "rw,nosuid,nodev,noexec,size=0,mode=1777",
            "rw,nosuid,nodev,size=256m,mode=1777",
            "rw,nosuid,nodev,noexec,size=256m,mode=0777",
            "rw,ro,nosuid,nodev,noexec,size=256m,mode=1777",
        ):
            with self.subTest(options=options):
                info = copy.deepcopy(self.info)
                info["host"]["Tmpfs"]["/tmp"] = options
                self.assertFalse(self.check(info)["bounded_tmpfs"])
        self.info["host"]["Tmpfs"].pop("/run")
        self.assertFalse(self.check()["bounded_tmpfs"])

    def test_proxy_mounts_are_exact_readonly_files(self):
        required = {
            "/run/opencode-go.sock": "/run/yaniko-bot-model-proxy/proxy.sock",
            "/opt/yaniko-bot/socket-bridge.py": "/srv/yaniko-bot/artifacts/socket-bridge.py",
            "/opt/yaniko-bot/bundled-plugins": "/etc/yaniko-bot/bundled-plugins",
            "/opt/hermes/plugins/web/keyless_mcp.py": "/srv/yaniko-bot/artifacts/keyless_mcp.py",
        }
        for destination, source in required.items():
            self.assertEqual(self.mounts[destination], (source, False))
            for change in ({"RW": True}, {"Source": "/run"}, {"Destination": "/run"}, {"Type": "volume"}):
                with self.subTest(destination=destination, change=change):
                    info = copy.deepcopy(self.info)
                    next(mount for mount in info["mounts"] if mount["Destination"] == destination).update(change)
                    self.assertFalse(self.check(info)["exact_mounts"])
        info = copy.deepcopy(self.info)
        info["mounts"].append({"Type": "bind", "Source": "/etc/yaniko-bot/opencode-go.key", "Destination": "/opt/data/key", "RW": False})
        self.assertFalse(self.check(info)["exact_mounts"])

    def test_seccomp_unconfined_rejected_even_with_no_new_privileges(self):
        self.info["host"]["SecurityOpt"].append("seccomp=unconfined")
        self.assertFalse(self.check()["default_seccomp"])

    def test_wrong_image_root_user_and_rootful_engine_rejected(self):
        self.assertFalse(self.check(rootless=[])["rootless_engine"])
        self.info["user"] = "0"
        self.info["image"] = "sha256:" + "b" * 64
        self.assertFalse(self.check()["configured_nonroot_user"])
        self.assertFalse(self.check()["image_identity"])

    def test_inspection_excludes_secrets_and_runtime_source_compiles(self):
        for field in (".Config.Env", ".Config.Cmd", ".Config.Labels", ".HostConfig.LogConfig}}"):
            self.assertNotIn(field, module.INSPECT)
        compile(module.RUNTIME, "runtime-probe", "exec")

    def test_persistent_container_logging_is_rejected(self):
        for driver in (None, "local", "json-file", "journald"):
            with self.subTest(driver=driver):
                self.info["log_driver"] = driver
                self.assertFalse(self.check()["no_container_logs"])

    def test_effective_safe_tools_reject_execution_and_extra_capabilities(self):
        runtime = ast.parse(module.RUNTIME)
        function = next(node for node in runtime.body if isinstance(node, ast.FunctionDef) and node.name == "safe_tool_checks")
        scope = {}
        exec(compile(ast.Module(body=[function], type_ignores=[]), "safe-tool-check", "exec"), scope)
        check = scope["safe_tool_checks"]
        expected = ["web_search", "web_extract", "cpa_x_search", "x_read_post", "x_account_timeline", "memory", "convert_time", "generate_image", "get_market_history", "get_statistics", "render_chart", "render_pele", "render_table", "geocode_place", "get_route", "render_map"]
        self.assertTrue(check(expected))
        self.assertFalse(check([]))
        self.assertFalse(check(["web_search"]))
        for tool in ("terminal", "process_manage", "write_file", "read_file", "patch", "browser_navigate", "execute_code", "delegate_task", "vision_analyze", "image_generate"):
            with self.subTest(tool=tool):
                self.assertFalse(check(expected + [tool]))
        self.assertFalse(check(expected + ["web_search"]))

    def test_provider_environment_accepts_only_loopback_placeholder(self):
        from types import SimpleNamespace
        runtime = ast.parse(module.RUNTIME)
        expression = next(node.value for node in runtime.body
                          if isinstance(node, ast.Assign)
                          and isinstance(node.targets[0], ast.Subscript)
                          and isinstance(node.targets[0].slice, ast.Constant)
                          and node.targets[0].slice.value == 'provider_env_dummy_only')
        code = compile(ast.Expression(expression), 'provider-env-check', 'eval')
        self.assertTrue(eval(code, {'os': SimpleNamespace(environ={'OPENCODE_GO_API_KEY': 'yaniko-bot-proxy', 'OPENAI_API_KEY': 'yaniko-bot-proxy'})}))
        for extra in ({'OPENCODE_GO_API_KEY': 'real-key'}, {'CPA_KEY': 'key'}, {'XAI_API_KEY': 'key'},
                      {'OPENAI_API_KEY': 'old-key'}, {'DEEPSEEK_API_KEY': 'key'}):
            env = {'OPENCODE_GO_API_KEY': 'yaniko-bot-proxy', 'OPENAI_API_KEY': 'yaniko-bot-proxy', **extra}
            self.assertFalse(eval(code, {'os': SimpleNamespace(environ=env)}))

    def test_plugin_view_includes_local_time_but_rejects_extra_or_missing_plugins(self):
        from unittest.mock import Mock
        import stat
        runtime = ast.parse(module.RUNTIME)
        function = next(node for node in runtime.body if isinstance(node, ast.FunctionDef) and node.name == 'safe_plugin_checks')
        fake_os = Mock(ST_RDONLY=1)
        names = ['exa', 'x-cookie-search', 'convert-time', 'cpa-image', 'cpa-x-search', 'data-chart', 'web-broker']
        fake_os.listdir.side_effect = lambda path: names if path == '/view' else ['__init__.py', 'plugin.yaml']
        fake_os.path.islink.return_value = True
        fake_os.readlink.return_value = '/opt/hermes/plugins/web/exa'
        fake_os.statvfs.return_value.f_flag = 1
        fake_os.lstat.return_value.st_mode = stat.S_IFDIR | 0o755
        fake_os.access.return_value = False
        scope = {'os': fake_os, 'stat': stat}
        exec(compile(ast.Module(body=[function], type_ignores=[]), 'safe-plugin-check', 'exec'), scope)
        check = scope['safe_plugin_checks']
        self.assertTrue(check('/view'))
        names.append('terminal')
        self.assertFalse(check('/view'))
        names.remove('terminal')
        names.remove('convert-time')
        self.assertFalse(check('/view'))


if __name__ == "__main__":
    unittest.main()

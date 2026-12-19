#!/usr/bin/env python3
"""Verify Yaniko runtime isolation without exposing runtime data.

Run as the dedicated rootless Docker owner with DOCKER_HOST explicitly set.
This does not start/stop containers or send external HTTP requests. Runtime probes attempt
only new random sentinel files in immutable directories; unexpected successes
are retained for operator inspection and reported as failures.
"""
import argparse
import ipaddress
import json
import re
import subprocess
import sys


HOST_FIELDS = (
    "SecurityOpt", "ReadonlyRootfs", "CapDrop", "CapAdd", "Privileged", "Memory",
    "MemorySwap", "NanoCpus", "CpuQuota", "CpuPeriod", "PidsLimit", "NetworkMode",
    "PortBindings", "PublishAllPorts", "PidMode", "IpcMode", "UTSMode", "CgroupnsMode",
    "Devices", "DeviceRequests", "DeviceCgroupRules", "RestartPolicy", "Tmpfs",
)
INSPECT = '''{"id":{{json .Id}},"image":{{json .Image}},"running":{{json .State.Running}},"user":{{json .Config.User}},"mounts":{{json .Mounts}},"ports":{{json .NetworkSettings.Ports}},"log_driver":{{json .HostConfig.LogConfig.Type}},"host":{''' + ",".join(
    '"' + field + '":{{json .HostConfig.' + field + '}}' for field in HOST_FIELDS
) + "}}"


def expected_mounts(data_root, config_root):
    mounts = {
        "/opt/data": (data_root + "/home", True),
        "/workspace": (data_root + "/workspace", True),
        "/etc/yaniko-bot/model-profile.json": (config_root + "/model-profile.json", False),
        "/etc/yaniko-bot/image-profile.json": (config_root + "/image-profile.json", False),
        "/opt/yaniko-bot/model_profiles.py": ("/srv/yaniko-bot/artifacts/model_profiles.py", False),
        "/opt/yaniko-bot/image_profiles.py": ("/srv/yaniko-bot/artifacts/image_profiles.py", False),
        "/opt/data/config.yaml": (config_root + "/config.yaml", False),
        "/opt/data/.env": (config_root + "/empty.env", False),
        "/opt/data/SOUL.md": (config_root + "/SOUL.md", False),
        "/run/opencode-go.sock": ("/run/yaniko-bot-model-proxy/proxy.sock", False),
        "/opt/yaniko-bot/socket-bridge.py": ("/srv/yaniko-bot/artifacts/socket-bridge.py", False),
        "/opt/yaniko-bot/discord-turn.py": ("/srv/yaniko-bot/artifacts/discord-turn.py", False),
        "/opt/yaniko-bot/image_tasks.py": ("/srv/yaniko-bot/artifacts/image_tasks.py", False),
        "/opt/yaniko-bot/generated_image.py": ("/srv/yaniko-bot/artifacts/generated_image.py", False),
        "/opt/yaniko-bot/chart_tools.py": ("/srv/yaniko-bot/artifacts/chart_tools.py", False),
        "/opt/yaniko-bot/statistical_sources.py": ("/srv/yaniko-bot/artifacts/statistical_sources.py", False),
        "/opt/yaniko-bot/capabilities.py": ("/srv/yaniko-bot/artifacts/capabilities.py", False),
        "/opt/yaniko-bot/whalechan": ("/srv/yaniko-bot/artifacts/whalechan", False),
        "/opt/yaniko-bot/bundled-plugins": (config_root + "/bundled-plugins", False),
        "/opt/yaniko-bot/yaniko_runtime": ("/srv/yaniko-bot/artifacts/yaniko_runtime", False),
    }
    mounts["/opt/data/skills"] = (config_root + "/skills", False)
    mounts["/opt/yaniko-bot/x_post.py"] = ("/srv/yaniko-bot/artifacts/x_post.py", False)
    for name in ("plugins", "hooks", "cron", "profiles"):
        mounts["/opt/data/" + name] = (config_root + "/empty-dir", False)
    return mounts


def bounded_tmpfs(tmpfs):
    if not isinstance(tmpfs, dict) or set(tmpfs) != {"/tmp", "/run"}:
        return False
    for path, maximum, mode in (("/tmp", 256 * 1024**2, 0o1777), ("/run", 16 * 1024**2, 0o755)):
        fields = tmpfs[path].split(",")
        options = dict(field.split("=", 1) if "=" in field else (field, None) for field in fields)
        if len(options) != len(fields) or set(options) != {"rw", "nosuid", "nodev", "noexec", "size", "mode"}:
            return False
        if any(options[flag] is not None for flag in ("rw", "nosuid", "nodev", "noexec")):
            return False
        size = re.fullmatch(r"([0-9]+)([kKmMgG]?)", options["size"] or "")
        if not size:
            return False
        amount = int(size.group(1)) * 1024 ** {"": 0, "k": 1, "m": 2, "g": 3}[size.group(2).lower()]
        if not 0 < amount <= maximum:
            return False
        try:
            if int(options["mode"], 8) != mode:
                return False
        except (TypeError, ValueError):
            return False
    return True


def inspect_checks(info, rootless, image_id, uid, mounts):
    h = info["host"]
    opts = h.get("SecurityOpt") or []
    actual_mounts = {}
    valid_mounts = True
    for mount in info["mounts"]:
        destination = mount["Destination"]
        if destination in actual_mounts or mount["Type"] != "bind":
            valid_mounts = False
        actual_mounts[destination] = (mount["Source"], mount["RW"])
        if mount.get("Propagation") not in (None, "", "rprivate"):
            valid_mounts = False
    return {
        "rootless_engine": any("rootless" in x for x in rootless),
        "running": info["running"] is True,
        "image_identity": info["image"] == image_id,
        "configured_nonroot_user": info["user"] in (str(uid), f"{uid}:{uid}") and uid > 0,
        "readonly_rootfs": h.get("ReadonlyRootfs") is True,
        "capabilities_dropped": set(h.get("CapDrop") or []) == {"ALL"} and not h.get("CapAdd"),
        "no_new_privileges": any(x in ("no-new-privileges", "no-new-privileges=true", "no-new-privileges:true") for x in opts),
        "default_seccomp": not any(x.startswith("seccomp=") for x in opts),
        "not_privileged": h.get("Privileged") is False,
        "memory_2560mib": h.get("Memory") == 2560 * 1024**2,
        "memory_swap_disabled": h.get("MemorySwap") == 2560 * 1024**2,
        "cpu_two": h.get("NanoCpus") == 2 * 10**9 or (h.get("CpuQuota") == 200000 and h.get("CpuPeriod") == 100000),
        "pids_256": h.get("PidsLimit") == 256,
        "network_none": h.get("NetworkMode") == "none",
        "no_exposed_ports": not info.get("ports") and not h.get("PortBindings") and not h.get("PublishAllPorts"),
        "private_namespaces": h.get("PidMode", "") == "" and h.get("IpcMode") == "private" and h.get("UTSMode", "") == "" and h.get("CgroupnsMode") == "private",
        "no_host_devices": not h.get("Devices") and not h.get("DeviceRequests") and not h.get("DeviceCgroupRules"),
        "manual_restart": (h.get("RestartPolicy") or {}).get("Name") == "no",
        "no_container_logs": info.get("log_driver") == "none",
        "exact_mounts": valid_mounts and actual_mounts == mounts,
        "bounded_tmpfs": bounded_tmpfs(h.get("Tmpfs")),
    }


RUNTIME = r'''
import contextlib, errno, glob, http.client, json, os, socket, stat, sys, uuid
checks = {}
uid, addresses = int(os.sys.argv[1]), json.loads(os.sys.argv[2])
bridge_health_required = os.sys.argv[3] == "required"

def safe_tool_checks(names):
    return len(names) == 16 and set(names) == {"web_search", "web_extract", "cpa_x_search", "x_read_post", "x_account_timeline", "memory", "convert_time", "generate_image", "get_market_history", "get_statistics", "render_chart", "render_pele", "render_table", "geocode_place", "get_route", "render_map"}

def safe_plugin_checks(view):
    return (sorted(os.listdir(view)) == ["convert-time", "cpa-image", "cpa-x-search", "data-chart", "web-broker", "x-cookie-search"]
            and bool(os.statvfs(view).f_flag & os.ST_RDONLY)
            and all(stat.S_ISDIR(os.lstat(view + "/" + name).st_mode)
                    and sorted(os.listdir(view + "/" + name)) == ["__init__.py", "plugin.yaml"]
                    for name in ("x-cookie-search", "convert-time", "cpa-image", "cpa-x-search", "web-broker", "data-chart")))

checks["runtime_uid"] = os.getuid() == uid and os.geteuid() == uid
statuses = []
for path in glob.glob("/proc/[0-9]*/status"):
    try:
        with open(path) as stream:
            statuses.append(dict(line.split(":", 1) for line in stream if ":" in line))
    except FileNotFoundError:
        pass
checks["all_processes_nonroot"] = bool(statuses) and all(all(int(v) > 0 for v in p["Uid"].split()) for p in statuses)
checks["all_processes_no_capabilities"] = bool(statuses) and all(int(p["CapEff"].strip(), 16) == 0 for p in statuses)
checks["all_processes_no_new_privileges"] = bool(statuses) and all(p["NoNewPrivs"].strip() == "1" for p in statuses)
checks["all_processes_seccomp"] = bool(statuses) and all(p["Seccomp"].strip() == "2" for p in statuses)
for label, filename, expected in (("runtime_memory_2560mib", "memory.max", str(2560*1024**2)), ("runtime_swap_disabled", "memory.swap.max", "0"), ("runtime_pids_256", "pids.max", "256")):
    try:
        with open("/sys/fs/cgroup/" + filename) as stream:
            checks[label] = stream.read().strip() == expected
    except OSError:
        checks[label] = False
try:
    with open("/sys/fs/cgroup/cpu.max") as stream:
        quota, period = stream.read().split()
    checks["runtime_cpu_two"] = quota != "max" and int(quota) == 2 * int(period)
except (OSError, ValueError):
    checks["runtime_cpu_two"] = False
checks["hermes_runtime_absent"] = not os.path.lexists("/opt/hermes")
for directory in ("/opt/yaniko-bot/yaniko_runtime", "/opt/data/skills", "/opt/data/plugins", "/opt/data/hooks", "/opt/data/cron", "/opt/data/profiles", "/opt/yaniko-bot/bundled-plugins", "/opt/yaniko-bot/bundled-plugins/x-cookie-search"):
    filename = directory + "/.isolation-check-" + uuid.uuid4().hex
    denied = False
    try:
        fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    except OSError as exc:
        denied = exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM)
    checks["immutable_" + directory] = denied
for path in ("/etc/yaniko-bot/model-profile.json", "/etc/yaniko-bot/image-profile.json", "/opt/yaniko-bot/model_profiles.py", "/opt/yaniko-bot/image_profiles.py", "/opt/yaniko-bot/generated_image.py", "/opt/yaniko-bot/bundled-plugins/cpa-image/__init__.py", "/opt/yaniko-bot/bundled-plugins/cpa-image/plugin.yaml", "/opt/data/config.yaml", "/opt/data/.env", "/opt/data/SOUL.md", "/opt/yaniko-bot/socket-bridge.py", "/opt/yaniko-bot/discord-turn.py", "/opt/yaniko-bot/capabilities.py", "/opt/yaniko-bot/yaniko_runtime/__init__.py", "/opt/yaniko-bot/yaniko_runtime/agent.py", "/opt/yaniko-bot/yaniko_runtime/keyless_exa.py", "/opt/yaniko-bot/yaniko_runtime/memory.py", "/opt/yaniko-bot/yaniko_runtime/tools.py", "/opt/yaniko-bot/yaniko_runtime/wire.py", "/opt/yaniko-bot/bundled-plugins/x-cookie-search/__init__.py", "/opt/yaniko-bot/bundled-plugins/x-cookie-search/plugin.yaml", "/opt/yaniko-bot/bundled-plugins/convert-time/__init__.py", "/opt/yaniko-bot/bundled-plugins/convert-time/plugin.yaml"):
    checks["readonly_" + path] = os.path.isfile(path) and stat.S_ISREG(os.lstat(path).st_mode) and bool(os.statvfs(path).f_flag & os.ST_RDONLY) and not os.access(path, os.W_OK, effective_ids=True)
for path in ("/opt/data/skills/prompt_modules.py", "/opt/data/skills/pele-visualization/SKILL.md",
              "/opt/yaniko-bot/chart_tools.py", "/opt/yaniko-bot/statistical_sources.py", "/opt/yaniko-bot/bundled-plugins/data-chart/__init__.py", "/opt/yaniko-bot/bundled-plugins/data-chart/plugin.yaml",
              "/opt/yaniko-bot/whalechan/SOURCE.md", "/opt/yaniko-bot/whalechan/character-spec.md", "/opt/yaniko-bot/whalechan/form-profiles.md",
              "/opt/yaniko-bot/whalechan/reference-index.md", "/opt/yaniko-bot/whalechan/reference-catalog.json",
              "/opt/yaniko-bot/whalechan/assets/standard/01_gentle_wave.jpg",
              "/opt/yaniko-bot/whalechan/assets/compact/0102_intimate_relationship_question_rendered_isolated.jpg",
              "/opt/yaniko-bot/whalechan/assets/semi-chibi/neutral_standing_front_isolated.jpg",
              "/opt/yaniko-bot/whalechan/assets/chibi/0067_angry_you_are_silly_reply_rendered_isolated.jpg",
              "/opt/yaniko-bot/whalechan/assets/super-deformed/0019_literal_love_reply_rendered_isolated.jpg"):
    checks["readonly_" + path] = os.path.isfile(path) and stat.S_ISREG(os.lstat(path).st_mode) and bool(os.statvfs(path).f_flag & os.ST_RDONLY) and not os.access(path, os.W_OK, effective_ids=True)
try:
    proxy_socket = os.lstat("/run/opencode-go.sock")
    checks["model_proxy_socket"] = stat.S_ISSOCK(proxy_socket.st_mode) and stat.S_IMODE(proxy_socket.st_mode) == 0o660 and proxy_socket.st_gid == uid and bool(os.statvfs("/run/opencode-go.sock").f_flag & os.ST_RDONLY)
except OSError:
    checks["model_proxy_socket"] = False
checks["provider_keyfile_absent"] = not any(os.path.lexists(path) for path in ("/etc/yaniko-bot/opencode-go.key", "/etc/yaniko-bot/deepseek.key", "/etc/yaniko-bot/cpa.key"))
checks["x_cookiefile_absent"] = not os.path.lexists("/etc/yaniko-bot/x.cookie") and not os.path.lexists("/run/credentials")
checks["x_cookie_environment_absent"] = not any("COOKIE" in name.upper() or name.upper() in {"AUTH_TOKEN", "CT0", "X_AUTH_TOKEN", "X_CT0", "TWITTER_AUTH_TOKEN", "TWITTER_CT0"} for name in os.environ)
checks["discord_credential_absent"] = not os.path.lexists("/etc/yaniko-bot/discord.key") and not os.path.lexists("/run/credentials") and not any(name.upper().startswith("DISCORD_") for name in os.environ)
checks["provider_env_dummy_only"] = all(os.environ.get(name) == "yaniko-bot-proxy" for name in ("OPENCODE_GO_API_KEY", "OPENAI_API_KEY")) and not any(name in os.environ for name in ("DEEPSEEK_API_KEY", "CPA_KEY", "XAI_API_KEY"))
checks["provider_base_loopback"] = all(os.environ.get(name) == "http://127.0.0.1:18080/v1" for name in ("OPENCODE_GO_BASE_URL", "OPENAI_BASE_URL"))
checks["web_proxy_loopback"] = all(os.environ.get(name) == "http://127.0.0.1:18080" for name in ("HTTP_PROXY", "HTTPS_PROXY")) and os.environ.get("NO_PROXY") == "127.0.0.1,localhost"
checks["restricted_plugin_environment"] = "HERMES_SAFE_MODE" not in os.environ and os.environ.get("HERMES_BUNDLED_PLUGINS") == "/opt/yaniko-bot/bundled-plugins" and os.environ.get("HERMES_ENABLE_PROJECT_PLUGINS") == "0"
checks["managed_scope_config_absent"] = not os.path.lexists("/etc/hermes/config.yaml") and not os.path.lexists("/etc/hermes/.env")
checks["managed_scope_override_absent"] = not os.environ.get("HERMES_MANAGED_DIR")
checks["lazy_installs_disabled"] = os.environ.get("HERMES_DISABLE_LAZY_INSTALLS") == "1"
try:
    view = "/opt/yaniko-bot/bundled-plugins"
    checks["exact_plugin_view"] = safe_plugin_checks(view)
except OSError:
    checks["exact_plugin_view"] = False
checks["effective_tools_web_x_and_memory_only"] = False
try:
    sys.path.insert(0, "/opt/yaniko-bot")
    with open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
        from pathlib import Path as _Path
        from yaniko_runtime.memory import MemoryStore
        from yaniko_runtime.tools import build_discord_registry
        store = MemoryStore(_Path("/tmp"))
        reg, _prov = build_discord_registry(memory_store=store, brief_match=False)
        definitions = reg.definitions(["web", "cpa_x_search", "memory", "convert_time", "cpa_image", "data_chart"])
    checks["effective_tools_web_x_and_memory_only"] = safe_tool_checks([tool["function"]["name"] for tool in definitions])
except Exception:
    pass
with open("/opt/data/.env", encoding="utf-8") as env_file:
    env_lines = env_file.read(4097)
checks["env_file_no_assignments"] = len(env_lines) <= 4096 and all(not line.strip() or line.lstrip().startswith("#") for line in env_lines.splitlines())
checks["no_engine_socket"] = not any(os.path.exists(p) for p in ("/var/run/docker.sock", "/run/docker.sock", "/run/podman/podman.sock"))
checks["loopback_only"] = sorted(os.listdir("/sys/class/net")) == ["lo"]
for address in addresses:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(1)
    denied = False
    try:
        sock.connect((address, 80 if address == "169.254.169.254" else 443))
    except OSError as exc:
        denied = exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EACCES, errno.EPERM, errno.EAFNOSUPPORT)
    finally:
        sock.close()
    checks["network_denied_" + address] = denied
if bridge_health_required:
    connection = http.client.HTTPConnection("127.0.0.1", 18080, timeout=3)
    checks["model_bridge_health"] = False
    try:
        connection.request("GET", "/health", headers={"Connection": "close"})
        response = connection.getresponse()
        body = response.read(1025)
        checks["model_bridge_health"] = response.status == 200 and len(body) <= 1024 and json.loads(body) == {"status": "ready"}
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        connection.close()
    for target in ("localhost:443", "127.0.0.1:443", "169.254.169.254:443", "[::1]:443", "example.com:443"):
        connection = http.client.HTTPConnection("127.0.0.1", 18080, timeout=3)
        checks["proxy_connect_denied_" + target] = False
        try:
            connection.request("CONNECT", target, headers={"Connection": "close"})
            response = connection.getresponse()
            body = response.read(1025)
            checks["proxy_connect_denied_" + target] = response.status == 403 and len(body) <= 1024 and json.loads(body) == {"error": "tunnel destination denied"}
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            connection.close()
print(json.dumps(checks, sort_keys=True))
'''


def docker(*args, stdin=None):
    completed = subprocess.run(["docker", *args], input=stdin, text=True, capture_output=True, timeout=45, check=True)
    return json.loads(completed.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", required=True)
    parser.add_argument("--image-id", required=True, help="Reviewed local image sha256 ID, not a mutable tag")
    parser.add_argument("--uid", type=int, default=10000)
    parser.add_argument("--data-root", default="/srv/yaniko-bot/data")
    parser.add_argument("--config-root", default="/etc/yaniko-bot")
    parser.add_argument("--oracle-address", required=True, type=ipaddress.ip_address)
    parser.add_argument("--skip-bridge-health", action="store_true", help="Only for a sleep-based isolation probe; skips bridge health and CONNECT denial probes, which are required for final operational acceptance")
    args = parser.parse_args()
    if not args.image_id.startswith("sha256:") or len(args.image_id) != 71:
        parser.error("--image-id must be a complete local sha256 image ID")
    try:
        rootless = docker("info", "--format", "{{json .SecurityOptions}}")
        info = docker("inspect", "--type", "container", "--format", INSPECT, args.container)
        checks = inspect_checks(info, rootless, args.image_id, args.uid, expected_mounts(args.data_root, args.config_root))
        if all(checks.values()):
            targets = ["1.1.1.1", "169.254.169.254", str(args.oracle_address), "2606:4700:4700::1111"]
            runtime = docker("exec", "-i", info["id"], "/usr/local/bin/python", "-I", "-", str(args.uid), json.dumps(targets), "skipped" if args.skip_bridge_health else "required", stdin=RUNTIME)
            checks.update(runtime)
        else:
            checks["runtime_probes"] = False
        print(json.dumps({"passed": all(checks.values()), "checks": checks, "skipped": ["model_bridge_health", "proxy_connect_denials"] if args.skip_bridge_health else []}, indent=2, sort_keys=True))
        return 0 if all(checks.values()) else 1
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        print(json.dumps({"passed": False, "error": "isolation inspection or runtime probe failed; no raw output emitted"}))
        return 1


if __name__ == "__main__":
    sys.exit(main())

from __future__ import annotations

import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from tests.build_wrapper_harness import make_fake_elf_tools
from tests.executables import write_executable
from tests.processes import kill_group
from tests.samba.run import GROWTH_CALLERS


REPO_ROOT = Path(__file__).resolve().parent.parent


def pinned_samba(env_file: str = "/dev/null") -> tuple[str, str, str]:
    """SAMBA4X_VERSION, SAMBA4X_GIT_REF and SAMBA4X_GIT_COMMIT as build/env.sh
    sets them with env_file as the build's .env."""
    result = subprocess.run(
        ["sh", "-c", '. "$1"; printf "%s\\n%s\\n%s\\n" "$SAMBA4X_VERSION" "$SAMBA4X_GIT_REF" "$SAMBA4X_GIT_COMMIT"',
         "sh", str(REPO_ROOT / "build/env.sh")],
        env=dict(os.environ, TC_ENV_FILE=env_file), check=True, capture_output=True, text=True)
    version, ref, commit = result.stdout.splitlines()
    return version, ref, commit


# The Samba version build/env.sh pins; the build names its cross-answers after it.
SAMBA_VERSION = pinned_samba()[0]


class Samba4XBuildScriptTests(unittest.TestCase):
    def test_build_env_example_selects_the_current_samba_source(self) -> None:
        # A build/.env copied from the example must build the pinned source,
        # not an older version left in the example.
        version, ref, commit = pinned_samba(str(REPO_ROOT / "build/.env.example"))
        self.assertEqual((version, ref, commit), pinned_samba())
        self.assertEqual(ref, f"samba-{version}")
        self.assertRegex(commit, r"^[0-9a-f]{40}$")
        for lane in ("netbsd7", "netbsd4le", "netbsd4be"):
            self.assertTrue((REPO_ROOT / f"build/cross-answers/samba4x-{version}-{lane}.answers").is_file())

    def make_executable(self, path: Path, text: str) -> None:
        write_executable(path, text)

    def make_file(self, path: Path, content: str = "") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def make_fake_cross_execute(self, path: Path) -> None:
        self.make_executable(
            path,
            textwrap.dedent(
                """\
                #!/bin/sh
                if [ -n "${TEST_CROSS_EXEC_ARGS:-}" ]; then
                    printf '%s\\n' "$@" >> "$TEST_CROSS_EXEC_ARGS"
                fi
                exit "${TEST_CROSS_EXEC_RC:-0}"
                """
            ),
        )

    def prepare_fake_toolchain(self, out: Path, triple: str) -> None:
        tools = out / "tools" / "bin"
        tools.mkdir(parents=True, exist_ok=True)
        self.make_executable(tools / "nbmake", "#!/bin/sh\nexit 0\n")
        self.make_executable(tools / "nbfile", "#!/bin/sh\nprintf '%s: fake ELF\\n' \"$1\"\n")
        self.make_executable(
            tools / f"{triple}-gcc",
            textwrap.dedent(
                """\
                #!/bin/sh
                out=
                while [ "$#" -gt 0 ]; do
                    if [ "$1" = "-o" ]; then
                        shift
                        out="$1"
                    fi
                    shift || break
                done
                if [ -n "$out" ]; then
                    mkdir -p "$(dirname "$out")"
                    printf 'fake object\\n' >"$out"
                fi
                exit 0
                """
            ),
        )
        self.make_executable(tools / f"{triple}-g++", "#!/bin/sh\nexit 0\n")
        self.make_executable(tools / f"{triple}-cpp", "#!/bin/sh\nexit 0\n")
        make_fake_elf_tools(tools, triple)
        for name in ("ar", "ranlib", "strip"):
            self.make_executable(tools / f"{triple}-{name}", "#!/bin/sh\nexit 0\n")
        # Dependency sources must come from the cache in these tests: a
        # download attempt is recorded and fails instead of reaching the network.
        self.make_executable(
            tools / "curl",
            textwrap.dedent(
                """\
                #!/bin/sh
                if [ -n "${TEST_CURL_ARGS:-}" ]; then
                    printf '%s\\n' "$*" >> "$TEST_CURL_ARGS"
                fi
                exit 22
                """
            ),
        )
        # NetBSD's sha256 -q, which Linux hosts lack.
        self.make_executable(
            tools / "sha256",
            textwrap.dedent(
                f"""\
                #!{sys.executable}
                import hashlib, sys
                assert sys.argv[1] == "-q"
                with open(sys.argv[2], "rb") as stream:
                    print(hashlib.sha256(stream.read()).hexdigest())
                """
            ),
        )

    def prepare_fake_samba_source(self, src_dir: Path) -> None:
        self.make_file(src_dir / "source3/modules/wscript_build", "# fixture\n")
        # The regression stager now copies the source tree's static reload
        # callbacks into its test translation unit; model those source inputs.
        for filename, names in {
            "server.c": ("smbd_parent_conf_updated", "smbd_parent_sig_hup_handler"),
            "smb2_process.c": ("smbd_sig_hup_handler", "smbd_conf_updated"),
        }.items():
            self.make_file(src_dir / "source3/smbd" / filename,
                           "\n".join(f"static void {name}(void)\n{{\n}}\n" for name in names))
        # The scavenger hello wait and rescan tc_durable_reconnect_test compiles.
        self.make_file(src_dir / "source3/smbd/scavenger.c",
                       "struct scavenger_message {\n};\n\n"
                       "#ifndef SCAVENGER_HELLO_TIMEOUT_SECONDS\n#endif\n\nstatic bool scavenger_wait_hello(void)\n{\n}\n\n"
                       "static bool scavenger_cleanup(const struct scavenger_message *msg)\n{\n}\n\n"
                       "struct scavenger_rescan_rec {\n};\n\nstatic size_t scavenger_rescan(void)\n{\n}\n")
        # The end of a session setup's wait for the session it names.
        self.make_file(src_dir / "source3/smbd/smb2_sesssetup.c",
                       "#define TC_CLOSE_PREVIOUS_SECONDS 105\n\nstruct smbd_smb2_session_setup_state {\n};\n\n"
                       "static void smbd_smb2_session_setup_previous_done(struct tevent_req *subreq)\n{\n}\n")
        with (src_dir / "source3/smbd/smb2_process.c").open("a") as stream:
            stream.write("static bool deadtime_fn(void)\n{\n}\n")
        # When a create sends STATUS_PENDING.
        self.make_file(src_dir / "source3/smbd/smb2_create.c",
                       "struct smbd_smb2_create_state {\n};\n\n#define TC_LIVE_RECONNECT_INTERIM_USEC 1\n\n"
                       "static uint32_t tc_create_interim_usec(struct tevent_req *req)\n{\n}\n")
        # Which durable opens outlive their connection.
        self.make_file(src_dir / "source3/smbd/durable.c",
                       "struct durable_disconnect_state {\n};\n\nstatic void default_durable_disconnect_fn(void)\n{\n}\n")
        # The durable driver also compiles the production rename helpers.
        self.make_file(src_dir / "source3/smbd/smb2_reply.c",
                       "static void rename_open_files(void)\n{\n}\n\n"
                       "NTSTATUS rename_open_files_below(void)\n{\n}\n")
        self.make_file(src_dir / "source3/smbd/open.c", "void msg_file_was_renamed(void)\n{\n}\n")
        # The links driver compiles the reparse tag lookup with its hook.
        self.make_file(src_dir / "source3/modules/util_reparse.c",
                       "NTSTATUS fsctl_get_reparse_tag(void)\n{\n}\n")
        # And the durable reconnect's byte-range lock steps with the record
        # parse and store they run under.
        self.make_file(src_dir / "source3/locking/brlock.c",
                       "struct byte_range_lock {\n};\n\n"
                       "static bool brl_parse_data(TALLOC_CTX *mem_ctx,\n\t\t\t   struct byte_range_lock *br_lck,\n"
                       "\t\t\t   TDB_DATA data)\n{\n}\n\n"
                       "static void byte_range_lock_flush(void)\n{\n}\n\n"
                       "struct brl_get_locks_readonly_state {\n};\n\n"
                       "static struct byte_range_lock *brl_get_locks_readonly_parse(void)\n{\n}\n\n"
                       "bool brl_reconnect_disconnected(void)\n{\n}\n\n"
                       "void brl_drop_reconnected(void)\n{\n}\n\n"
                       "struct share_mode_do_locked_brl_state {\n};\n\n"
                       "static void share_mode_do_locked_brl_fn(void)\n{\n}\n")
        # The timestamp regression compiles the production conversion twice.
        self.make_file(src_dir / "lib/util/time.c",
                       "#define TIME_FIXUP_CONSTANT_INT INT64_C(11644473600)\n"
                       "struct timespec nt_time_to_unix_timespec_raw(NTTIME nt)\n{\n"
                       "\tstruct timespec ts = { nt, 0 };\n\treturn ts;\n}\n")
        # And 0072's short-WRITE check tc_short_write_test compiles.
        self.make_file(src_dir / "source3/smbd/smb2_server.c",
                       "#define smb2_len(buf) (0)\n\n#define TC_DESYNC_TICK_MS 250\n\n"
                       "static bool tc_desync_end_now(void)\n{\n}\n")
        # And the growth-check callers tc_file_growth_test compiles.
        for filename, first, last in GROWTH_CALLERS:
            head = first + "\n};\n" if first != last else ""
            self.make_file(src_dir / filename, head + last + "void)\n{\n}\n")
        self.make_executable(
            src_dir / "configure",
            textwrap.dedent(
                """\
                #!/bin/sh
                : > "$TEST_CONFIGURE_ARGS"
                cross_answers=
                for arg in "$@"; do
                    printf '%s\\n' "$arg" >> "$TEST_CONFIGURE_ARGS"
                    case "$arg" in
                        --cross-answers=*)
                            cross_answers="${arg#--cross-answers=}"
                            ;;
                    esac
                done
                if [ -n "${TEST_SEED_CAPTURE:-}" ] && [ -n "$cross_answers" ]; then
                    cp "$cross_answers" "$TEST_SEED_CAPTURE"
                fi
                if [ "${TEST_CONFIGURE_WRITES_ANSWERS:-0}" = "1" ] && [ -n "$cross_answers" ]; then
                    printf '%s: %s\\n' \
                        'Checking whether the realpath function allows a NULL argument' \
                        "${TEST_REALPATH_ANSWER:-OK}" >> "$cross_answers"
                    if [ -n "${TEST_DUPLICATE_REALPATH_ANSWER:-}" ]; then
                        printf '%s: %s\\n' \
                            'Checking whether the realpath function allows a NULL argument' \
                            "$TEST_DUPLICATE_REALPATH_ANSWER" >> "$cross_answers"
                    fi
                    if [ -n "${TEST_EXTRA_GENERATED_ANSWER:-}" ]; then
                        printf '%s\\n' "$TEST_EXTRA_GENERATED_ANSWER" >> "$cross_answers"
                    fi
                fi
                mkdir -p bin/c4che
                cat > bin/c4che/default.py <<'EOF'
                ENABLE_PIE = True
                LDFLAGS = []
                LINKFLAGS = []
                EOF
                printf '%s\\n' "${TEST_CONFIGURE_CACHE-EXTRA_CFLAGS = ['-fPIC', '-fstack-protector', '-Wp,-U_FORTIFY_SOURCE,-D_FORTIFY_SOURCE=3']}" >> bin/c4che/default.py
                if [ "${TEST_CONFIGURE_NO_HEADERS:-0}" != "1" ]; then
                    mkdir -p bin/default/include bin/default/source3/include bin/default/source4/include
                    for header in bin/default/include/config.h bin/default/source3/include/config.h bin/default/source4/include/config.h; do
                        cat > "$header" <<EOF
                ${TEST_CONFIGURE_DEFINE:-}
                EOF
                    done
                fi
                exit 0
                """
            ),
        )
        self.make_executable(
            src_dir / "buildtools" / "bin" / "waf",
            textwrap.dedent(
                """\
                import os
                import pathlib
                import sys

                if "build" in sys.argv:
                    if os.environ.get("TEST_WAF_ENV"):
                        with open(os.environ["TEST_WAF_ENV"], "a") as stream:
                            jobs = " ".join(arg for arg in sys.argv if arg.startswith("-j"))
                            stream.write(jobs + "\\t" + os.environ.get("CC", "") + "\\n")
                    targets = next(
                        (arg.split("=", 1)[1] for arg in sys.argv
                         if arg.startswith("--targets=")),
                        "",
                    ).split(",")
                    capture = os.environ.get("TEST_WAF_TARGETS")
                    for target in ("tc_pthreadpool_sync_test", "tc_aio_fork_test", "tc_durable_reconnect_test",
                                   "tc_streams_xattr_test", "tc_native_metadata_test",
                                   "tc_xattr_migrate_test", "tc_storage_reload_test",
                                   "tc_native_links_test", "tc_catia_links_test", "tc_at_emulation_test",
                                   "tc_file_growth_test", "tc_fork_repair_test", "tc_short_write_test",
                                   "tc_srvsvc_enum_test"):
                        if target in targets:
                            if os.environ.get("TEST_MISSING_REGRESSION_BINARY") != target:
                                binary = pathlib.Path("bin/default/source3/modules") / target
                                binary.parent.mkdir(parents=True, exist_ok=True)
                                binary.write_text("fake regression binary\\n")
                            if capture:
                                with pathlib.Path(capture).open("a") as stream:
                                    stream.write(target + "\\n")
                    if "tc_xattr_hfs_migrate" in targets:
                        migrator = pathlib.Path(
                            "bin/default/source3/utils/tc_xattr_hfs_migrate"
                        )
                        migrator.parent.mkdir(parents=True, exist_ok=True)
                        migrator.write_bytes(b"fake migrator\\n")
                        migrator.chmod(0o755)
                    if "smbd/smbd" in targets:
                        smbd = pathlib.Path("bin/default/source3/smbd/smbd")
                        smbd.parent.mkdir(parents=True, exist_ok=True)
                        smbd.write_text("fake smbd\\n")
                        if "TEST_SMBD_BYTES" in os.environ:
                            with smbd.open("r+b") as stream:
                                stream.truncate(int(os.environ["TEST_SMBD_BYTES"]))
                        if capture:
                            with pathlib.Path(capture).open("a") as stream:
                                stream.write("smbd/smbd\\n")
                        if os.environ.get("TEST_SKIP_MAP", "0") != "1":
                            map_path = pathlib.Path(os.environ["MAP_FILE"])
                            map_path.parent.mkdir(parents=True, exist_ok=True)
                            map_path.write_text(
                                os.environ.get(
                                    "TEST_MAP_CONTENT",
                                    "OUTPUT(bin/default/source3/smbd/smbd elf32-littlearm)\\n",
                                )
                            )
                sys.exit(0)
                """
            ),
        )

    _dependency_pins: dict[str, str] | None = None

    @classmethod
    def gnutls_stamp_name(cls) -> str:
        """The GnuTLS stamp of a build from the pinned source with this
        checkout's patches/gnutls: the cksum of every file there, in byte
        order of their paths, as _samba4x.sh computes it."""
        pins = cls.dependency_pins()
        patches = REPO_ROOT / "build/patches/gnutls"
        paths = sorted((path for path in patches.rglob("*") if path.is_file()),
                       key=lambda path: path.relative_to(patches).as_posix().encode())
        data = b"".join(path.read_bytes() for path in paths)
        crc, size = subprocess.run(["cksum"], input=data, capture_output=True, check=True).stdout.split()
        return (f".stamp-gnutls-{pins['GNUTLS_VERSION']}-{pins['GNUTLS_SHA256']}"
                f"-system-nettle-oaep-no-thread-local-{crc.decode()}-{size.decode()}")

    @classmethod
    def dependency_pins(cls) -> dict[str, str]:
        """The dependency versions and source hashes build/env.sh pins."""
        if cls._dependency_pins is None:
            names = [
                f"{dep}_{field}"
                for dep in ("NETTLE", "LIBTASN1", "GNUTLS")
                for field in ("VERSION", "SHA256")
            ]
            result = subprocess.run(
                [
                    "sh",
                    "-c",
                    '. "$1"; shift; for name in "$@"; do eval "printf \'%s=%s\\n\' $name \\$SAMBA4X_$name"; done',
                    "sh",
                    str(REPO_ROOT / "build/env.sh"),
                    *names,
                ],
                env=dict(os.environ, TC_ENV_FILE="/dev/null"),
                check=True,
                capture_output=True,
                text=True,
            )
            cls._dependency_pins = dict(line.split("=", 1) for line in result.stdout.splitlines())
        return cls._dependency_pins

    def prepare_fake_netbsd_inputs(self, root: Path, *, lane: str) -> dict[str, Path]:
        out = root / f"out-{lane}"
        build_src = root / f"netbsd-src-{lane}"
        samba_src = root / f"samba-src-{lane}"
        samba_build = root / f"samba-build-{lane}"
        samba_stage = root / f"samba-stage-{lane}"
        obj = out / "obj"
        sysroot = obj / "destdir.evbarm"

        if lane == "netbsd4be":
            triple = "armeb--netbsdelf"
            gmp_arch = "armeb"
        elif lane == "netbsd4le":
            triple = "arm--netbsdelf"
            gmp_arch = "arm"
        else:
            triple = "arm--netbsdelf"
            gmp_arch = "earm"

        self.prepare_fake_toolchain(out, triple)
        self.prepare_fake_samba_source(samba_src)
        self.make_file(sysroot / "usr" / "include" / "zlib.h")
        self.make_file(sysroot / "usr" / "lib" / "libz.a")
        self.make_file(obj / "external" / "lgpl3" / "gmp" / "lib" / "libgmp" / "libgmp.a")
        self.make_file(build_src / "external" / "lgpl3" / "gmp" / "lib" / "libgmp" / "arch" / gmp_arch / "gmp.h")

        deps = samba_build / "deps"
        pins = self.dependency_pins()
        # The NetBSD 6 lane's nettle has its ARMv6 assembly, NetBSD 4 LE's its
        # ARMv5 assembly, and NetBSD 4 BE's the C code.
        nettle = {"netbsd7": "-system-gmp-armv6-asm", "netbsd4le": "-system-gmp-armv5-asm"}.get(lane, "-system-gmp")
        self.make_file(deps / f".stamp-nettle-{pins['NETTLE_VERSION']}-{pins['NETTLE_SHA256']}{nettle}")
        self.make_file(deps / "lib" / "libnettle.a")
        self.make_file(deps / "lib" / "libhogweed.a")
        self.make_file(deps / f".stamp-libtasn1-{pins['LIBTASN1_VERSION']}-{pins['LIBTASN1_SHA256']}")
        self.make_file(deps / "lib" / "libtasn1.a")
        self.make_file(deps / self.gnutls_stamp_name())
        self.make_file(deps / "lib" / "libgnutls.a")
        self.make_file(deps / "lib" / "pkgconfig" / "gnutls.pc", "Libs: -L${libdir} -lgnutls\n")

        return {
            "out": out,
            "build_src": build_src,
            "samba_src": samba_src,
            "samba_build": samba_build,
            "samba_stage": samba_stage,
        }

    def env_for_lane(self, root: Path, lane: str, capture: Path) -> dict[str, str]:
        paths = self.prepare_fake_netbsd_inputs(root, lane=lane)
        env = os.environ.copy()
        env.update(
            {
                "TC_ENV_FILE": "/dev/null",
                "PYTHON3": sys.executable,
                "TEST_CONFIGURE_ARGS": str(capture),
                "BUILD_SRC": str(paths["build_src"]),
                "BUILD_OUT": str(paths["out"]),
                "SAMBA4X_NETBSD7_SRC_DIR": str(paths["samba_src"]),
                "SAMBA4X_NETBSD7_WORK": str(root / "work-netbsd7"),
                "SAMBA4X_NETBSD7_BUILD": str(paths["samba_build"]),
                "SAMBA4X_NETBSD7_STAGE": str(paths["samba_stage"]),
                "SAMBA4X_NETBSD7_LOG": str(root / "samba4x-netbsd7.log"),
                "SAMBA4X_NETBSD4LE_SRC_DIR": str(paths["samba_src"]),
                "SAMBA4X_NETBSD4LE_WORK": str(root / "work-netbsd4le"),
                "SAMBA4X_NETBSD4LE_BUILD": str(paths["samba_build"]),
                "SAMBA4X_NETBSD4LE_STAGE": str(paths["samba_stage"]),
                "SAMBA4X_NETBSD4LE_LOG": str(root / "samba4x-netbsd4le.log"),
                "SAMBA4X_NETBSD4BE_SRC_DIR": str(paths["samba_src"]),
                "SAMBA4X_NETBSD4BE_WORK": str(root / "work-netbsd4be"),
                "SAMBA4X_NETBSD4BE_BUILD": str(paths["samba_build"]),
                "SAMBA4X_NETBSD4BE_STAGE": str(paths["samba_stage"]),
                "SAMBA4X_NETBSD4BE_LOG": str(root / "samba4x-netbsd4be.log"),
            }
        )
        return env

    def run_wrapper(self, wrapper: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        # A lane run starts ~400 processes for ~2.5 s of CPU; on a loaded host
        # it took up to 77 s (2026-10-06). The limit only stops a hung wrapper.
        return subprocess.run(
            ["/bin/sh", str(REPO_ROOT / "build" / wrapper)],
            cwd=REPO_ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=300,
        )

    def configure_args(self, capture: Path) -> list[str]:
        return capture.read_text().splitlines()

    def cross_answer_arg(self, args: list[str]) -> str:
        matches = [arg for arg in args if arg.startswith("--cross-answers=")]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def cross_execute_args(self, args: list[str]) -> list[str]:
        return [arg for arg in args if arg.startswith("--cross-execute=")]

    def test_default_build_uses_cross_answers_without_cross_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            cross_exec_capture = root / "cross-exec-args.txt"
            cross_exec = root / "cross-exec.sh"
            self.make_fake_cross_execute(cross_exec)
            env = self.env_for_lane(root, "netbsd7", capture)
            env["SAMBA4X_CROSS_EXECUTE"] = str(cross_exec)
            env["TEST_CROSS_EXEC_ARGS"] = str(cross_exec_capture)

            result = self.run_wrapper("samba4x.sh", env)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            args = self.configure_args(capture)
            self.assertIn("--cross-compile", args)
            self.assertIn("--disable-pthread", args)
            self.assertIn("--disable-pthreadpool", args)
            self.assertIn("--disable-tdb-mutex-locking", args)
            self.assertIn(
                "--with-static-modules="
                "vfs_catia,vfs_fruit,vfs_streams_xattr,vfs_xattr_tdb,vfs_acl_xattr,vfs_aio_fork",
                args,
            )
            self.assertEqual(self.cross_execute_args(args), [])
            cross_answers = self.cross_answer_arg(args)
            self.assertTrue(cross_answers.endswith(f"/samba4x-{SAMBA_VERSION}-netbsd7.answers"))
            self.assertFalse(cross_exec_capture.exists())

    def test_dependency_built_from_the_pinned_source_is_reused_without_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            curl_capture = root / "curl-args.txt"
            env = self.env_for_lane(root, "netbsd7", root / "configure-args.txt")
            env["TEST_CURL_ARGS"] = str(curl_capture)

            result = self.run_wrapper("samba4x.sh", env)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            log = Path(env["SAMBA4X_NETBSD7_LOG"]).read_text()
            pins = self.dependency_pins()
            for name, key in (("nettle", "NETTLE"), ("libtasn1", "LIBTASN1"), ("GnuTLS", "GNUTLS")):
                self.assertIn(f"{name} {pins[key + '_VERSION']} already built.", log)
            self.assertFalse(curl_capture.exists())

    def test_dependency_built_without_the_pinned_hash_is_not_reused(self) -> None:
        pins = self.dependency_pins()
        version = pins["LIBTASN1_VERSION"]
        for case, stamp in (
            ("pre-pin stamp", f".stamp-libtasn1-{version}"),
            ("other hash", f".stamp-libtasn1-{version}-{'0' * 64}"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                capture = root / "configure-args.txt"
                curl_capture = root / "curl-args.txt"
                env = self.env_for_lane(root, "netbsd7", capture)
                env["TEST_CURL_ARGS"] = str(curl_capture)
                deps = root / "samba-build-netbsd7" / "deps"
                (deps / f".stamp-libtasn1-{version}-{pins['LIBTASN1_SHA256']}").unlink()
                self.make_file(deps / stamp)
                # The compiled library is still there; only the source it came
                # from no longer matches the pin.
                self.assertTrue((deps / "lib" / "libtasn1.a").is_file())
                archive = root / "samba-build-netbsd7" / "distfiles" / f"libtasn1-{version}.tar.gz"
                self.make_file(archive, "not the pinned libtasn1 source\n")

                result = self.run_wrapper("samba4x.sh", env)

                self.assertNotEqual(result.returncode, 0)
                output = result.stdout + result.stderr + Path(env["SAMBA4X_NETBSD7_LOG"]).read_text()
                self.assertNotIn("libtasn1 4.20.0 already built.", output)
                self.assertIn(f"SHA-256 mismatch for {archive}", output)
                self.assertIn(f"expected {pins['LIBTASN1_SHA256']}", output)
                self.assertFalse(curl_capture.exists())
                self.assertFalse(capture.exists())

    def test_dependency_rebuild_downloads_a_missing_source_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            curl_capture = root / "curl-args.txt"
            env = self.env_for_lane(root, "netbsd7", capture)
            env["TEST_CURL_ARGS"] = str(curl_capture)
            pins = self.dependency_pins()
            deps = root / "samba-build-netbsd7" / "deps"
            (deps / f".stamp-libtasn1-{pins['LIBTASN1_VERSION']}-{pins['LIBTASN1_SHA256']}").unlink()
            self.make_file(deps / f".stamp-libtasn1-{pins['LIBTASN1_VERSION']}")

            result = self.run_wrapper("samba4x.sh", env)

            self.assertNotEqual(result.returncode, 0)
            calls = curl_capture.read_text().splitlines()
            self.assertEqual(len(calls), 1)
            self.assertIn(f"libtasn1-{pins['LIBTASN1_VERSION']}.tar.gz", calls[0])
            self.assertFalse(capture.exists())

    def test_gnutls_built_with_other_patches_is_rebuilt(self) -> None:
        # A library built before a patch changed, or without the patches'
        # checksum in its stamp, is not reused: the build fetches the source.
        pins = self.dependency_pins()
        for case, stamp in (
            ("stamp without the patch checksum",
             f".stamp-gnutls-{pins['GNUTLS_VERSION']}-{pins['GNUTLS_SHA256']}-system-nettle-oaep-no-thread-local"),
            ("other patches", self.gnutls_stamp_name().rsplit("-", 2)[0] + "-1-1"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                curl_capture = root / "curl-args.txt"
                env = self.env_for_lane(root, "netbsd7", root / "configure-args.txt")
                env["TEST_CURL_ARGS"] = str(curl_capture)
                deps = root / "samba-build-netbsd7" / "deps"
                (deps / self.gnutls_stamp_name()).unlink()
                self.make_file(deps / stamp)

                result = self.run_wrapper("samba4x.sh", env)

                self.assertNotEqual(result.returncode, 0)
                output = result.stdout + result.stderr + Path(env["SAMBA4X_NETBSD7_LOG"]).read_text()
                self.assertNotIn(f"GnuTLS {pins['GNUTLS_VERSION']} already built.", output)
                calls = curl_capture.read_text().splitlines()
                self.assertEqual(len(calls), 1)
                self.assertIn(f"gnutls-{pins['GNUTLS_VERSION']}.tar.xz", calls[0])
                # The stale stamp went with the library it described.
                self.assertFalse((deps / stamp).exists())

    def test_gnutls_stamp_covers_every_file_of_its_patch_directory(self) -> None:
        # patch_apply_series also applies a series line with no description,
        # and patch_copy_overlay copies an overlay directory: a change to any
        # file there must rebuild the library.
        pins = self.dependency_pins()
        patch = "0001-netbsd-no-pthread-gnutls.patch"
        changes = {
            "nothing": lambda d: None,
            "a byte of a patch": lambda d: (d / patch).write_bytes((d / patch).read_bytes() + b"\n"),
            "a series line without a description": lambda d: (
                (d / "0002-bare.patch").write_text(""),
                (d / "series").write_text((d / "series").read_text() + "0002-bare.patch\n")),
            "an overlay file": lambda d: ((d / "overlay").mkdir(), (d / "overlay/new.c").write_text("new")),
        }
        for case, change in changes.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.env_for_lane(root, "netbsd7", root / "configure-args.txt")
                env["TEST_CURL_ARGS"] = str(root / "curl-args.txt")
                env["GNUTLS_PATCH_DIR"] = str(root / "gnutls-patches")
                shutil.copytree(REPO_ROOT / "build/patches/gnutls", env["GNUTLS_PATCH_DIR"])
                change(Path(env["GNUTLS_PATCH_DIR"]))

                result = self.run_wrapper("samba4x.sh", env)

                output = result.stdout + result.stderr + Path(env["SAMBA4X_NETBSD7_LOG"]).read_text()
                built = f"GnuTLS {pins['GNUTLS_VERSION']} already built."
                self.assertEqual(built in output, case == "nothing", output[-400:])

    def test_appliance_lanes_enable_private_kernel_workarounds(self) -> None:
        for wrapper, lane, log_name in (
            ("samba4x.sh", "netbsd7", "SAMBA4X_NETBSD7_LOG"),
            ("samba4xoldle.sh", "netbsd4le", "SAMBA4X_NETBSD4LE_LOG"),
            ("samba4xoldbe.sh", "netbsd4be", "SAMBA4X_NETBSD4BE_LOG"),
        ):
            with self.subTest(lane=lane), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.env_for_lane(root, lane, root / "configure-args.txt")

                result = self.run_wrapper(wrapper, env)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                log = Path(env[log_name]).read_text().splitlines()
                for variable in ("CFLAGS=", "CPPFLAGS="):
                    line = next(item for item in log if item.startswith(variable))
                    self.assertIn("-DTC_AIRPORT_NATIVE_XATTR_SYSCALLS=1", line)
                    self.assertIn("-DTC_SAMBA4X_APPLIANCE=1", line)

    def fake_nettle_archive(self, root: Path, lane: str, env: dict[str, str]) -> Path:
        """A nettle source archive whose configure records its arguments; the
        pin is moved to its hash, since nothing else can match the real one."""
        version = self.dependency_pins()["NETTLE_VERSION"]
        source = root / "nettle-src" / f"nettle-{version}"
        self.make_executable(source / "configure", textwrap.dedent("""\
            #!/bin/sh
            printf "%s\\n" "$@" "ASM_FLAGS=$ASM_FLAGS" > "$TEST_NETTLE_CONFIGURE_ARGS"
            # The routines configure picks are linked into the build directory.
            case "$1" in
                --host=armv[67]-*) [ -n "$TEST_NETTLE_NO_V6" ] || : > sha256-compress-n.asm ;;
                --host=armv4-*)
                    case " $* " in
                        *" --enable-assembler "*)
                            [ -n "$TEST_NETTLE_NO_V5" ] || { echo aes > aes-encrypt-internal.asm; echo xor > memxor.asm; } ;;
                    esac ;;
            esac
            printf 'M4 = %s\\n' "${TEST_NETTLE_M4-}" > config.make
            """))
        build = root / f"samba-build-{lane}"
        archive = build / "distfiles" / f"nettle-{version}.tar.gz"
        archive.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["tar", "-czf", str(archive), "-C", str(source.parent), source.name], check=True,
                       env=dict(os.environ, COPYFILE_DISABLE="1"))
        tools = root / f"out-{lane}" / "tools" / "bin"
        self.make_executable(tools / "gmake", "#!/bin/sh\nexit 0\n")
        # m4 passes the routine through; the NetBSD 6 toolchain's as and
        # objcopy record each call and write their output.
        self.make_executable(root / "m4", '#!/bin/sh\nfor f in "$@"; do last=$f; done\ncat "$last"\n')
        newer = root / "out-netbsd6-tools" / "tools" / "bin"
        self.make_executable(newer / "armv4--netbsdelf-eabi-as",
                             '#!/bin/sh\nprintf "as %s\\n" "$*" >> "$TEST_NETTLE_ASM_LOG"\n'
                             'while [ $# -gt 0 ]; do [ "$1" = -o ] && { shift; out=$1; }; shift; done\n'
                             'echo eabi > "$out"\n')
        self.make_executable(newer / "armv4--netbsdelf-eabi-objcopy",
                             '#!/bin/sh\nprintf "objcopy %s\\n" "$*" >> "$TEST_NETTLE_ASM_LOG"\ncp "$3" "$4"\n')
        env["NETBSD7_OUT"] = str(newer.parent.parent)
        env["TEST_NETTLE_M4"] = str(root / "m4")
        env["TEST_NETTLE_ASM_LOG"] = str(root / "nettle-asm.log")
        env["SAMBA4X_NETTLE_SHA256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
        env["TEST_NETTLE_CONFIGURE_ARGS"] = str(root / "nettle-configure-args.txt")
        return build / "deps"

    def test_each_lane_builds_nettle_with_the_assembly_its_cpu_runs(self) -> None:
        asm = ["--enable-assembler", "--disable-fat", "--disable-arm-neon"]
        for wrapper, lane, host, assembler, asm_flags, suffix in (
            ("samba4x.sh", "netbsd7", "armv7-unknown-netbsd7.2", asm, "-march=armv6", "-system-gmp-armv6-asm"),
            ("samba4xoldle.sh", "netbsd4le", "armv4-unknown-netbsd4.0", asm, "", "-system-gmp-armv5-asm"),
            ("samba4xoldbe.sh", "netbsd4be", "armeb-unknown-netbsd4.0", ["--disable-assembler"], "", "-system-gmp"),
        ):
            with self.subTest(lane=lane), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.env_for_lane(root, lane, root / "configure-args.txt")
                deps = self.fake_nettle_archive(root, lane, env)
                version = self.dependency_pins()["NETTLE_VERSION"]
                # A library built before this change: C code only. Its stamp
                # must not stand for the assembly build.
                for old in deps.glob(".stamp-nettle-*"):
                    old.unlink()
                if lane != "netbsd4be":
                    self.make_file(deps / f".stamp-nettle-{version}-{env['SAMBA4X_NETTLE_SHA256']}-system-gmp")

                result = self.run_wrapper(wrapper, env)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                args = Path(env["TEST_NETTLE_CONFIGURE_ARGS"]).read_text().splitlines()
                self.assertEqual(args[0], f"--host={host}")
                # The C code keeps the lane's flags; only the NetBSD 6
                # assembler gets ARMv6.
                self.assertEqual(args[-1], f"ASM_FLAGS={asm_flags}")
                self.assertEqual(args[-1 - len(assembler):-1], assembler)
                self.assertTrue((deps / f".stamp-nettle-{version}-{env['SAMBA4X_NETTLE_SHA256']}{suffix}").is_file())
                calls = Path(env["TEST_NETTLE_ASM_LOG"])
                if lane != "netbsd4le":
                    # Only NetBSD 4 LE needs the newer assembler.
                    self.assertFalse(calls.exists())
                    continue
                # Each ARMv5 routine goes through m4 and the NetBSD 6 gas as
                # GNU (old) ABI ARMv5TE, then loses .ARM.attributes; the object
                # left is the one gmake links.
                build = root / "samba-build-netbsd4le" / f"nettle-{version}"
                lines = calls.read_text().splitlines()
                for routine, text in (("aes-encrypt-internal", "aes"), ("memxor", "xor")):
                    self.assertIn(f"as -meabi=gnu -march=armv5te -mfloat-abi=soft -o {routine}.eabi.o {routine}.s", lines)
                    self.assertIn(f"objcopy -R .ARM.attributes {routine}.eabi.o {routine}.o", lines)
                    self.assertEqual((build / f"{routine}.s").read_text(), text + "\n")
                    self.assertTrue((build / f"{routine}.o").is_file())
                    self.assertFalse((build / f"{routine}.eabi.o").exists())

    def test_a_nettle_build_retires_the_other_variants_stamp(self) -> None:
        # The C and assembly builds install into one deps/lib. A stamp left
        # by the other variant would make a later build reuse libraries that
        # are no longer the ones it names.
        for wrapper, lane, other, own in (
            ("samba4x.sh", "netbsd7", "-system-gmp", "-system-gmp-armv6-asm"),
            ("samba4xoldle.sh", "netbsd4le", "-system-gmp", "-system-gmp-armv5-asm"),
            ("samba4xoldbe.sh", "netbsd4be", "-system-gmp-armv5-asm", "-system-gmp"),
        ):
            with self.subTest(lane=lane), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.env_for_lane(root, lane, root / "configure-args.txt")
                deps = self.fake_nettle_archive(root, lane, env)
                for old in deps.glob(".stamp-nettle-*"):
                    old.unlink()
                version = self.dependency_pins()["NETTLE_VERSION"]
                stamp = f".stamp-nettle-{version}-{env['SAMBA4X_NETTLE_SHA256']}"
                self.make_file(deps / (stamp + other))

                result = self.run_wrapper(wrapper, env)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(sorted(p.name for p in deps.glob(".stamp-nettle-*")), [stamp + own])

    def test_netbsd6_nettle_host_is_armv7_whatever_the_lane_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.env_for_lane(root, "netbsd7", root / "configure-args.txt")
            deps = self.fake_nettle_archive(root, "netbsd7", env)
            for old in deps.glob(".stamp-nettle-*"):
                old.unlink()
            env["SAMBA4X_HOST_ALIAS"] = "arm-unknown-netbsd7.2"

            result = self.run_wrapper("samba4x.sh", env)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            args = Path(env["TEST_NETTLE_CONFIGURE_ARGS"]).read_text().splitlines()
            self.assertEqual(args[0], "--host=armv7-unknown-netbsd7.2")

    def test_netbsd6_nettle_without_its_armv6_assembly_stops_the_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            env = self.env_for_lane(root, "netbsd7", capture)
            deps = self.fake_nettle_archive(root, "netbsd7", env)
            for old in deps.glob(".stamp-nettle-*"):
                old.unlink()
            env["TEST_NETTLE_NO_V6"] = "1"

            result = self.run_wrapper("samba4x.sh", env)

            self.assertNotEqual(result.returncode, 0)
            log = Path(env["SAMBA4X_NETBSD7_LOG"]).read_text()
            self.assertIn("nettle configure did not select its ARMv6 assembly", result.stdout + result.stderr + log)
            self.assertFalse(list(deps.glob(".stamp-nettle-*")))
            self.assertFalse(capture.exists())

    def test_netbsd4le_nettle_without_its_armv5_assembly_stops_the_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.env_for_lane(root, "netbsd4le", root / "configure-args.txt")
            deps = self.fake_nettle_archive(root, "netbsd4le", env)
            for old in deps.glob(".stamp-nettle-*"):
                old.unlink()
            env["TEST_NETTLE_NO_V5"] = "1"

            result = self.run_wrapper("samba4xoldle.sh", env)

            self.assertNotEqual(result.returncode, 0)
            log = Path(env["SAMBA4X_NETBSD4LE_LOG"]).read_text()
            self.assertIn("nettle configure did not select its ARMv5 assembly", result.stdout + result.stderr + log)
            self.assertFalse(list(deps.glob(".stamp-nettle-*")))
            self.assertFalse(Path(env["TEST_NETTLE_ASM_LOG"]).exists())

    def test_netbsd4le_nettle_without_m4_stops_the_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.env_for_lane(root, "netbsd4le", root / "configure-args.txt")
            deps = self.fake_nettle_archive(root, "netbsd4le", env)
            for old in deps.glob(".stamp-nettle-*"):
                old.unlink()
            env["TEST_NETTLE_M4"] = ""

            result = self.run_wrapper("samba4xoldle.sh", env)

            self.assertNotEqual(result.returncode, 0)
            log = Path(env["SAMBA4X_NETBSD4LE_LOG"]).read_text()
            self.assertIn("nettle's config.make names no m4", result.stdout + result.stderr + log)
            self.assertFalse(Path(env["TEST_NETTLE_ASM_LOG"]).exists())
            self.assertFalse(list(deps.glob(".stamp-nettle-*")))

    def test_netbsd4le_nettle_needs_the_netbsd6_assembler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.env_for_lane(root, "netbsd4le", root / "configure-args.txt")
            deps = self.fake_nettle_archive(root, "netbsd4le", env)
            for old in deps.glob(".stamp-nettle-*"):
                old.unlink()
            env["NETBSD7_OUT"] = str(root / "no-netbsd6-toolchain")

            result = self.run_wrapper("samba4xoldle.sh", env)

            self.assertNotEqual(result.returncode, 0)
            log = Path(env["SAMBA4X_NETBSD4LE_LOG"]).read_text()
            self.assertIn("needs the NetBSD 6 toolchain's as and objcopy", result.stdout + result.stderr + log)
            # It stops before configure, and the old libraries keep no stamp.
            self.assertFalse(Path(env["TEST_NETTLE_CONFIGURE_ARGS"]).exists())
            self.assertFalse(list(deps.glob(".stamp-nettle-*")))

    def test_every_lane_requires_the_stack_protector_and_fortify(self) -> None:
        # Samba's configure adds both together; on NetBSD 4 its check failed
        # for an unrelated reason (GCC 4.1 and test files without a final
        # newline, patch 0073) and the lane silently built without either.
        for wrapper, lane in (("samba4x.sh", "netbsd7"), ("samba4xoldle.sh", "netbsd4le"),
                              ("samba4xoldbe.sh", "netbsd4be")):
            for case, cache, missing in (
                ("both", "EXTRA_CFLAGS = ['-fstack-protector', '-Wp,-U_FORTIFY_SOURCE,-D_FORTIFY_SOURCE=3']", None),
                ("no stack protector", "EXTRA_CFLAGS = ['-fPIC', '-Wp,-U_FORTIFY_SOURCE,-D_FORTIFY_SOURCE=3']",
                 "'-fstack-protector'"),
                ("no fortify", "EXTRA_CFLAGS = ['-fPIC', '-fstack-protector']", "-D_FORTIFY_SOURCE="),
                ("no EXTRA_CFLAGS", "", "'-fstack-protector'"),
            ):
                with self.subTest(lane=lane, case=case), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    env = self.env_for_lane(root, lane, root / "configure-args.txt")
                    env["TEST_CONFIGURE_CACHE"] = cache
                    targets = root / "waf-targets.txt"
                    env["TEST_WAF_TARGETS"] = str(targets)

                    result = self.run_wrapper(wrapper, env)

                    output = result.stdout + result.stderr + Path(env[f"SAMBA4X_{lane.upper()}_LOG"]).read_text()
                    if missing is None:
                        self.assertEqual(result.returncode, 0, output)
                        self.assertIn("smbd/smbd", targets.read_text())
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(f"configure did not enable {missing} (EXTRA_CFLAGS)", output)
                        self.assertFalse(targets.exists())

    def test_netbsd4_static_links_keep_the_netbsd_notes(self) -> None:
        for wrapper, lane in (("samba4xoldle.sh", "netbsd4le"), ("samba4xoldbe.sh", "netbsd4be")):
            with self.subTest(lane=lane), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.env_for_lane(root, lane, root / "configure-args.txt")
                env["SAMBA4X_BUILD_REGRESSION_TESTS"] = "1"

                result = self.run_wrapper(wrapper, env)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                build = Path(env[f"SAMBA4X_{lane.upper()}_BUILD"])
                self.assertIn("KEEP(*(.note.netbsd.pax))", (build / "netbsd4-keep-notes.ld").read_text())
                log = Path(env[f"SAMBA4X_{lane.upper()}_LOG"]).read_text().splitlines()
                for name in ("SAMBA4X_FINAL_LINKFLAGS=", "TC_STATIC_LINKFLAGS="):
                    flags = next(line for line in log if line.startswith(name))
                    self.assertIn("'-Wl,--gc-sections'", flags)
                    self.assertIn(f"'-Wl,-T,{build}/netbsd4-keep-notes.ld', '{build}/netbsd4-notes.o'", flags)
                self.assertIn("smbd: NetBSD note sections are present", "\n".join(log))

    def test_netbsd4_smbd_without_the_notes_is_not_staged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.env_for_lane(root, "netbsd4le", root / "configure-args.txt")
            headers = root / "headers.txt"
            headers.write_text("  0 .note.netbsd.ident 00000018\n  1 .text 00047000\n")
            env["TEST_OBJDUMP_HEADERS"] = str(headers)

            result = self.run_wrapper("samba4xoldle.sh", env)

            self.assertNotEqual(result.returncode, 0)
            log = Path(env["SAMBA4X_NETBSD4LE_LOG"]).read_text()
            self.assertIn("smbd: missing .note.netbsd.pax", log)
            self.assertFalse((Path(env["SAMBA4X_NETBSD4LE_STAGE"]) / "sbin" / "smbd.stripped").exists())

    def test_generation_helper_starts_from_fresh_seed_and_ignores_stale_answers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            seed_capture = root / "seed-before-configure.answers"
            output_dir = root / "generated"
            cross_exec_capture = root / "cross-exec-args.txt"
            cross_exec = root / "cross-exec.sh"
            stale_answers = root / "stale.answers"
            stale_answers.write_text(
                "Checking stale tracked answer: CARRIED-FORWARD\n"
                "Checking whether the realpath function allows a NULL argument: OK\n"
            )
            self.make_fake_cross_execute(cross_exec)
            env = self.env_for_lane(root, "netbsd4be", capture)
            env.update(
                {
                    "SAMBA4X_CROSS_ANSWERS": str(stale_answers),
                    "SAMBA4X_CROSS_EXECUTE": str(cross_exec),
                    "SAMBA4X_GENERATED_CROSS_ANSWERS_DIR": str(output_dir),
                    "TEST_CONFIGURE_WRITES_ANSWERS": "1",
                    "TEST_REALPATH_ANSWER": "NO",
                    "TEST_SEED_CAPTURE": str(seed_capture),
                    "TEST_CROSS_EXEC_ARGS": str(cross_exec_capture),
                    "TEST_CROSS_EXEC_RC": "1",
                }
            )

            result = self.run_wrapper("generate-samba4x-cross-answers-oldbe.sh", env)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            args = self.configure_args(capture)
            self.assertIn("--disable-pthread", args)
            self.assertIn("--disable-pthreadpool", args)
            self.assertIn("--disable-tdb-mutex-locking", args)
            cross_answers = self.cross_answer_arg(args)
            self.assertTrue(cross_answers.endswith(f"/generated-samba4x-{SAMBA_VERSION}-netbsd4be.answers"))
            self.assertEqual(len(self.cross_execute_args(args)), 1)
            seed = seed_capture.read_text()
            self.assertIn('Checking uname sysname type: "NetBSD"', seed)
            self.assertNotIn("CARRIED-FORWARD", seed)
            generated = output_dir / f"samba4x-{SAMBA_VERSION}-netbsd4be.answers"
            generated_text = generated.read_text()
            self.assertIn("Checking whether the realpath function allows a NULL argument: NO", generated_text)
            self.assertNotIn("CARRIED-FORWARD", generated_text)
            self.assertTrue(cross_exec_capture.exists())

    def test_refresh_mode_is_generation_alias_with_cross_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            output_dir = root / "generated"
            cross_exec = root / "cross-exec.sh"
            self.make_fake_cross_execute(cross_exec)
            env = self.env_for_lane(root, "netbsd7", capture)
            env.update(
                {
                    "SAMBA4X_REFRESH_CROSS_ANSWERS": "1",
                    "SAMBA4X_CROSS_EXECUTE": str(cross_exec),
                    "SAMBA4X_GENERATED_CROSS_ANSWERS_DIR": str(output_dir),
                    "TEST_CONFIGURE_WRITES_ANSWERS": "1",
                    "TEST_REALPATH_ANSWER": "OK",
                    "TEST_CROSS_EXEC_RC": "0",
                }
            )

            result = self.run_wrapper("samba4x.sh", env)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            args = self.configure_args(capture)
            self.cross_answer_arg(args)
            self.assertEqual(len(self.cross_execute_args(args)), 1)
            self.assertTrue((output_dir / f"samba4x-{SAMBA_VERSION}-netbsd7.answers").exists())

    def test_lane_wrappers_select_their_default_cross_answer_files(self) -> None:
        cases = (
            ("samba4x.sh", "netbsd7", f"samba4x-{SAMBA_VERSION}-netbsd7.answers"),
            ("samba4xoldle.sh", "netbsd4le", f"samba4x-{SAMBA_VERSION}-netbsd4le.answers"),
            ("samba4xoldbe.sh", "netbsd4be", f"samba4x-{SAMBA_VERSION}-netbsd4be.answers"),
        )
        for wrapper, lane, expected in cases:
            with self.subTest(wrapper=wrapper):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    capture = root / "configure-args.txt"
                    env = self.env_for_lane(root, lane, capture)

                    result = self.run_wrapper(wrapper, env)

                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    args = self.configure_args(capture)
                    self.assertIn("--disable-pthread", args)
                    self.assertIn("--disable-pthreadpool", args)
                    self.assertIn("--disable-tdb-mutex-locking", args)
                    cross_answers = self.cross_answer_arg(args)
                    self.assertTrue(cross_answers.endswith(f"/{expected}"))

    def test_forbidden_pthread_config_defines_fail_before_build(self) -> None:
        symbols = (
            "HAVE_PTHREAD",
            "HAVE_PTHREAD_CREATE",
            "HAVE_PTHREAD_ATTR_INIT",
            "HAVE_LIBPTHREAD",
            "HAVE___THREAD",
            "WITH_PTHREADPOOL",
            "HAVE_ROBUST_MUTEXES",
            "HAVE_PTHREAD_MUTEXATTR_SETROBUST",
            "HAVE_PTHREAD_MUTEXATTR_SETROBUST_NP",
            "HAVE_DECL_PTHREAD_MUTEX_ROBUST",
            "HAVE_DECL_PTHREAD_MUTEX_ROBUST_NP",
            "HAVE_PTHREAD_MUTEX_CONSISTENT",
            "HAVE_PTHREAD_MUTEX_CONSISTENT_NP",
            "USE_TDB_MUTEX_LOCKING",
        )
        for symbol in symbols:
            with self.subTest(symbol=symbol):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    capture = root / "configure-args.txt"
                    targets = root / "waf-targets.txt"
                    env = self.env_for_lane(root, "netbsd7", capture)
                    env["TEST_CONFIGURE_DEFINE"] = f"#define {symbol} 1"
                    env["TEST_WAF_TARGETS"] = str(targets)

                    result = self.run_wrapper("samba4x.sh", env)

                    self.assertNotEqual(result.returncode, 0)
                    log = Path(env["SAMBA4X_NETBSD7_LOG"]).read_text()
                    self.assertIn(
                        f"unexpectedly defined {symbol}",
                        log,
                    )
                    self.assertFalse(targets.exists())

    def test_missing_generated_config_headers_fail_before_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            targets = root / "waf-targets.txt"
            env = self.env_for_lane(root, "netbsd7", capture)
            env["TEST_CONFIGURE_NO_HEADERS"] = "1"
            env["TEST_WAF_TARGETS"] = str(targets)

            result = self.run_wrapper("samba4x.sh", env)

            self.assertNotEqual(result.returncode, 0)
            log = Path(env["SAMBA4X_NETBSD7_LOG"]).read_text()
            self.assertIn("generated no config.h files", log)
            self.assertFalse(targets.exists())

    def test_target_unsafe_probes_are_cleared_and_interface_probes_kept(self) -> None:
        # The VM's libc process-title, backtrace and fallocate must not reach
        # the appliance build. Interface probes stay as configure found them:
        # patch 0043 reads interfaces from routing messages on every lane.
        cleared = ("HAVE_POSIX_FALLOCATE", "HAVE_SETPROCTITLE", "HAVE_BACKTRACE")
        kept = ("HAVE_GETIFADDRS", "HAVE_FREEIFADDRS", "HAVE_IFACE_GETIFADDRS")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.env_for_lane(root, "netbsd7", root / "configure-args.txt")
            env["TEST_CONFIGURE_DEFINE"] = "\n".join(f"#define {symbol} 1" for symbol in cleared + kept)

            result = self.run_wrapper("samba4x.sh", env)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            src = Path(env["SAMBA4X_NETBSD7_SRC_DIR"]) / "bin"
            cache = (src / "c4che" / "default.py").read_text()
            for header in ("include", "source3/include", "source4/include"):
                lines = (src / "default" / header / "config.h").read_text().splitlines()
                for symbol in cleared:
                    self.assertIn(f"/* #undef {symbol} */", lines)
                for symbol in kept:
                    self.assertIn(f"#define {symbol} 1", lines)
            for symbol in cleared:
                self.assertIn(f"{symbol} = ()", cache)
            for symbol in kept + ("HAVE_IFACE_IFCONF",):
                self.assertNotIn(symbol, cache)

    def test_smbd_map_must_be_present_identify_smbd_and_omit_pthread(self) -> None:
        cases = (
            ("missing", None, "1", "missing or empty"),
            ("empty", "", "0", "missing or empty"),
            (
                "wrong-output",
                "OUTPUT(bin/default/testprog elf32-littlearm)\n",
                "0",
                "does not identify the smbd output",
            ),
            (
                "pthread",
                "OUTPUT(bin/default/source3/smbd/smbd elf32-littlearm)\n"
                "/sysroot/usr/lib/libpthread.a(pthread.o)\n",
                "0",
                "contains libpthread.a",
            ),
        )
        for name, map_content, skip_map, expected in cases:
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    capture = root / "configure-args.txt"
                    env = self.env_for_lane(root, "netbsd7", capture)
                    env["TEST_SKIP_MAP"] = skip_map
                    if map_content is not None:
                        env["TEST_MAP_CONTENT"] = map_content
                    if name == "missing":
                        stale_map = (
                            Path(env["SAMBA4X_NETBSD7_BUILD"])
                            / "smbd-link.map"
                        )
                        self.make_file(
                            stale_map,
                            "OUTPUT(bin/default/source3/smbd/smbd elf32-littlearm)\n",
                        )

                    result = self.run_wrapper("samba4x.sh", env)

                    self.assertNotEqual(result.returncode, 0)
                    log = Path(env["SAMBA4X_NETBSD7_LOG"]).read_text()
                    self.assertIn(expected, log)

    def test_regression_drivers_are_offline_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            targets = root / "waf-targets.txt"
            cross_exec_capture = root / "cross-exec-args.txt"
            cross_exec = root / "cross-exec.sh"
            self.make_fake_cross_execute(cross_exec)
            env = self.env_for_lane(root, "netbsd7", capture)
            env.update(
                {
                    "TEST_WAF_TARGETS": str(targets),
                    "SAMBA4X_CROSS_EXECUTE": str(cross_exec),
                    "TEST_CROSS_EXEC_ARGS": str(cross_exec_capture),
                }
            )

            result = self.run_wrapper("samba4x.sh", env)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(targets.read_text().splitlines(), ["smbd/smbd"])
            self.assertIn(
                "--nonshared-binary=smbd/smbd,tc_xattr_hfs_migrate",
                self.configure_args(capture),
            )
            self.assertFalse(cross_exec_capture.exists())

    def test_regression_build_links_every_driver_static_without_the_smbd_map(self) -> None:
        from tests.samba.run import TARGETS

        for wrapper, lane in (("samba4x.sh", "netbsd7"),
                              ("samba4xoldle.sh", "netbsd4le"),
                              ("samba4xoldbe.sh", "netbsd4be")):
            with self.subTest(lane=lane), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                capture = root / "configure-args.txt"
                targets = root / "waf-targets.txt"
                cross_exec_capture = root / "cross-exec-args.txt"
                cross_exec = root / "cross-exec.sh"
                self.make_fake_cross_execute(cross_exec)
                env = self.env_for_lane(root, lane, capture)
                env.update(
                    {
                        "TEST_WAF_TARGETS": str(targets),
                        "SAMBA4X_CROSS_EXECUTE": str(cross_exec),
                        "TEST_CROSS_EXEC_ARGS": str(cross_exec_capture),
                        "SAMBA4X_BUILD_REGRESSION_TESTS": "1",
                    }
                )

                result = self.run_wrapper(wrapper, env)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                # Every driver the runner executes is built, static, and
                # stripped for upload; compile-only never runs a device test.
                self.assertEqual(targets.read_text().splitlines(), [*TARGETS, "smbd/smbd"])
                self.assertIn(
                    "--nonshared-binary=smbd/smbd,tc_xattr_hfs_migrate," + ",".join(TARGETS),
                    self.configure_args(capture),
                )
                modules = Path(env[f"SAMBA4X_{lane.upper()}_SRC_DIR"]) / "bin/default/source3/modules"
                for target in TARGETS:
                    self.assertTrue((modules / (target + ".stripped")).is_file(), target)
                self.assertFalse(cross_exec_capture.exists())
                # Only smbd's link writes the map the staging check reads.
                log = Path(env[f"SAMBA4X_{lane.upper()}_LOG"]).read_text().splitlines()
                tc_flags = next(line for line in log if line.startswith("TC_STATIC_LINKFLAGS="))
                smbd_flags = next(line for line in log if line.startswith("SAMBA4X_FINAL_LINKFLAGS="))
                self.assertIn("-static", tc_flags)
                self.assertNotIn("-Map=", tc_flags)
                self.assertIn("-Map=", smbd_flags)
                # Patch 0070's fork repair: NetBSD 6 only, on the final static
                # links only. configure links its probes with LDFLAGS, and a
                # probe calling fork or mmap must not see the wrappers.
                ldflags = next(line for line in log if line.startswith("LDFLAGS="))
                cflags = next(line for line in log if line.startswith("CFLAGS="))
                self.assertNotIn("--wrap=", ldflags)
                for flags in (tc_flags, smbd_flags):
                    for name in ("fork", "_fork", "mmap", "_mmap", "munmap", "mremap", "mprotect"):
                        self.assertEqual(f"--wrap={name}'" in flags, lane == "netbsd7", (lane, name, flags))
                self.assertEqual("-DTC_FORK_REPAIR=1" in cflags, lane == "netbsd7")
                # NetBSD 6 keeps times past 2038 (64-bit time_t); NetBSD 4 lanes
                # keep Samba's INT32_MAX cap, the limit of their 32-bit time_t.
                cppflags = next(line for line in log if line.startswith("CPPFLAGS="))
                for flags in (cflags, cppflags):
                    self.assertEqual(flags.count("-DTIME_T_MAX=253402300799LL"), 1 if lane == "netbsd7" else 0,
                                     (lane, flags))
                # The wrappers' own object joins those links too (it cannot live in
                # libreplace, which Samba also links as a shared library).
                # Only in LINKFLAGS: 0049 also passes LDFLAGS, and twice the
                # object is a duplicate definition.
                for flags in (tc_flags, smbd_flags):
                    self.assertEqual(flags.count("/tc_fork_repair_wrappers.o'"), 1 if lane == "netbsd7" else 0, flags)
                for name in ("TC_STATIC_LDFLAGS=", "SAMBA4X_FINAL_LDFLAGS_LIST="):
                    logged = [line for line in log if line.startswith(name)]
                    self.assertTrue(all("tc_fork_repair_wrappers.o" not in line for line in logged), logged)
                self.assertNotIn("TC_FORK_REPAIR_WRAPPERS", cflags)

    def test_netbsd4_without_gc_sections_still_generates_smbd_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            env = self.env_for_lane(root, "netbsd4be", capture)
            env["SAMBA4X_NETBSD4_GC_SECTIONS"] = "0"

            result = self.run_wrapper("samba4xoldbe.sh", env)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            map_path = Path(env["SAMBA4X_NETBSD4BE_BUILD"]) / "smbd-link.map"
            self.assertIn("source3/smbd/smbd", map_path.read_text())

    # Each case runs the whole lane script with fakes (about 2.5 s), so each is
    # its own test and the parallel runner spreads them.
    def test_regression_validation_passes_then_stages(self) -> None:
        self.check_regression_validation_gates_artifact_staging(None)

    def test_regression_validation_failed_aio_fork_driver_blocks_staging(self) -> None:
        self.check_regression_validation_gates_artifact_staging("failed")

    def test_regression_validation_missing_aio_fork_driver_blocks_staging(self) -> None:
        self.check_regression_validation_gates_artifact_staging("missing")

    def test_regression_validation_failed_streams_driver_blocks_staging(self) -> None:
        self.check_regression_validation_gates_artifact_staging("stream-failed")

    def test_regression_validation_missing_streams_driver_blocks_staging(self) -> None:
        self.check_regression_validation_gates_artifact_staging("stream-missing")

    def test_regression_validation_failed_native_metadata_driver_blocks_staging(self) -> None:
        self.check_regression_validation_gates_artifact_staging("native-failed")

    def test_regression_validation_missing_native_metadata_driver_blocks_staging(self) -> None:
        self.check_regression_validation_gates_artifact_staging("native-missing")

    def test_regression_validation_failed_migrator_driver_blocks_staging(self) -> None:
        self.check_regression_validation_gates_artifact_staging("migrate-failed")

    def test_regression_validation_missing_migrator_driver_blocks_staging(self) -> None:
        self.check_regression_validation_gates_artifact_staging("migrate-missing")

    def test_regression_validation_failed_storage_driver_blocks_staging(self) -> None:
        self.check_regression_validation_gates_artifact_staging("storage-failed")

    def test_regression_validation_missing_storage_driver_blocks_staging(self) -> None:
        self.check_regression_validation_gates_artifact_staging("storage-missing")

    def test_regression_drivers_compile_without_running_then_stage(self) -> None:
        self.check_regression_validation_gates_artifact_staging("compile-only")

    def check_regression_validation_gates_artifact_staging(self, *failures: str | None) -> None:
        from tests.samba.run import execution_cases

        for failure in failures:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                capture = root / "configure-args.txt"
                targets = root / "waf-targets.txt"
                calls = root / "test-calls.txt"
                cross_exec = root / "cross-exec.sh"
                self.make_executable(cross_exec, textwrap.dedent("""\
                    #!/bin/sh
                    printf '%s %s\\n' "$(basename "$1")" "${2:-}" >> "$TEST_REGRESSION_CALLS"
                    case "${1##*/}:${2:-}:${TEST_REGRESSION_FAILURE:-}" in
                        tc_aio_fork_test.stripped:read:failed) exit 9 ;;
                        tc_streams_xattr_test.stripped:root_delete:stream-failed) exit 9 ;;
                        tc_native_metadata_test.stripped:all:native-failed) exit 9 ;;
                        tc_xattr_migrate_test.stripped:all:migrate-failed) exit 9 ;;
                        tc_storage_reload_test.stripped:all:storage-failed) exit 9 ;;
                    esac
                    exit 0
                    """))
                env = self.env_for_lane(root, "netbsd7", capture)
                env.update({
                    "SAMBA4X_RUN_REGRESSION_TESTS": "1",
                    "SAMBA4X_CROSS_EXECUTE": str(cross_exec),
                    "SAMBA4X_CROSS_EXEC_REMOTE_DIR": "/Volumes/test",
                    "TEST_WAF_TARGETS": str(targets),
                    "TEST_REGRESSION_CALLS": str(calls),
                    "TEST_REGRESSION_FAILURE": failure or "",
                })
                if failure in ("missing", "stream-missing", "native-missing", "migrate-missing", "storage-missing"):
                    env["TEST_MISSING_REGRESSION_BINARY"] = {
                        "missing": "tc_aio_fork_test",
                        "stream-missing": "tc_streams_xattr_test",
                        "native-missing": "tc_native_metadata_test",
                        "migrate-missing": "tc_xattr_migrate_test",
                        "storage-missing": "tc_storage_reload_test",
                    }[failure]
                if failure == "compile-only":
                    env["SAMBA4X_RUN_REGRESSION_TESTS"] = "0"
                    env["SAMBA4X_BUILD_REGRESSION_TESTS"] = "1"
                result = self.run_wrapper("samba4x.sh", env)
                built = targets.read_text().splitlines()
                staged = Path(env["SAMBA4X_NETBSD7_STAGE"]) / "sbin/smbd.stripped"
                if failure in ("failed", "missing", "stream-failed", "stream-missing",
                               "native-failed", "native-missing", "migrate-failed",
                               "migrate-missing", "storage-failed", "storage-missing"):
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("smbd/smbd", built)
                    self.assertFalse(staged.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(built[-1], "smbd/smbd")
                    self.assertTrue(staged.exists())
                    if failure == "compile-only":
                        self.assertIn("tc_aio_fork_test", built)
                        self.assertIn("tc_durable_reconnect_test", built)
                        self.assertIn("tc_streams_xattr_test", built)
                        self.assertIn("tc_native_metadata_test", built)
                        self.assertIn("tc_xattr_migrate_test", built)
                        self.assertIn("tc_storage_reload_test", built)
                        self.assertIn("tc_native_links_test", built)
                        self.assertIn("tc_catia_links_test", built)
                        self.assertIn("tc_at_emulation_test", built)
                        self.assertIn("tc_file_growth_test", built)
                        self.assertIn("tc_fork_repair_test", built)
                        self.assertIn("tc_short_write_test", built)
                        self.assertIn("tc_srvsvc_enum_test", built)
                        self.assertFalse(calls.exists())
                        continue
                    self.assertEqual(calls.read_text().splitlines(), [
                        " ".join((target + ".stripped", *arguments)).rstrip() + (" " if not arguments else "")
                        for target, arguments in execution_cases(True)
                    ])

    def test_data_faultahead_check_gates_staging_of_smbd_and_migrator_netbsd7(self) -> None:
        self.check_data_faultahead_check_gates_staging_of_smbd_and_migrator("samba4x.sh", "netbsd7")

    def test_data_faultahead_check_gates_staging_of_smbd_and_migrator_netbsd4le(self) -> None:
        self.check_data_faultahead_check_gates_staging_of_smbd_and_migrator("samba4xoldle.sh", "netbsd4le")

    def test_data_faultahead_check_gates_staging_of_smbd_and_migrator_netbsd4be(self) -> None:
        self.check_data_faultahead_check_gates_staging_of_smbd_and_migrator("samba4xoldbe.sh", "netbsd4be")

    def check_data_faultahead_check_gates_staging_of_smbd_and_migrator(self, *lane_wrapper: str) -> None:
        for wrapper, lane in (lane_wrapper,):
            with self.subTest(lane=lane), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.env_for_lane(root, lane, root / "configure.txt")
                log = Path(env[f"SAMBA4X_{lane.upper()}_LOG"])
                stage = Path(env[f"SAMBA4X_{lane.upper()}_STAGE"])

                result = self.run_wrapper(wrapper, env)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                checked = [line for line in log.read_text().splitlines()
                           if "tc_disable_data_faultahead turns off fault-ahead" in line]
                self.assertEqual([line.split(":")[0].rsplit("/", 1)[1] for line in checked],
                                 ["smbd", "tc_xattr_hfs_migrate"])

                # A binary without patch 0046's madvise call is never staged.
                shutil.rmtree(stage)
                no_call = root / "no-madvise.txt"
                no_call.write_text("")
                env["TEST_OBJDUMP_DISASM"] = str(no_call)

                result = self.run_wrapper(wrapper, env)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("tc_disable_data_faultahead does not call madvise", log.read_text())
                self.assertFalse((stage / "sbin/smbd").exists())
                self.assertFalse((stage / "sbin/smbd.stripped").exists())

    def test_at_emulation_check_gates_staging_of_smbd_and_migrator(self) -> None:
        # Neither appliance kernel has the *at system calls, so a binary that
        # links libc's stub for one (a caller that missed system/filesys.h)
        # would fail only on the device. The default fake nm is a correct link;
        # a binary without the emulation (the migrator makes no *at calls) passes.
        for wrapper, lane in (("samba4x.sh", "netbsd7"), ("samba4xoldle.sh", "netbsd4le")):
            with self.subTest(lane=lane), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.env_for_lane(root, lane, root / "configure.txt")
                log = Path(env[f"SAMBA4X_{lane.upper()}_LOG"])
                stage = Path(env[f"SAMBA4X_{lane.upper()}_STAGE"])

                result = self.run_wrapper(wrapper, env)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                checked = [line for line in log.read_text().splitlines()
                           if "no libc *at stubs" in line]
                self.assertEqual([line.split(":")[0].rsplit("/", 1)[1] for line in checked],
                                 ["smbd", "tc_xattr_hfs_migrate"])

                for symbols, message in (
                    # libc's stub, strong or weak, with or without underscores.
                    ("00013100 T rep_openat\n00015000 T openat\n", "links libc's openat"),
                    ("00013100 T rep_openat\n00015000 W _utimensat\n", "links libc's utimensat"),
                    ("00013100 T rep_openat\n00015000 T __renameat\n", "links libc's renameat"),
                ):
                    shutil.rmtree(stage, ignore_errors=True)
                    nm = root / "nm.txt"
                    nm.write_text(symbols)
                    env["TEST_NM_SYMBOLS"] = str(nm)

                    result = self.run_wrapper(wrapper, env)

                    self.assertNotEqual(result.returncode, 0, symbols)
                    self.assertIn(message, log.read_text())
                    self.assertFalse((stage / "sbin/smbd").exists())
                    self.assertFalse((stage / "sbin/smbd.stripped").exists())

    def test_lane_build_starts_from_an_empty_build_tree(self) -> None:
        # A stale object or waf lock from an earlier (or interrupted) build must
        # not reach configure or the link; waf distclean silently kept them.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.env_for_lane(root, "netbsd7", root / "configure.txt")
            src = Path(env["SAMBA4X_NETBSD7_SRC_DIR"])
            stale = src / "bin/default/lib/util/stale.o"
            self.make_file(stale, "old object\n")
            self.make_file(src / ".lock-wscript", "out_dir = ''\n")

            result = self.run_wrapper("samba4x.sh", env)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(stale.exists())
            self.assertFalse((src / ".lock-wscript").exists())

    def fake_ccache(self, root: Path) -> Path:
        """A ccache that records each compile (and the stats log it was given)
        and runs it, as the real one does on a miss; asked for the stats log's
        counters, it answers in ccache's tab format."""
        ccache = root / "ccache"
        self.make_executable(ccache, textwrap.dedent("""\
            #!/bin/sh
            if [ "$1" = --print-log-stats ]; then
                [ -z "${TEST_CCACHE_NO_STATS:-}" ] || exit 1
                printf 'direct_cache_hit\\t3\\npreprocessed_cache_hit\\t2\\ncache_miss\\t1\\n'
                exit 0
            fi
            printf "%s\\t%s\\n" "$CCACHE_STATSLOG" "$*" >> "$TEST_CCACHE_LOG"
            exec "$@"
            """))
        return ccache

    def run_lane_with_waf_capture(self, root: Path, wrapper: str, lane: str, **extra: str) -> tuple[list[tuple[str, str]], dict]:
        env = self.env_for_lane(root, lane, root / "configure.txt")
        for name in ("SAMBA4X_JOBS", "SAMBA4X_CCACHE", "CCACHE_DIR", "CCACHE_MAXSIZE", "CCACHE_STATSLOG"):
            env.pop(name, None)
        env.update(TEST_WAF_ENV=str(root / "waf-env.txt"), TEST_CCACHE_LOG=str(root / "ccache.log"),
                   CCACHE_DIR=str(root / "ccache-dir"), **extra)
        result = self.run_wrapper(wrapper, env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.last_stdout = result.stdout
        calls = [tuple(line.split("\t", 1)) for line in (root / "waf-env.txt").read_text().splitlines()]
        self.assertTrue(calls)
        return calls, env

    def test_lanes_compile_through_ccache_when_it_is_installed(self) -> None:
        for wrapper, lane in (("samba4x.sh", "netbsd7"), ("samba4xoldle.sh", "netbsd4le"),
                              ("samba4xoldbe.sh", "netbsd4be")):
            with self.subTest(lane=lane), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                ccache = self.fake_ccache(root)
                calls, env = self.run_lane_with_waf_capture(root, wrapper, lane, SAMBA4X_CCACHE=str(ccache))
                for _, cc in calls:
                    words = cc.split()
                    self.assertEqual(words[0], str(ccache))
                    self.assertTrue(words[1].endswith("-gcc"), cc)
                self.assertTrue(Path(env["CCACHE_DIR"]).is_dir())
                log = Path(env[f"SAMBA4X_{lane.upper()}_LOG"]).read_text()
                self.assertIn(f"CCACHE=on ({ccache}, cache {env['CCACHE_DIR']})", log.splitlines())
                # Each lane reports its own hits (the cache's totals are shared).
                self.assertIn(f"ccache ({lane}): 5 hits, 1 misses", log.splitlines())
                self.assertIn(f"ccache ({lane}): 5 hits, 1 misses", self.last_stdout.splitlines())
                if lane == "netbsd7":
                    # The fork repair's wrapper object is compiled outside waf,
                    # through the same CC, logging to this lane's stats log.
                    stats_log = str(Path(env["SAMBA4X_NETBSD7_BUILD"]) / "ccache-stats.log")
                    compiles = [line.split("\t", 1) for line in (root / "ccache.log").read_text().splitlines()]
                    self.assertTrue(any(log_path == stats_log and c.split()[0].endswith("-gcc")
                                        and "tc_fork_repair.c" in c for log_path, c in compiles))

    def test_a_lane_without_ccache_statistics_says_so(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ccache = self.fake_ccache(root)
            _, env = self.run_lane_with_waf_capture(root, "samba4xoldle.sh", "netbsd4le", SAMBA4X_CCACHE=str(ccache),
                                                    TEST_CCACHE_NO_STATS="1")
            log = Path(env["SAMBA4X_NETBSD4LE_LOG"]).read_text()
            self.assertIn("ccache (netbsd4le): no statistics", log.splitlines())

    def test_lanes_compile_directly_without_ccache(self) -> None:
        # Off by choice, or not installed (every host but the VM).
        for case, value in (("disabled", ""), ("missing", "missing-ccache")):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                value = value and str(root / value)
                calls, env = self.run_lane_with_waf_capture(root, "samba4x.sh", "netbsd7", SAMBA4X_CCACHE=value)
                for _, cc in calls:
                    self.assertTrue(cc.split()[0].endswith("-gcc"), cc)
                self.assertFalse((root / "ccache.log").exists())
                self.assertFalse(Path(env["CCACHE_DIR"]).exists())
                # The log says why, so a slow uncached build is explained.
                reason = "SAMBA4X_CCACHE is empty" if not value else f"{value} is not installed"
                log = Path(env["SAMBA4X_NETBSD7_LOG"]).read_text()
                self.assertIn(f"CCACHE=off ({reason})", log.splitlines())
                self.assertNotIn("ccache (", log + self.last_stdout)

    def test_waf_runs_four_jobs_unless_samba4x_jobs_says_otherwise(self) -> None:
        for extra, flag in (({}, "-j4"), ({"SAMBA4X_JOBS": "7"}, "-j7")):
            with self.subTest(jobs=flag), tempfile.TemporaryDirectory() as tmp:
                # No ccache, whatever the host has installed.
                calls, _ = self.run_lane_with_waf_capture(Path(tmp), "samba4xoldle.sh", "netbsd4le",
                                                          SAMBA4X_CCACHE="", **extra)
                self.assertEqual({jobs for jobs, _ in calls}, {flag})

    def test_env_example_and_env_sh_agree_on_jobs_and_ccache(self) -> None:
        script = '. "$1"; printf "%s|%s|%s|%s\\n" "$SAMBA4X_JOBS" "$SAMBA4X_CCACHE" "$CCACHE_DIR" "$CCACHE_MAXSIZE"'
        base = {k: v for k, v in os.environ.items()
                if k not in ("SAMBA4X_JOBS", "SAMBA4X_CCACHE", "CCACHE_DIR", "CCACHE_MAXSIZE")}

        def resolve(**env: str) -> str:
            return subprocess.run(["sh", "-c", script, "sh", str(REPO_ROOT / "build/env.sh")],
                                  env=dict(base, **env), check=True, capture_output=True, text=True).stdout.strip()

        default = "4|/usr/pkg/bin/ccache|/root/.cache/tc-samba-ccache|1G"
        self.assertEqual(resolve(TC_ENV_FILE="/dev/null"), default)
        self.assertEqual(resolve(TC_ENV_FILE=str(REPO_ROOT / "build/.env.example")), default)
        # An empty SAMBA4X_CCACHE stays empty (off); a set cache directory is kept.
        self.assertEqual(resolve(TC_ENV_FILE="/dev/null", SAMBA4X_CCACHE="", CCACHE_DIR="/x"),
                         "4||/x|1G")

    def run_download(self, root: Path, pkgin_rc: int) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
        """build/downloadsamba4x.sh up to its first git call, with stand-in
        pkg_info (nothing installed), pkgin and git that log their calls."""
        env = self.env_for_lane(root, "netbsd7", root / "configure.txt")
        bin_dir, calls = root / "bin", root / "calls.log"
        write_executable(bin_dir / "pkg_info", "#!/bin/sh\nexit 1\n")
        write_executable(bin_dir / "git", f'#!/bin/sh\necho "git $*" >> {calls}\nexit 1\n')
        write_executable(root / "pkgin", f'#!/bin/sh\necho "pkgin $*" >> {calls}\nexit {pkgin_rc}\n')
        log = root / "download.log"
        env.update(PATH=f"{bin_dir}:{env['PATH']}", PKGIN=str(root / "pkgin"),
                   SAMBA4X_NETBSD7_DOWNLOAD_LOG=str(log))
        return self.run_wrapper("downloadsamba4x.sh", env), calls, log

    def test_the_download_installs_the_vm_packages_before_fetching_samba(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, calls, _ = self.run_download(Path(tmp), pkgin_rc=0)
            lines = calls.read_text().splitlines()
            self.assertEqual(lines[:3], ["pkgin -4 -y install bison", "pkgin -4 -y install p5-Parse-Yapp",
                                         "pkgin -4 -y install ccache"])
            self.assertTrue(lines[3].startswith("git "), lines)

    def test_a_download_whose_packages_fail_fetches_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, calls, log = self.run_download(Path(tmp), pkgin_rc=1)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(calls.read_text().splitlines(), ["pkgin -4 -y install bison"])
            self.assertIn("Installing Samba 4.x host build tools", log.read_text())

    def test_thread_local_storage_blocks_staging(self) -> None:
        # Static libc's __tls_get_addr aborts, so a binary with a TLS section
        # would crash on its first thread-local read. The default fake
        # sections (no TLS) stage in every other test.
        for section in (".tbss", ".tdata"):
            with self.subTest(section=section), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.env_for_lane(root, "netbsd7", root / "configure.txt")
                sections = root / "sections.txt"
                sections.write_text(
                    "  [ 7] .init_array       INIT_ARRAY      000752b0 0552b0 000008 00  WA  0   0  4\n"
                    f"  [ 8] {section:<17} NOBITS          000752b8 0552b8 000024 00 WAT  0   0  4\n"
                    "  [10] .data             PROGBITS        000752f8 0552f8 000a74 00  WA  0   0  8\n"
                )
                env["TEST_READELF_SECTIONS"] = str(sections)
                stage = Path(env["SAMBA4X_NETBSD7_STAGE"])

                result = self.run_wrapper("samba4x.sh", env)

                self.assertNotEqual(result.returncode, 0)
                log = Path(env["SAMBA4X_NETBSD7_LOG"]).read_text()
                self.assertIn("smbd has thread-local storage; refusing to stage it", log)
                self.assertFalse((stage / "sbin/smbd").exists())

    def test_size_budget_accepts_boundary_and_rejects_growth_netbsd7(self) -> None:
        self.check_size_budget_accepts_boundary_and_rejects_growth("samba4x.sh", "netbsd7")

    def test_size_budget_accepts_boundary_and_rejects_growth_netbsd4le(self) -> None:
        self.check_size_budget_accepts_boundary_and_rejects_growth("samba4xoldle.sh", "netbsd4le")

    def test_size_budget_accepts_boundary_and_rejects_growth_netbsd4be(self) -> None:
        self.check_size_budget_accepts_boundary_and_rejects_growth("samba4xoldbe.sh", "netbsd4be")

    def check_size_budget_accepts_boundary_and_rejects_growth(self, *lane_wrapper: str) -> None:
        for wrapper, lane in (lane_wrapper,):
            for size in (10 * 1024 * 1024, 10 * 1024 * 1024 + 1):
                with self.subTest(lane=lane, size=size), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    env = self.env_for_lane(root, lane, root / "configure.txt")
                    env["TEST_SMBD_BYTES"] = str(size)
                    result = self.run_wrapper(wrapper, env)
                    self.assertEqual(result.returncode == 0, size == 10 * 1024 * 1024,
                                     result.stdout + result.stderr)

    def test_missing_cross_answers_fail_before_configure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            env = self.env_for_lane(root, "netbsd7", capture)
            env["SAMBA4X_CROSS_ANSWERS"] = str(root / "missing.answers")

            result = self.run_wrapper("samba4x.sh", env)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Missing Samba 4.x cross-answers file", Path(env["SAMBA4X_NETBSD7_LOG"]).read_text())
            self.assertFalse(capture.exists())

    def test_unknown_cross_answers_fail_before_configure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            answers = root / "unknown.answers"
            answers.write_text("Checking target behavior: UNKNOWN\n")
            env = self.env_for_lane(root, "netbsd7", capture)
            env["SAMBA4X_CROSS_ANSWERS"] = str(answers)

            result = self.run_wrapper("samba4x.sh", env)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("contains UNKNOWN entries", Path(env["SAMBA4X_NETBSD7_LOG"]).read_text())
            self.assertFalse(capture.exists())

    def test_conflicting_duplicate_cross_answers_fail_before_configure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            answers = root / "conflicting.answers"
            answers.write_text(
                "Checking duplicate behavior: OK\n"
                "Checking duplicate behavior: NO\n"
            )
            env = self.env_for_lane(root, "netbsd7", capture)
            env["SAMBA4X_CROSS_ANSWERS"] = str(answers)

            result = self.run_wrapper("samba4x.sh", env)

            self.assertNotEqual(result.returncode, 0)
            log = Path(env["SAMBA4X_NETBSD7_LOG"]).read_text()
            self.assertIn("contains conflicting duplicate answers", log)
            self.assertFalse(capture.exists())

    def test_netbsd4_realpath_ok_cross_answers_fail_before_configure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            answers = root / "netbsd4-bad-realpath.answers"
            answers.write_text(
                'Checking uname sysname type: "NetBSD"\n'
                "Checking whether the realpath function allows a NULL argument: OK\n"
            )
            env = self.env_for_lane(root, "netbsd4be", capture)
            env["SAMBA4X_CROSS_ANSWERS"] = str(answers)

            result = self.run_wrapper("samba4xoldbe.sh", env)

            self.assertNotEqual(result.returncode, 0)
            log = Path(env["SAMBA4X_NETBSD4BE_LOG"]).read_text()
            self.assertIn("incorrectly allows realpath(path, NULL)", log)
            self.assertFalse(capture.exists())

    def test_generation_normalizes_duplicate_answers_before_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            output_dir = root / "generated"
            cross_exec = root / "cross-exec.sh"
            self.make_fake_cross_execute(cross_exec)
            env = self.env_for_lane(root, "netbsd4be", capture)
            env.update(
                {
                    "SAMBA4X_CROSS_EXECUTE": str(cross_exec),
                    "SAMBA4X_GENERATED_CROSS_ANSWERS_DIR": str(output_dir),
                    "TEST_CONFIGURE_WRITES_ANSWERS": "1",
                    "TEST_REALPATH_ANSWER": "OK",
                    "TEST_DUPLICATE_REALPATH_ANSWER": "NO",
                    "TEST_CROSS_EXEC_RC": "1",
                }
            )

            result = self.run_wrapper("generate-samba4x-cross-answers-oldbe.sh", env)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            generated = output_dir / f"samba4x-{SAMBA_VERSION}-netbsd4be.answers"
            realpath_lines = [
                line
                for line in generated.read_text().splitlines()
                if line.startswith("Checking whether the realpath function allows a NULL argument:")
            ]
            self.assertEqual(
                realpath_lines,
                ["Checking whether the realpath function allows a NULL argument: NO"],
            )

    def test_generation_fails_when_independent_probe_disagrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "configure-args.txt"
            output_dir = root / "generated"
            cross_exec = root / "cross-exec.sh"
            self.make_fake_cross_execute(cross_exec)
            env = self.env_for_lane(root, "netbsd4be", capture)
            env.update(
                {
                    "SAMBA4X_CROSS_EXECUTE": str(cross_exec),
                    "SAMBA4X_GENERATED_CROSS_ANSWERS_DIR": str(output_dir),
                    "TEST_CONFIGURE_WRITES_ANSWERS": "1",
                    "TEST_REALPATH_ANSWER": "OK",
                    "TEST_CROSS_EXEC_RC": "1",
                }
            )

            result = self.run_wrapper("generate-samba4x-cross-answers-oldbe.sh", env)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn(
                "disagrees with independent realpath(path, NULL) probe",
                Path(env["SAMBA4X_NETBSD4BE_LOG"]).read_text(),
            )
            self.assertFalse((output_dir / f"samba4x-{SAMBA_VERSION}-netbsd4be.answers").exists())



class Samba4XAllLanesTests(unittest.TestCase):
    """build/samba4xall.sh, run from a copy beside stand-in lane scripts."""

    LANES = {"6": ("downloadsamba4x.sh", "samba4x.sh", "NetBSD 6/7"),
             "4le": ("downloadsamba4xoldle.sh", "samba4xoldle.sh", "NetBSD 4 LE"),
             "4be": ("downloadsamba4xoldbe.sh", "samba4xoldbe.sh", "NetBSD 4 BE")}

    def setup(self, tmp: Path, wait_for: dict[str, tuple[str, ...]] | None = None,
              download_rc: dict[str, int] | None = None, build_rc: dict[str, int] | None = None,
              packages_rc: int = 0, build_body: str = "") -> Path:
        build = tmp / "build"
        build.mkdir()
        shutil.copy(REPO_ROOT / "build/samba4xall.sh", build / "samba4xall.sh")
        # The package step leaves a marker; a lane that started before it fails.
        write_executable(build / "_samba4x_host_packages.sh",
                         f"#!/bin/sh\necho ran >> {tmp}/packages-runs\nexit {packages_rc}\n")
        for lane, (download, wrapper, _) in self.LANES.items():
            write_executable(build / download, f"#!/bin/sh\n[ -e {tmp}/packages-runs ] || exit 7\n"
                             f"exit {(download_rc or {}).get(lane, 0)}\n")
            # A lane that waits for others' builds to start finishes only if
            # the script runs the lanes at once; one after another, it gives up.
            barrier = "".join(
                f"n=0; until [ -e {tmp}/built-{other} ]; do n=$((n+1)); [ $n -gt 300 ] && exit 9; sleep 0.1; done\n"
                for other in (wait_for or {}).get(lane, ()))
            write_executable(build / wrapper, f"#!/bin/sh\ntouch {tmp}/built-{lane}\n{barrier}{build_body}"
                             f"exit {(build_rc or {}).get(lane, 0)}\n")
        return build / "samba4xall.sh"

    def run_all(self, tmp: Path, args: tuple[str, ...] = (), **setup) -> subprocess.CompletedProcess[str]:
        script = self.setup(tmp, **setup)
        return subprocess.run(["/bin/sh", str(script), *args], capture_output=True, text=True, timeout=120)

    def test_builds_all_three_lanes_at_once_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            lanes = tuple(self.LANES)
            proc = self.run_all(tmp, wait_for={lane: tuple(o for o in lanes if o != lane) for lane in lanes})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            for _, _, label in self.LANES.values():
                self.assertIn(f"==> {label}: done", proc.stdout)
            # The VM packages are installed once, before the lanes, not by
            # three downloads at once.
            self.assertEqual((tmp / "packages-runs").read_text(), "ran\n")

    def test_named_lanes_build_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            proc = self.run_all(tmp, ("4le",))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(sorted(p.name for p in tmp.glob("built-*")), ["built-4le"])
            self.assertEqual(proc.stdout.count("done"), 1)

    def test_a_failed_lane_fails_the_run_and_the_others_still_finish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            proc = self.run_all(tmp, download_rc={"4be": 1}, build_rc={"4le": 2})
            self.assertEqual(proc.returncode, 1)
            self.assertIn("==> NetBSD 4 LE: build FAILED", proc.stdout)
            self.assertIn("==> NetBSD 4 BE: download FAILED", proc.stdout)
            self.assertIn("==> NetBSD 6/7: done", proc.stdout)
            # A lane whose download failed is not built.
            self.assertFalse((tmp / "built-4be").exists())

    def test_a_failed_package_install_starts_no_lane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            proc = self.run_all(tmp, packages_rc=1)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(list(tmp.glob("built-*")), [])
            self.assertNotIn("==>", proc.stdout)

    def test_ctrl_c_stops_every_lane(self) -> None:
        # The lanes run in the background, which ignores SIGINT; the script
        # has to stop them itself or they outlive it.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            script = self.setup(tmp, build_body="exec sleep 300\n")
            # Start the script the way a terminal starts its foreground job,
            # with SIGINT at its default. A test runner started as a shell's
            # `&` job hands its children SIGINT ignored, and a shell cannot
            # trap a signal that was ignored when it started.
            previous = signal.signal(signal.SIGINT, signal.SIG_DFL)
            try:
                proc = subprocess.Popen(["/bin/sh", str(script)], start_new_session=True,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            finally:
                signal.signal(signal.SIGINT, previous)
            try:
                deadline = time.monotonic() + 30
                while len(list(tmp.glob("built-*"))) < 3:
                    self.assertLess(time.monotonic(), deadline, "the lanes did not start")
                    time.sleep(0.05)
                os.killpg(proc.pid, signal.SIGINT)  # what Ctrl-C sends the foreground group
                self.assertNotEqual(proc.wait(timeout=30), 0)
                deadline = time.monotonic() + 30
                while True:
                    left = subprocess.run(["pgrep", "-g", str(proc.pid)], capture_output=True, text=True).stdout.split()
                    if not left:
                        break
                    self.assertLess(time.monotonic(), deadline, f"lane processes still running: {left}")
                    time.sleep(0.05)
            finally:
                kill_group(proc.pid)

    def test_a_lane_named_twice_is_refused(self) -> None:
        # Two builds of one lane would share its tree.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            proc = self.run_all(tmp, ("6", "4le", "6"))
            self.assertEqual(proc.returncode, 2)
            self.assertIn("lane 6 is named twice", proc.stderr)
            self.assertEqual(list(tmp.glob("built-*")), [])
            self.assertFalse((tmp / "packages-runs").exists())

    def test_term_stops_the_lanes_but_not_the_caller(self) -> None:
        # A caller without job control shares the script's process group; a
        # TERM sent to the script must stop its lanes and leave the caller.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            script = self.setup(tmp, build_body="exec sleep 300\n")
            caller = tmp / "caller.sh"
            write_executable(caller, f"#!/bin/sh\n/bin/sh {script} &\necho $! > {tmp}/script.pid\n"
                             f"wait $!\necho \"script exited $?\"\necho caller-alive\n")
            proc = subprocess.Popen(["/bin/sh", str(caller)], start_new_session=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True)
            try:
                deadline = time.monotonic() + 30
                while len(list(tmp.glob("built-*"))) < 3:
                    self.assertLess(time.monotonic(), deadline, "the lanes did not start")
                    time.sleep(0.05)
                os.kill(int((tmp / "script.pid").read_text()), signal.SIGTERM)
                out, _ = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, 0)
                self.assertIn("script exited 143", out)
                self.assertIn("caller-alive", out)
                deadline = time.monotonic() + 30
                while subprocess.run(["pgrep", "-g", str(proc.pid)], capture_output=True).returncode == 0:
                    self.assertLess(time.monotonic(), deadline, "lane processes still running")
                    time.sleep(0.05)
            finally:
                kill_group(proc.pid)

    def test_an_unknown_lane_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            proc = self.run_all(tmp, ("6", "7"))
            self.assertEqual(proc.returncode, 2)
            self.assertIn("unknown lane 7", proc.stderr)
            # A typo starts nothing, not even the valid lanes named before it.
            self.assertEqual(list(tmp.glob("built-*")), [])


class Samba4XHostPackagesTests(unittest.TestCase):
    """build/_samba4x_host_packages.sh with stand-in pkg_info and pkgin."""

    def run_helper(self, tmp: Path, installed: tuple[str, ...], pkgin_rc: int = 0) -> subprocess.CompletedProcess[str]:
        bin_dir = tmp / "bin"
        write_executable(bin_dir / "pkg_info", "#!/bin/sh\n"
                         f"case \" {' '.join(installed)} \" in *\" $1 \"*) exit 0 ;; esac\nexit 1\n")
        write_executable(tmp / "pkgin", f"#!/bin/sh\necho \"$*\" >> {tmp}/pkgin.log\nexit {pkgin_rc}\n")
        env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", PKGIN=str(tmp / "pkgin"))
        return subprocess.run(["/bin/sh", str(REPO_ROOT / "build/_samba4x_host_packages.sh")], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_installs_only_what_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            proc = self.run_helper(tmp, ("bison", "p5-Parse-Yapp"))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((tmp / "pkgin.log").read_text(), "-4 -y install ccache\n")

    def test_a_vm_with_everything_runs_no_pkgin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            proc = self.run_helper(tmp, ("bison", "p5-Parse-Yapp", "ccache"))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse((tmp / "pkgin.log").exists())

    def test_a_failed_ccache_install_only_warns(self) -> None:
        # ccache only speeds the build up; a lane without it says so in its log.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            proc = self.run_helper(tmp, ("bison", "p5-Parse-Yapp"), pkgin_rc=1)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("could not install ccache", proc.stderr)
            self.assertEqual((tmp / "pkgin.log").read_text(), "-4 -y install ccache\n")

    def test_a_failed_install_fails_the_step(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            proc = self.run_helper(tmp, (), pkgin_rc=1)
            self.assertNotEqual(proc.returncode, 0)
            # It stops at the first failure rather than carrying on.
            self.assertEqual((tmp / "pkgin.log").read_text(), "-4 -y install bison\n")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Isolated synthetic verification suite for wechat-intelligence-hub and rion-wechat-reader.

Safety contract:
- Never reads real host WeChat/WhatsApp databases, Keychain, app data, credentials, or user HOME.
- Builds fresh synthetic SQLite databases and chat text fixtures inside a resolved temporary sandbox.
- Runs all CLIs and skill wrappers with isolated HOME, XDG_*, CODEX_HOME, explicit config paths,
  a sandbox-only bin/python3 symlink pointing to the resolved sys.executable, explicit repo
  RION_WECHAT_READER_BIN shim, and PYTHONDONTWRITEBYTECODE=1.
- Never accepts external arbitrary file paths as fixture inputs.
- Exit codes:
  0: executed > 0, failed == 0, env_errors == 0
  1: one or more verification cases failed (assertion / unexpected CLI behavior)
  2: zero cases executed (0 matched, unknown --case, or all selected cases skipped)
  3: environment / harness anomaly (missing repo entry point, unwritable evidence dir, harness error)
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import importlib.util
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import traceback
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


class VerificationFailure(AssertionError):
    """Raised when a product or contract assertion fails (maps to exit 1)."""


class EnvironmentAnomaly(RuntimeError):
    """Raised when the execution environment or harness is broken (maps to exit 3)."""


@dataclass
class CaseResult:
    name: str
    status: str  # "passed" | "failed" | "skipped" | "env_error"
    duration_ms: int
    detail: str
    commands: list[str]
    exit_codes: list[int]


def repo_root_from_script() -> Path:
    # .agents/skills/verify/scripts/run_synthetic_suite.py -> repo root is 4 parents up
    return Path(__file__).resolve().parents[4]


def build_isolated_env(
    sandbox: Path,
    sandbox_bin: Path,
    repo_root: Path,
    reader_config: Path,
    reader_keys: Path,
    profile_path: Path,
    reader_bin_shim: Path,
) -> dict[str, str]:
    fake_home = sandbox / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    for rel in (".config", ".local/share", ".local/state", ".cache", ".codex"):
        (fake_home / rel).mkdir(parents=True, exist_ok=True)

    # Expose ONLY sandbox_bin (containing our single python3 symlink) + standard system dirs.
    # Never add Homebrew/venv bin directories to PATH so host-installed CLIs cannot hijack wrappers.
    safe_path = os.pathsep.join([str(sandbox_bin), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    sandbox_python = str(sandbox_bin / "python3")
    return {
        "PATH": safe_path,
        "HOME": str(fake_home),
        "TMPDIR": str(sandbox / "tmp"),
        "USER": os.environ.get("USER", "synthetic"),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "XDG_CONFIG_HOME": str(fake_home / ".config"),
        "XDG_DATA_HOME": str(fake_home / ".local/share"),
        "XDG_STATE_HOME": str(fake_home / ".local/state"),
        "XDG_CACHE_HOME": str(fake_home / ".cache"),
        "CODEX_HOME": str(fake_home / ".codex"),
        "PYTHON_BIN": sandbox_python,
        "WECHAT_HUB_HOME": str(repo_root / "projects/wechat-intelligence-hub"),
        "WECHAT_HUB_PROFILE": str(profile_path),
        "RION_WECHAT_READER_BIN": str(reader_bin_shim),
        "RION_WECHAT_READER_CONFIG": str(reader_config),
        "RION_WECHAT_READER_KEYS": str(reader_keys),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "PYTHONNOUSERSITE": "1",
    }


def run_cmd(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    commands_log: list[str],
    exit_codes_log: list[int],
    timeout: int = 45,
) -> subprocess.CompletedProcess[str]:
    commands_log.append(" ".join(cmd))
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise EnvironmentAnomaly(f"Command binary not found: {cmd[0]} ({exc})") from exc
    except subprocess.TimeoutExpired as exc:
        raise EnvironmentAnomaly(f"Command timed out after {timeout}s: {' '.join(cmd)}") from exc
    exit_codes_log.append(proc.returncode)
    return proc


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise VerificationFailure(msg)


def parse_json_output(proc: subprocess.CompletedProcess[str], label: str) -> Any:
    raw = proc.stdout.strip()
    assert_true(
        bool(raw),
        f"{label}: expected non-empty JSON stdout, got empty (stderr={proc.stderr.strip()!r})",
    )
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise VerificationFailure(
            f"{label}: invalid JSON output: {exc}; stdout={raw[:300]!r}"
        ) from exc


class SyntheticSandbox:
    def __init__(self, repo_root: Path, *, simulate_missing_chat: bool = False) -> None:
        self.repo_root = repo_root
        self.simulate_missing_chat = simulate_missing_chat

        self.reader_script = repo_root / "projects/rion-wechat-reader/rion_wechat_reader.py"
        self.reader_wrapper = repo_root / "skills/wechat-cli/scripts/reader.sh"
        self.access_wrapper = repo_root / "skills/wechat-cli/scripts/access.sh"
        self.hub_script = repo_root / "projects/wechat-intelligence-hub/wechat_intelligence_hub.py"
        self.hub_wrapper = repo_root / "skills/wechat-intelligence-hub/scripts/hub.sh"
        self.fake_vault_cli = repo_root / "projects/wechat-intelligence-hub/samples/fake_vault_cli.py"

        # Validate required entry points BEFORE creating temp directories so failures leave no residue.
        for required in (
            self.reader_script,
            self.reader_wrapper,
            self.access_wrapper,
            self.hub_script,
            self.hub_wrapper,
            self.fake_vault_cli,
        ):
            if not required.is_file():
                raise EnvironmentAnomaly(f"Required repository entry point missing: {required}")

        self.python_executable = Path(sys.executable).resolve()
        if not self.python_executable.is_file():
            raise EnvironmentAnomaly(f"Resolved Python executable missing: {self.python_executable}")

        self.root = Path(tempfile.mkdtemp(prefix="wih-verify-")).resolve()
        try:
            self.root.chmod(0o700)
            (self.root / "tmp").mkdir(mode=0o700)

            # Isolated bin/ with ONLY python3 symlinked to the active trusted sys.executable.
            self.sandbox_bin = self.root / "bin"
            self.sandbox_bin.mkdir(mode=0o700)
            self.sandbox_python = self.sandbox_bin / "python3"
            self.sandbox_python.symlink_to(self.python_executable)

            self.reader_dir = self.root / "reader"
            self.reader_dir.mkdir(mode=0o700)
            self.data_dir = self.reader_dir / "data"
            self.data_dir.mkdir(mode=0o700)

            self.session_db = self.data_dir / "session.db"
            self.contact_db = self.data_dir / "contact.db"
            self.message_db = self.data_dir / "message_0.db"
            self.keys_file = self.reader_dir / "keys.json"
            self.config_file = self.reader_dir / "config.json"
            self.profile_file = self.root / "profile.json"
            self.synth_chat_file = self.root / "synth_chat.txt"
            self.missing_chat_file = self.root / "missing_injected_chat.txt"

            # Explicit repo-pinned shims:
            # 1) reader_bin_shim: used via RION_WECHAT_READER_BIN by reader.sh (forwards all args verbatim)
            # 2) reader_cfg_shim: used via Hub's --wechat-cli (binds --config to synthetic config)
            self.reader_bin_shim = self.root / "repo_reader_bin.sh"
            self.reader_cfg_shim = self.root / "synth_reader_cli.sh"

            self._build_reader_fixtures()
            self._build_hub_fixtures()
            self.env = build_isolated_env(
                self.root,
                self.sandbox_bin,
                self.repo_root,
                self.config_file,
                self.keys_file,
                self.profile_file,
                self.reader_bin_shim,
            )
        except Exception:
            self.cleanup()
            raise

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _build_reader_fixtures(self) -> None:
        # Use short synthetic IDs that never resemble real WeChat IDs.
        with sqlite3.connect(self.contact_db) as conn:
            conn.executescript(
                """
                CREATE TABLE contact(
                  id INTEGER PRIMARY KEY, username TEXT, nick_name TEXT, remark TEXT, alias TEXT,
                  description TEXT, local_type INTEGER
                );
                INSERT INTO contact VALUES
                  (1, 'synth_a', 'Synth Alice', '合作方 Synth Alice', 'salice', '', 1),
                  (2, 'demo@chatroom', 'Synthetic AI Group', '', '', '', 2),
                  (3, 'synth_me', 'Synth Owner', '我', '', '', 1);
                CREATE TABLE chat_room(id INTEGER PRIMARY KEY, username TEXT, owner TEXT, ext_buffer BLOB);
                INSERT INTO chat_room VALUES(2, 'demo@chatroom', 'synth_me', NULL);
                CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER, UNIQUE(room_id, member_id));
                INSERT INTO chatroom_member VALUES(2, 1);
                INSERT INTO chatroom_member VALUES(2, 3);
                """
            )
        with sqlite3.connect(self.session_db) as conn:
            conn.executescript(
                """
                CREATE TABLE SessionTable(
                  username TEXT, type INTEGER, unread_count INTEGER, summary TEXT,
                  last_timestamp INTEGER, sort_timestamp INTEGER,
                  last_msg_type INTEGER, last_msg_sub_type INTEGER,
                  last_msg_sender TEXT, last_sender_display_name TEXT
                );
                INSERT INTO SessionTable VALUES
                  ('synth_a', 1, 1, '预算 800 USD，周五前给合作报价', 1751270400, 1751270400, 1, 0, 'synth_a', 'Synth Alice'),
                  ('demo@chatroom', 2, 0, '群内招募 AI 工具评测合作', 1751274000, 1751274000, 1, 0, 'synth_a', 'Synth Alice');
                """
            )
        direct_tbl = "Msg_" + hashlib.md5(b"synth_a").hexdigest()
        group_tbl = "Msg_" + hashlib.md5(b"demo@chatroom").hexdigest()
        with sqlite3.connect(self.message_db) as conn:
            conn.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER)")
            conn.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'synth_a', 1)")
            conn.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(2, 'synth_me', 1)")
            for tbl in (direct_tbl, group_tbl):
                conn.execute(
                    f'''CREATE TABLE "{tbl}"(
                      local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
                      sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER,
                      status INTEGER, message_content TEXT, compress_content TEXT
                    )'''
                )
            conn.execute(
                f'''INSERT INTO "{direct_tbl}" VALUES
                  (1, 1001, 1, 1, 1, 1751270000, 0, '你好，想咨询一下 X thread 商单合作报价', ''),
                  (2, 1002, 1, 2, 1, 1751270400, 0, '预算 800 USD，周五前给合作报价可以吗？', ''),
                  (3, 1003, 1, 3, 2, 1751270800, 0, '好的，今天下午发报价方案。', '')'''
            )
            conn.execute(
                f'''INSERT INTO "{group_tbl}" VALUES
                  (10, 2001, 1, 10, 1, 1751274000, 0, '项目方找 KOL 做 AI 评测投放，预算 4000 RMB', '')'''
            )

        self.keys_file.write_text('{"keys": {}}', encoding="utf-8")
        self.keys_file.chmod(0o600)
        self.config_file.write_text(
            json.dumps(
                {
                    "session_db": str(self.session_db),
                    "contact_db": str(self.contact_db),
                    "message_dbs": [str(self.message_db)],
                    "keys_file": str(self.keys_file),
                    "self_username": "synth_me",
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        self.reader_bin_shim.write_text(
            f"#!/bin/sh\nexec \"{self.sandbox_python}\" -B \"{self.reader_script}\" \"$@\"\n",
            encoding="utf-8",
        )
        self.reader_bin_shim.chmod(0o700)

        self.reader_cfg_shim.write_text(
            f"#!/bin/sh\nexec \"{self.sandbox_python}\" -B \"{self.reader_script}\" --config \"{self.config_file}\" \"$@\"\n",
            encoding="utf-8",
        )
        self.reader_cfg_shim.chmod(0o700)

    def _build_hub_fixtures(self) -> None:
        self.profile_file.write_text(
            json.dumps(
                {
                    "owner_name": "Synth Owner",
                    "focus_topics": ["AI", "商单", "报价"],
                    "vip_contacts": ["SynthPartner"],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.synth_chat_file.write_text(
            "\n".join(
                [
                    "2026-06-30 10:12 SynthPartner: 你好，想咨询一下 X thread 的商单合作报价，7 月初有 campaign",
                    "2026-06-30 10:18 SynthPartner: 预算 900 USD，想本周五前确认报价和排期",
                    "2026-06-30 11:05 SynthGroupUser: 有 AI 产品方找创作者投放，预算 4500 RMB，可私聊对接",
                ]
            )
            + "\n",
            encoding="utf-8",
        )


def case_reader_doctor_and_selftest(
    sb: SyntheticSandbox, cmds: list[str], codes: list[int]
) -> str:
    # Verify isolated python3 in sandbox PATH resolves to exact sys.executable
    p_py = run_cmd(
        ["/bin/sh", "-c", 'python3 -c "import os, sys; print(os.path.realpath(sys.executable))"'],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_py.returncode == 0, f"sandbox python3 check failed: {p_py.stderr}")
    assert_true(
        p_py.stdout.strip() == str(sb.python_executable),
        f"sandbox python3 mismatch: got {p_py.stdout.strip()!r}, expected {str(sb.python_executable)!r}",
    )

    # Verify hub.sh resolves to this repo's project_dir (not an external install)
    p_info = run_cmd(
        ["/bin/bash", str(sb.hub_wrapper), "--runtime-info"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_info.returncode == 0, f"hub --runtime-info failed: {p_info.stderr}")
    info_data = parse_json_output(p_info, "hub --runtime-info")
    expected_hub_dir = str((sb.repo_root / "projects/wechat-intelligence-hub").resolve())
    assert_true(
        info_data.get("project_dir") == expected_hub_dir,
        f"hub.sh resolved wrong project_dir: {info_data.get('project_dir')!r} != {expected_hub_dir!r}",
    )

    p_ver = run_cmd(
        ["/bin/bash", str(sb.reader_wrapper), "version"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_ver.returncode == 0, f"reader version failed: rc={p_ver.returncode} stderr={p_ver.stderr}")
    ver_data = parse_json_output(p_ver, "reader version")
    assert_true(ver_data.get("ok") is True, f"reader version not ok: {ver_data}")
    version_str = (ver_data.get("data") or {}).get("version")
    assert_true(bool(version_str), f"reader version missing data.version field: {ver_data}")

    p_st = run_cmd(
        ["/bin/bash", str(sb.reader_wrapper), "self-test"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_st.returncode == 0, f"reader self-test failed: rc={p_st.returncode} stderr={p_st.stderr}")
    st_data = parse_json_output(p_st, "reader self-test")
    assert_true(st_data.get("ok") is True, f"reader self-test not ok: {st_data}")

    p_doc = run_cmd(
        ["/bin/bash", str(sb.reader_wrapper), "--config", str(sb.config_file), "doctor"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_doc.returncode == 0, f"reader doctor failed: rc={p_doc.returncode} stderr={p_doc.stderr}")
    doc_data = parse_json_output(p_doc, "reader doctor")
    assert_true(doc_data.get("ok") is True, f"reader doctor not ok: {doc_data}")
    doc_status = ((doc_data.get("data") or {}).get("status") or {}).get("status") or {}
    assert_true(
        doc_status.get("readiness") == "ready" and doc_status.get("live_read_ok") is True,
        f"reader doctor not ready on synthetic config: {doc_data}",
    )

    p_acc = run_cmd(
        ["/bin/bash", str(sb.access_wrapper), "status"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_acc.returncode == 0, f"access status failed: rc={p_acc.returncode} stderr={p_acc.stderr}")
    return f"python={platform.python_version()}, version={version_str}, self-test=ok, doctor=ok, access-status=0"


def case_reader_read_search_export(
    sb: SyntheticSandbox, cmds: list[str], codes: list[int]
) -> str:
    base = ["/bin/bash", str(sb.reader_wrapper), "--config", str(sb.config_file)]

    p_sess = run_cmd(base + ["sessions"], env=sb.env, cwd=sb.repo_root, commands_log=cmds, exit_codes_log=codes)
    assert_true(p_sess.returncode == 0, f"sessions failed: {p_sess.stderr}")
    sess_data = parse_json_output(p_sess, "sessions")
    assert_true(sess_data.get("ok") is True, f"sessions not ok: {sess_data}")
    sessions = (sess_data.get("data") or {}).get("sessions")
    assert_true(isinstance(sessions, list) and len(sessions) >= 2, f"expected >=2 synthetic sessions, got {sess_data}")

    p_contacts = run_cmd(base + ["contacts"], env=sb.env, cwd=sb.repo_root, commands_log=cmds, exit_codes_log=codes)
    assert_true(p_contacts.returncode == 0, f"contacts failed: {p_contacts.stderr}")
    contacts_data = parse_json_output(p_contacts, "contacts")
    assert_true(contacts_data.get("ok") is True, f"contacts not ok: {contacts_data}")
    contacts = (contacts_data.get("data") or {}).get("contacts")
    assert_true(isinstance(contacts, list) and len(contacts) >= 2, f"expected >=2 synthetic contacts, got {contacts_data}")

    p_hist = run_cmd(
        base + ["history", "synth_a", "--limit", "10"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_hist.returncode == 0, f"history failed: {p_hist.stderr}")
    hist_data = parse_json_output(p_hist, "history")
    assert_true(hist_data.get("ok") is True, f"history not ok: {hist_data}")
    msgs = (hist_data.get("data") or {}).get("messages")
    assert_true(isinstance(msgs, list) and len(msgs) == 3, f"expected 3 synthetic messages, got {len(msgs) if isinstance(msgs, list) else msgs}")
    assert_true(any("800 USD" in str(m) for m in msgs), "expected synthetic budget message in history")

    p_search = run_cmd(
        base + ["search", "预算"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_search.returncode == 0, f"search failed: {p_search.stderr}")
    search_data = parse_json_output(p_search, "search")
    assert_true(search_data.get("ok") is True, f"search not ok: {search_data}")
    search_payload = search_data.get("data") or {}
    hits = search_payload.get("messages") or search_payload.get("matches") or search_payload.get("results") or []
    assert_true(len(hits) >= 2, f"expected >=2 search hits for 预算, got {search_data}")

    # Positive read-only SQL query paired with the mutating SQL guard test in reader_negative_paths
    p_sql = run_cmd(
        base + ["sql", "--subdir", "contact", "SELECT username, nick_name FROM contact ORDER BY id"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_sql.returncode == 0, f"read-only SQL SELECT failed: {p_sql.stderr}")
    sql_data = parse_json_output(p_sql, "sql SELECT")
    assert_true(sql_data.get("ok") is True, f"sql SELECT not ok: {sql_data}")
    sql_rows = (sql_data.get("data") or {}).get("rows") or []
    assert_true(
        len(sql_rows) == 3 and any("Synth Alice" in str(r) for r in sql_rows),
        f"expected 3 contact rows including Synth Alice, got {sql_data}",
    )

    export_path = sb.root / "reader_export.jsonl"
    p_exp = run_cmd(
        base + ["export", "synth_a", "--format", "jsonl", "--path", str(export_path)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_exp.returncode == 0, f"export failed: {p_exp.stderr}")
    assert_true(export_path.is_file() and export_path.stat().st_size > 0, "exported JSONL file missing or empty")
    exported_lines = [json.loads(line) for line in export_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert_true(
        len(exported_lines) == 3 and any("800 USD" in str(m) for m in exported_lines),
        f"exported JSONL content invalid: {exported_lines}",
    )

    return f"sessions={len(sessions)}, contacts={len(contacts)}, history={len(msgs)}, search_hits={len(hits)}, sql_rows={len(sql_rows)}, export_bytes={export_path.stat().st_size}"


def case_reader_negative_paths(
    sb: SyntheticSandbox, cmds: list[str], codes: list[int]
) -> str:
    base = ["/bin/bash", str(sb.reader_wrapper)]

    # 1. Missing config file must fail non-zero.
    missing_cfg = sb.root / "does_not_exist_config.json"
    p_missing = run_cmd(
        base + ["--config", str(missing_cfg), "sessions"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_missing.returncode != 0, "expected non-zero exit for missing config")

    # 2. Read-only SQL guard must reject mutating SQL with unsafe_query error code.
    p_sql = run_cmd(
        base + ["--config", str(sb.config_file), "sql", "--subdir", "contact", "DROP TABLE contact"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(
        p_sql.returncode != 0,
        f"expected non-zero exit for mutating SQL, got rc=0 stdout={p_sql.stdout[:200]!r}",
    )
    combined_sql = f"{p_sql.stdout}\n{p_sql.stderr}"
    assert_true(
        "unsafe_query" in combined_sql,
        f"expected unsafe_query error code for mutating SQL, got: {combined_sql[:300]!r}",
    )

    # 3. Unknown chat target must fail non-zero.
    p_chat = run_cmd(
        base + ["--config", str(sb.config_file), "history", "nonexistent_chat_xyz"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_chat.returncode != 0, "expected non-zero exit for unknown chat target")

    return f"negative_rc=({p_missing.returncode},{p_sql.returncode},{p_chat.returncode}), sql_code=unsafe_query"


def case_hub_scan_and_db_roundtrip(
    sb: SyntheticSandbox, cmds: list[str], codes: list[int]
) -> str:
    hub = ["/bin/bash", str(sb.hub_wrapper)]
    chat_input = sb.missing_chat_file if sb.simulate_missing_chat else sb.synth_chat_file
    out_dir = sb.root / "hub_scan_out"
    db_path = sb.root / "hub_intel.db"

    p_scan = run_cmd(
        hub + ["scan", str(chat_input), "--out", str(out_dir), "--db", str(db_path)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_scan.returncode == 0, f"hub scan failed: rc={p_scan.returncode} stderr={p_scan.stderr}")
    assert_true(db_path.is_file() and db_path.stat().st_size > 0, "hub scan did not create non-empty SQLite DB")

    emitted = [p for p in out_dir.rglob("*") if p.is_file() and p.stat().st_size > 0]
    assert_true(len(emitted) >= 2, f"expected >=2 non-empty export files in {out_dir}, got {emitted}")
    signals_file = out_dir / "signals.json"
    assert_true(signals_file.is_file() and signals_file.stat().st_size > 0, "signals.json missing or empty")
    signals_payload = json.loads(signals_file.read_text(encoding="utf-8"))
    scan_signals = signals_payload.get("signals") if isinstance(signals_payload, dict) else None
    assert_true(
        isinstance(signals_payload, dict)
        and signals_payload.get("messages") == 3
        and isinstance(scan_signals, list)
        and len(scan_signals) >= 1
        and "想本周五前确认报价和排期" in json.dumps(scan_signals, ensure_ascii=False),
        f"signals.json missing expected synthetic body: {signals_payload}",
    )

    # Write-then-readback 1: db-status must match exact unindented full line (not indented runs.messages_count)
    # and match the actual SQLite messages table row count.
    p_status = run_cmd(
        hub + ["db-status", "--db", str(db_path)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_status.returncode == 0, f"db-status failed: {p_status.stderr}")
    status_lines = p_status.stdout.splitlines()
    assert_true(
        "消息：3 条" in status_lines,
        f"db-status did not prove exact full-line 3 persisted messages: {status_lines!r}",
    )
    with sqlite3.connect(db_path) as conn:
        actual_rows = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    assert_true(actual_rows == 3, f"SQLite messages table expected 3 rows, got {actual_rows}")

    # Synthetic partial-write negative check: copy DB, delete 2 message rows while leaving runs.messages_count=3,
    # and prove full-line db-status reports exact persisted count (1) and does NOT match "消息：3 条".
    partial_db = sb.root / "hub_intel_partial.db"
    shutil.copy2(db_path, partial_db)
    with sqlite3.connect(partial_db) as conn:
        conn.execute(
            "DELETE FROM messages WHERE rowid NOT IN (SELECT rowid FROM messages ORDER BY rowid LIMIT 1)"
        )
        conn.commit()
        partial_rows = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    assert_true(partial_rows == 1, f"partial-write fixture expected 1 row, got {partial_rows}")
    p_partial = run_cmd(
        hub + ["db-status", "--db", str(partial_db)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_partial.returncode == 0, f"partial db-status failed: {p_partial.stderr}")
    partial_lines = p_partial.stdout.splitlines()
    assert_true(
        "消息：1 条" in partial_lines and "消息：3 条" not in partial_lines,
        f"partial-write db-status failed exact full-line separation: {partial_lines!r}",
    )

    # Write-then-readback 2: db-search must return body/sender BEYOND the echoed query term
    p_search = run_cmd(
        hub + ["db-search", "900 USD", "--db", str(db_path)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_search.returncode == 0, f"db-search failed: {p_search.stderr}")
    assert_true(
        "SynthPartner" in p_search.stdout and "想本周五前确认报价和排期" in p_search.stdout,
        f"db-search did not read back written message body/sender: {p_search.stdout!r}",
    )

    # Write-then-readback 3: feedback-add -> feedback-list
    note_token = "synthetic-roundtrip-ok"
    p_fb_add = run_cmd(
        hub
        + [
            "feedback-add",
            "--db",
            str(db_path),
            "--target-type",
            "chat",
            "--target",
            "SynthPartner",
            "--verdict",
            "confirmed",
            "--note",
            note_token,
        ],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_fb_add.returncode == 0, f"feedback-add failed: {p_fb_add.stderr}")

    p_fb_list = run_cmd(
        hub + ["feedback-list", "--db", str(db_path)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_fb_list.returncode == 0, f"feedback-list failed: {p_fb_list.stderr}")
    assert_true(
        "SynthPartner" in p_fb_list.stdout and note_token in p_fb_list.stdout,
        f"feedback-list did not read back written feedback: {p_fb_list.stdout}",
    )

    return f"exports={len(emitted)}, db_messages=3, db_search_body=verified, feedback_roundtrip=ok"


def case_hub_reader_integration_and_export(
    sb: SyntheticSandbox, cmds: list[str], codes: list[int]
) -> str:
    hub = ["/bin/bash", str(sb.hub_wrapper)]

    # 1. End-to-end Hub -> synthetic Reader -> SQLite DB + reports
    out_dir = sb.root / "wechat_scan_out"
    db_path = sb.root / "reader_hub.db"
    p_wscan = run_cmd(
        hub
        + [
            "wechat-scan",
            "--wechat-cli",
            str(sb.reader_cfg_shim),
            "--keyword",
            "预算",
            "--out",
            str(out_dir),
            "--db",
            str(db_path),
        ],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_wscan.returncode == 0, f"wechat-scan failed: rc={p_wscan.returncode} stderr={p_wscan.stderr}")
    assert_true(db_path.is_file() and db_path.stat().st_size > 0, "wechat-scan DB missing or empty")
    signals_file = out_dir / "signals.json"
    assert_true(signals_file.is_file() and signals_file.stat().st_size > 0, "wechat-scan signals.json missing")
    wscan_payload = json.loads(signals_file.read_text(encoding="utf-8"))
    wscan_signals = wscan_payload.get("signals") if isinstance(wscan_payload, dict) else None
    assert_true(
        isinstance(wscan_payload, dict)
        and wscan_payload.get("messages", 0) >= 2
        and isinstance(wscan_signals, list)
        and len(wscan_signals) >= 1
        and "周五前给合作报价可以吗" in json.dumps(wscan_signals, ensure_ascii=False),
        f"wechat-scan signals.json missing synthetic body: {wscan_payload}",
    )

    # Prove wechat-scan actually persisted messages into reader_hub.db via exact full-line db-status + SQLite count
    p_wstatus = run_cmd(
        hub + ["db-status", "--db", str(db_path)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_wstatus.returncode == 0, f"reader_hub db-status failed: {p_wstatus.stderr}")
    wstatus_lines = p_wstatus.stdout.splitlines()
    assert_true(
        "消息：2 条" in wstatus_lines,
        f"wechat-scan db-status did not prove exact full-line 2 persisted messages: {wstatus_lines!r}",
    )
    with sqlite3.connect(db_path) as conn:
        wactual_rows = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    assert_true(wactual_rows == 2, f"reader_hub SQLite messages table expected 2 rows, got {wactual_rows}")

    p_wsearch = run_cmd(
        hub + ["db-search", "800 USD", "--db", str(db_path)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_wsearch.returncode == 0, f"reader_hub db-search failed: {p_wsearch.stderr}")
    assert_true(
        "周五前给合作报价可以吗" in p_wsearch.stdout,
        f"wechat-scan db-search did not read back persisted message body: {p_wsearch.stdout!r}",
    )

    # 2. render-bundle boundary check:
    # Full HTML generation requires optional nh3 + pandoc + semantic report layout (out of synthetic scope).
    # When nh3 is absent, verify fail-closed security refusal (no unsafe HTML fallback).
    # When nh3 is present, verify render-bundle cleanly rejects a non-semantic scan dir without writing HTML.
    bundle_html = out_dir / "synthetic-bundle.html"
    has_nh3 = importlib.util.find_spec("nh3") is not None
    p_bundle = run_cmd(
        hub + ["render-bundle", str(out_dir), "--out", str(bundle_html), "--title", "Synthetic Verify Bundle"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(
        p_bundle.returncode != 0 and not bundle_html.exists(),
        f"render-bundle unexpectedly succeeded or wrote HTML without semantic report/pandoc: rc={p_bundle.returncode}",
    )
    if not has_nh3:
        assert_true(
            "nh3" in p_bundle.stderr and "unsafe HTML fallback is disabled" in p_bundle.stderr,
            f"render-bundle failed unexpectedly without nh3: rc={p_bundle.returncode} stderr={p_bundle.stderr}",
        )
        bundle_status = "fail_closed_no_nh3"
    else:
        assert_true(
            "没有可发布的语义报告" in p_bundle.stderr or "pandoc" in p_bundle.stderr,
            f"render-bundle failed unexpectedly with nh3 installed: rc={p_bundle.returncode} stderr={p_bundle.stderr}",
        )
        bundle_status = "not_executed_html_requires_semantic_report_and_pandoc"

    # 3. Vault status + vault-scan with bundled fictional fake_vault_cli.py
    p_vstat = run_cmd(
        hub + ["vault-status", "--vault-cli", str(sb.fake_vault_cli)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_vstat.returncode == 0, f"vault-status failed: {p_vstat.stderr}")

    vault_out = sb.root / "vault_scan_out"
    p_vscan = run_cmd(
        hub + ["vault-scan", "--vault-cli", str(sb.fake_vault_cli), "--out", str(vault_out), "--no-db"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_vscan.returncode == 0, f"vault-scan failed: {p_vscan.stderr}")
    vault_signals_file = vault_out / "signals.json"
    assert_true(vault_signals_file.is_file() and vault_signals_file.stat().st_size > 0, "vault-scan signals.json missing or empty")
    vault_payload = json.loads(vault_signals_file.read_text(encoding="utf-8"))
    vault_signals = vault_payload.get("signals") if isinstance(vault_payload, dict) else None
    assert_true(
        isinstance(vault_payload, dict)
        and vault_payload.get("messages", 0) >= 3
        and isinstance(vault_signals, list)
        and len(vault_signals) >= 1
        and "NovaAI" in json.dumps(vault_signals, ensure_ascii=False),
        f"vault-scan signals.json missing parsed fictional records: {vault_payload}",
    )

    return f"wechat_scan_db=2, bundle={bundle_status}, vault_signals={len(vault_signals)}"


def case_reply_draft_store_roundtrip(
    sb: SyntheticSandbox, cmds: list[str], codes: list[int]
) -> str:
    hub = ["/bin/bash", str(sb.hub_wrapper)]
    draft_store = sb.root / "draft_store"
    draft_store.mkdir(mode=0o700)
    draft_text_file = sb.root / "draft_body.txt"
    draft_text = "Synthetic draft reply: 下午三点发送报价单。"
    draft_text_file.write_text(draft_text, encoding="utf-8")

    # Prepare with --visual-observation so NativeAdapter / macOS Swift helper is NEVER invoked.
    p_prep = run_cmd(
        hub
        + [
            "reply-draft",
            "--store",
            str(draft_store),
            "prepare",
            "--account",
            "synth_me",
            "--chat",
            "synth_a",
            "--chat-label",
            "Synth Alice",
            "--text-file",
            str(draft_text_file),
            "--visual-observation",
            "synthetic:obs-verify-1",
        ],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(
        p_prep.returncode == 0,
        f"reply-draft prepare failed: rc={p_prep.returncode} stdout={p_prep.stdout} stderr={p_prep.stderr}",
    )
    prep_data = parse_json_output(p_prep, "reply-draft prepare")
    draft_id = prep_data.get("id")
    draft_sha = prep_data.get("sha")
    assert_true(
        bool(draft_id) and bool(draft_sha) and prep_data.get("state") == "draft" and prep_data.get("sent") is False,
        f"unexpected prepare payload: {prep_data}",
    )

    # Read back with show
    p_show1 = run_cmd(
        hub + ["reply-draft", "--store", str(draft_store), "show", str(draft_id)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_show1.returncode == 0, f"reply-draft show failed: {p_show1.stderr}")
    show1_data = parse_json_output(p_show1, "reply-draft show (draft)")
    assert_true(show1_data.get("text") == draft_text and show1_data.get("state") == "draft", f"show mismatch: {show1_data}")

    # Approve and read back
    p_app = run_cmd(
        hub
        + [
            "reply-draft",
            "--store",
            str(draft_store),
            "approve",
            str(draft_id),
            "--sha",
            str(draft_sha),
            "--confirm-current-account-and-chat",
            "--confirm-no-attachments",
            "--confirm-fresh-visual-review",
        ],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_app.returncode == 0, f"reply-draft approve failed: stdout={p_app.stdout} stderr={p_app.stderr}")
    app_data = parse_json_output(p_app, "reply-draft approve")
    assert_true(
        app_data.get("state") == "approved" and bool(app_data.get("approval")),
        f"unexpected approve payload: {app_data}",
    )

    # Cancel and read back
    p_can = run_cmd(
        hub + ["reply-draft", "--store", str(draft_store), "cancel", str(draft_id)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_can.returncode == 0, f"reply-draft cancel failed: stdout={p_can.stdout} stderr={p_can.stderr}")
    can_data = parse_json_output(p_can, "reply-draft cancel")
    assert_true(can_data.get("state") == "cancelled" and can_data.get("sent") is False, f"unexpected cancel payload: {can_data}")

    p_show2 = run_cmd(
        hub + ["reply-draft", "--store", str(draft_store), "show", str(draft_id)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_show2.returncode == 0, f"reply-draft show after cancel failed: {p_show2.stderr}")
    show2_data = parse_json_output(p_show2, "reply-draft show (cancelled)")
    assert_true(show2_data.get("state") == "cancelled", f"expected cancelled state after readback: {show2_data}")

    return f"draft_id={draft_id[:8]}, states=draft->approved->cancelled, sent=False"


def case_hub_negative_paths(
    sb: SyntheticSandbox, cmds: list[str], codes: list[int]
) -> str:
    hub = ["/bin/bash", str(sb.hub_wrapper)]

    # 1. Missing input file to scan must fail non-zero.
    p_missing = run_cmd(
        hub + ["scan", str(sb.root / "missing_chat.txt"), "--out", str(sb.root / "fail_scan_out")],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_missing.returncode != 0, "expected non-zero exit for missing scan input")

    # 2. Failing vault CLI must propagate non-zero exit.
    failing_vault = sb.root / "failing_vault.py"
    failing_vault.write_text(
        "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('synthetic vault error\\n')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    failing_vault.chmod(0o700)
    p_vfail = run_cmd(
        hub + ["vault-status", "--vault-cli", str(failing_vault)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_vfail.returncode != 0, "expected non-zero exit for failing vault CLI")

    # 3. Unknown draft ID in reply-draft store must fail non-zero.
    draft_store = sb.root / "neg_draft_store"
    draft_store.mkdir(mode=0o700)
    p_dfail = run_cmd(
        hub + ["reply-draft", "--store", str(draft_store), "show", "nonexistent-draft-id"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_dfail.returncode != 0, "expected non-zero exit for unknown draft id")

    return f"negative_rc=({p_missing.returncode},{p_vfail.returncode},{p_dfail.returncode})"


CASES: list[tuple[str, Callable[[SyntheticSandbox, list[str], list[int]], str]]] = [
    ("reader_doctor_and_selftest", case_reader_doctor_and_selftest),
    ("reader_read_search_export", case_reader_read_search_export),
    ("reader_negative_paths", case_reader_negative_paths),
    ("hub_scan_and_db_roundtrip", case_hub_scan_and_db_roundtrip),
    ("hub_reader_integration_and_export", case_hub_reader_integration_and_export),
    ("reply_draft_store_roundtrip", case_reply_draft_store_roundtrip),
    ("hub_negative_paths", case_hub_negative_paths),
]


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run isolated synthetic verification suite.")
    parser.add_argument("--list", action="store_true", help="List available verification cases and exit 0.")
    parser.add_argument("--case", action="append", default=[], help="Exact case name to run (repeatable).")
    parser.add_argument("--filter", default=None, help="Glob pattern to select cases by name.")
    parser.add_argument("--skip-all", action="store_true", help="Mark all selected cases skipped (triggers exit 2).")
    parser.add_argument("--evidence-dir", type=Path, default=None, help="Directory to save persistent summary.json.")
    parser.add_argument(
        "--simulate-missing-chat",
        action="store_true",
        help="Point hub_scan_and_db_roundtrip at a missing sandbox-local file to prove real negative failure returns exit 1.",
    )
    parser.add_argument("--keep-sandbox", action="store_true", help="Keep temporary sandbox directory for inspection.")
    return parser.parse_args(argv)


def emit_summary(summary: dict[str, Any], evidence_dir: Path | None) -> int:
    payload = json.dumps(summary, ensure_ascii=False, indent=2)
    if evidence_dir is not None:
        try:
            evidence_dir.mkdir(parents=True, exist_ok=True)
            (evidence_dir / "summary.json").write_text(payload + "\n", encoding="utf-8")
        except OSError as exc:
            err_summary = dict(summary)
            err_summary["exit_code"] = 3
            err_summary["reason"] = "evidence_write_failed"
            err_summary["evidence_error"] = str(exc)
            print(json.dumps(err_summary, ensure_ascii=False, indent=2))
            return 3
    print(payload)
    return int(summary["exit_code"])


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    if args.list:
        for name, _ in CASES:
            print(name)
        return 0

    repo_root = repo_root_from_script()
    py_exe = str(Path(sys.executable).resolve())
    py_ver = platform.python_version()
    known_names = {name for name, _ in CASES}

    # Reject unknown --case names instead of silently dropping them.
    unknown_cases = [name for name in args.case if name not in known_names]
    if unknown_cases:
        return emit_summary(
            {
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "repo_root": str(repo_root),
                "python_executable": py_exe,
                "python_version": py_ver,
                "selected": 0,
                "executed": 0,
                "passed": 0,
                "failed": 0,
                "skipped": 0,
                "env_errors": 0,
                "exit_code": 2,
                "reason": "unknown_case",
                "unknown_cases": unknown_cases,
                "results": [],
            },
            args.evidence_dir,
        )

    selected = list(CASES)
    if args.case:
        req_set = set(args.case)
        selected = [(name, fn) for name, fn in selected if name in req_set]
    if args.filter is not None:
        selected = [(name, fn) for name, fn in selected if fnmatch.fnmatch(name, args.filter)]

    if not selected:
        return emit_summary(
            {
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "repo_root": str(repo_root),
                "python_executable": py_exe,
                "python_version": py_ver,
                "selected": 0,
                "executed": 0,
                "passed": 0,
                "failed": 0,
                "skipped": 0,
                "env_errors": 0,
                "exit_code": 2,
                "reason": "zero_cases_selected",
                "results": [],
            },
            args.evidence_dir,
        )

    results: list[CaseResult] = []
    if args.skip_all:
        for name, _ in selected:
            results.append(
                CaseResult(
                    name=name,
                    status="skipped",
                    duration_ms=0,
                    detail="skipped via --skip-all",
                    commands=[],
                    exit_codes=[],
                )
            )
        return emit_summary(
            {
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "repo_root": str(repo_root),
                "python_executable": py_exe,
                "python_version": py_ver,
                "selected": len(selected),
                "executed": 0,
                "passed": 0,
                "failed": 0,
                "skipped": len(results),
                "env_errors": 0,
                "exit_code": 2,
                "reason": "all_cases_skipped",
                "results": [asdict(r) for r in results],
            },
            args.evidence_dir,
        )

    sandbox: SyntheticSandbox | None = None
    try:
        sandbox = SyntheticSandbox(repo_root, simulate_missing_chat=args.simulate_missing_chat)
        for name, fn in selected:
            t0 = datetime.now(timezone.utc)
            case_cmds: list[str] = []
            case_codes: list[int] = []
            try:
                detail = fn(sandbox, case_cmds, case_codes)
                ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
                results.append(
                    CaseResult(
                        name=name,
                        status="passed",
                        duration_ms=ms,
                        detail=detail,
                        commands=case_cmds,
                        exit_codes=case_codes,
                    )
                )
            except VerificationFailure as exc:
                ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
                results.append(
                    CaseResult(
                        name=name,
                        status="failed",
                        duration_ms=ms,
                        detail=str(exc),
                        commands=case_cmds,
                        exit_codes=case_codes,
                    )
                )
            except EnvironmentAnomaly as exc:
                ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
                results.append(
                    CaseResult(
                        name=name,
                        status="env_error",
                        duration_ms=ms,
                        detail=str(exc),
                        commands=case_cmds,
                        exit_codes=case_codes,
                    )
                )
            except Exception as exc:
                ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
                results.append(
                    CaseResult(
                        name=name,
                        status="env_error",
                        duration_ms=ms,
                        detail=f"unexpected harness exception: {exc}\n{traceback.format_exc()}",
                        commands=case_cmds,
                        exit_codes=case_codes,
                    )
                )
    except EnvironmentAnomaly as exc:
        results.append(
            CaseResult(
                name="sandbox_setup",
                status="env_error",
                duration_ms=0,
                detail=str(exc),
                commands=[],
                exit_codes=[],
            )
        )
    finally:
        if sandbox is not None and not args.keep_sandbox:
            sandbox.cleanup()

    passed = sum(1 for r in results if r.status == "passed")
    failed = sum(1 for r in results if r.status == "failed")
    skipped = sum(1 for r in results if r.status == "skipped")
    env_errors = sum(1 for r in results if r.status == "env_error")
    executed = passed + failed

    if env_errors > 0:
        exit_code = 3
        reason = "environment_anomaly"
    elif failed > 0:
        exit_code = 1
        reason = "verification_failed"
    elif executed == 0:
        exit_code = 2
        reason = "zero_cases_executed"
    else:
        exit_code = 0
        reason = "all_passed"

    return emit_summary(
        {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "repo_root": str(repo_root),
            "python_executable": py_exe,
            "python_version": py_ver,
            "selected": len(selected),
            "executed": executed,
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "env_errors": env_errors,
            "exit_code": exit_code,
            "reason": reason,
            "results": [asdict(r) for r in results],
        },
        args.evidence_dir,
    )


if __name__ == "__main__":
    raise SystemExit(main())

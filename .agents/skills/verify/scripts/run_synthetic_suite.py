#!/usr/bin/env python3
"""Isolated synthetic verification suite for wechat-intelligence-hub and rion-wechat-reader.

Safety contract:
- Never reads real host WeChat/WhatsApp databases, Keychain, app data, credentials, or user HOME.
- Builds fresh synthetic SQLite databases and chat text fixtures inside a resolved temporary sandbox.
- Runs all CLIs and skill wrappers with isolated HOME, XDG_*, CODEX_HOME, and explicit config paths.
- Exit codes:
  0: executed > 0, failed == 0, env_errors == 0
  1: one or more verification cases failed (assertion / unexpected CLI behavior)
  2: zero cases executed (0 matched or all selected cases skipped) or invalid selection
  3: environment / harness anomaly (missing repo entry point, isolation violation, harness error)
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import shutil
import sqlite3
import stat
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
    repo_root: Path,
    reader_config: Path,
    reader_keys: Path,
    profile_path: Path,
) -> dict[str, str]:
    fake_home = sandbox / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    for rel in (".config", ".local/share", ".local/state", ".cache", ".codex"):
        (fake_home / rel).mkdir(parents=True, exist_ok=True)

    # Keep only standard system paths + current python3's bin dir so global user CLIs are not picked up.
    py_dir = str(Path(sys.executable).resolve().parent)
    safe_path = os.pathsep.join(
        dict.fromkeys([py_dir, "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    )
    env = {
        "PATH": safe_path,
        "HOME": str(fake_home),
        "USER": os.environ.get("USER", "synthetic"),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "XDG_CONFIG_HOME": str(fake_home / ".config"),
        "XDG_DATA_HOME": str(fake_home / ".local/share"),
        "XDG_STATE_HOME": str(fake_home / ".local/state"),
        "XDG_CACHE_HOME": str(fake_home / ".cache"),
        "CODEX_HOME": str(fake_home / ".codex"),
        "WECHAT_HUB_HOME": str(repo_root / "projects/wechat-intelligence-hub"),
        "WECHAT_HUB_PROFILE": str(profile_path),
        "RION_WECHAT_READER_CONFIG": str(reader_config),
        "RION_WECHAT_READER_KEYS": str(reader_keys),
        "PYTHONUTF8": "1",
        "PYTHONNOUSERSITE": "1",
    }
    return env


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
    assert_true(bool(raw), f"{label}: expected non-empty JSON stdout, got empty (stderr={proc.stderr.strip()!r})")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise VerificationFailure(f"{label}: invalid JSON output: {exc}; stdout={raw[:300]!r}") from exc


class SyntheticSandbox:
    def __init__(self, repo_root: Path, custom_chat_file: Path | None = None) -> None:
        self.repo_root = repo_root
        self.root = Path(tempfile.mkdtemp(prefix="wih-verify-")).resolve()
        self.root.chmod(0o700)
        self.custom_chat_file = custom_chat_file

        self.reader_script = repo_root / "projects/rion-wechat-reader/rion_wechat_reader.py"
        self.reader_wrapper = repo_root / "skills/wechat-cli/scripts/reader.sh"
        self.access_wrapper = repo_root / "skills/wechat-cli/scripts/access.sh"
        self.hub_script = repo_root / "projects/wechat-intelligence-hub/wechat_intelligence_hub.py"
        self.hub_wrapper = repo_root / "skills/wechat-intelligence-hub/scripts/hub.sh"
        self.fake_vault_cli = repo_root / "projects/wechat-intelligence-hub/samples/fake_vault_cli.py"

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
        self.reader_shim = self.root / "synth_reader_cli.sh"

        self._build_reader_fixtures()
        self._build_hub_fixtures()
        self.env = build_isolated_env(
            self.root,
            self.repo_root,
            self.config_file,
            self.keys_file,
            self.profile_file,
        )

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

        # Executable shim used by Hub's --wechat-cli so it strictly uses this repo's reader + synthetic config.
        self.reader_shim.write_text(
            f"#!/bin/sh\nexec \"{sys.executable}\" \"{self.reader_script}\" --config \"{self.config_file}\" \"$@\"\n",
            encoding="utf-8",
        )
        self.reader_shim.chmod(0o700)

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


def case_reader_doctor_and_selftest(sb: SyntheticSandbox) -> tuple[str, list[str], list[int]]:
    cmds: list[str] = []
    codes: list[int] = []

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
    return f"version={version_str}, self-test=ok, doctor=ok, access-status=0", cmds, codes


def case_reader_read_search_export(sb: SyntheticSandbox) -> tuple[str, list[str], list[int]]:
    cmds: list[str] = []
    codes: list[int] = []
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

    return f"sessions={len(sessions)}, contacts={len(contacts)}, history={len(msgs)}, search_hits={len(hits)}, export_bytes={export_path.stat().st_size}", cmds, codes


def case_reader_negative_paths(sb: SyntheticSandbox) -> tuple[str, list[str], list[int]]:
    cmds: list[str] = []
    codes: list[int] = []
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

    # 2. Read-only SQL guard must reject mutating SQL statement non-zero.
    p_sql = run_cmd(
        base + ["--config", str(sb.config_file), "sql", "--subdir", "contact", "DROP TABLE contact"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_sql.returncode != 0, f"expected non-zero exit for mutating SQL, got rc=0 stdout={p_sql.stdout[:200]!r}")

    # 3. Unknown chat target must fail non-zero.
    p_chat = run_cmd(
        base + ["--config", str(sb.config_file), "history", "nonexistent_chat_xyz"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_chat.returncode != 0, "expected non-zero exit for unknown chat target")

    return f"negative_rc=({p_missing.returncode},{p_sql.returncode},{p_chat.returncode})", cmds, codes


def case_hub_scan_and_db_roundtrip(sb: SyntheticSandbox) -> tuple[str, list[str], list[int]]:
    cmds: list[str] = []
    codes: list[int] = []
    hub = ["/bin/bash", str(sb.hub_wrapper)]
    chat_input = sb.custom_chat_file if sb.custom_chat_file is not None else sb.synth_chat_file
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
    assert_true(bool(signals_payload), "signals.json parsed as empty")

    # Write-then-readback 1: db-status
    p_status = run_cmd(
        hub + ["db-status", "--db", str(db_path)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_status.returncode == 0, f"db-status failed: {p_status.stderr}")
    assert_true("3" in p_status.stdout or "消息" in p_status.stdout, f"unexpected db-status output: {p_status.stdout}")

    # Write-then-readback 2: db-search
    p_search = run_cmd(
        hub + ["db-search", "900 USD", "--db", str(db_path)],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    assert_true(p_search.returncode == 0, f"db-search failed: {p_search.stderr}")
    assert_true("900 USD" in p_search.stdout, f"db-search did not return written synthetic message: {p_search.stdout}")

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

    return f"exports={len(emitted)}, db_bytes={db_path.stat().st_size}, feedback_roundtrip=ok", cmds, codes


def case_hub_reader_integration_and_export(sb: SyntheticSandbox) -> tuple[str, list[str], list[int]]:
    cmds: list[str] = []
    codes: list[int] = []
    hub = ["/bin/bash", str(sb.hub_wrapper)]

    # 1. End-to-end Hub -> synthetic Reader -> SQLite DB + reports
    out_dir = sb.root / "wechat_scan_out"
    db_path = sb.root / "reader_hub.db"
    p_wscan = run_cmd(
        hub
        + [
            "wechat-scan",
            "--wechat-cli",
            str(sb.reader_shim),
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
    assert_true("800 USD" in signals_file.read_text(encoding="utf-8"), "wechat-scan signals.json missing synthetic message")

    # 2. Render flagship HTML bundle: succeed with nh3, or fail closed without nh3 (no unsafe HTML fallback).
    bundle_html = out_dir / "synthetic-bundle.html"
    p_bundle = run_cmd(
        hub + ["render-bundle", str(out_dir), "--out", str(bundle_html), "--title", "Synthetic Verify Bundle"],
        env=sb.env,
        cwd=sb.repo_root,
        commands_log=cmds,
        exit_codes_log=codes,
    )
    if p_bundle.returncode == 0:
        assert_true(bundle_html.is_file() and bundle_html.stat().st_size > 200, "bundle HTML missing or too small")
        html_text = bundle_html.read_text(encoding="utf-8")
        assert_true("Synthetic Verify Bundle" in html_text, "bundle HTML missing expected title")
        bundle_status = f"html_bytes={bundle_html.stat().st_size}"
    else:
        assert_true(
            "nh3" in p_bundle.stderr and "unsafe HTML fallback is disabled" in p_bundle.stderr,
            f"render-bundle failed unexpectedly: rc={p_bundle.returncode} stderr={p_bundle.stderr}",
        )
        assert_true(not bundle_html.exists(), "render-bundle should not write unsafe HTML when nh3 is absent")
        bundle_status = "fail_closed_no_nh3"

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
    assert_true((vault_out / "signals.json").is_file(), "vault-scan signals.json missing")

    return f"wechat_scan=ok, bundle={bundle_status}, vault_scan=ok", cmds, codes


def case_reply_draft_store_roundtrip(sb: SyntheticSandbox) -> tuple[str, list[str], list[int]]:
    cmds: list[str] = []
    codes: list[int] = []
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
    assert_true(p_prep.returncode == 0, f"reply-draft prepare failed: rc={p_prep.returncode} stdout={p_prep.stdout} stderr={p_prep.stderr}")
    prep_data = parse_json_output(p_prep, "reply-draft prepare")
    draft_id = prep_data.get("id")
    draft_sha = prep_data.get("sha")
    assert_true(bool(draft_id) and bool(draft_sha) and prep_data.get("state") == "draft" and prep_data.get("sent") is False, f"unexpected prepare payload: {prep_data}")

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

    return f"draft_id={draft_id[:8]}, states=draft->approved->cancelled, sent=False", cmds, codes


def case_hub_negative_paths(sb: SyntheticSandbox) -> tuple[str, list[str], list[int]]:
    cmds: list[str] = []
    codes: list[int] = []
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
    failing_vault.write_text("#!/usr/bin/env python3\nimport sys\nsys.stderr.write('synthetic vault error\\n')\nsys.exit(1)\n", encoding="utf-8")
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

    return f"negative_rc=({p_missing.returncode},{p_vfail.returncode},{p_dfail.returncode})", cmds, codes


CASES: list[tuple[str, Callable[[SyntheticSandbox], tuple[str, list[str], list[int]]]]] = [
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
    parser.add_argument("--fixture-chat", type=Path, default=None, help="Override synthetic chat input file for hub_scan_and_db_roundtrip.")
    parser.add_argument("--keep-sandbox", action="store_true", help="Keep temporary sandbox directory for inspection.")
    return parser.parse_args(argv)


def select_cases(
    requested_cases: list[str],
    pattern: str | None,
) -> list[tuple[str, Callable[[SyntheticSandbox], tuple[str, list[str], list[int]]]]]:
    selected = list(CASES)
    if requested_cases:
        req_set = set(requested_cases)
        selected = [(name, fn) for name, fn in selected if name in req_set]
    if pattern is not None:
        selected = [(name, fn) for name, fn in selected if fnmatch.fnmatch(name, pattern)]
    return selected


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    if args.list:
        for name, _ in CASES:
            print(name)
        return 0

    selected = select_cases(args.case, args.filter)
    repo_root = repo_root_from_script()
    results: list[CaseResult] = []
    sandbox: SyntheticSandbox | None = None

    if not selected:
        summary = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "repo_root": str(repo_root),
            "selected": 0,
            "executed": 0,
            "passed": 0,
            "failed": 0,
            "skipped": 0,
            "env_errors": 0,
            "exit_code": 2,
            "reason": "zero_cases_selected",
            "results": [],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if args.evidence_dir:
            args.evidence_dir.mkdir(parents=True, exist_ok=True)
            (args.evidence_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 2

    if args.skip_all:
        for name, _ in selected:
            results.append(CaseResult(name=name, status="skipped", duration_ms=0, detail="skipped via --skip-all", commands=[], exit_codes=[]))
        summary = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "repo_root": str(repo_root),
            "selected": len(selected),
            "executed": 0,
            "passed": 0,
            "failed": 0,
            "skipped": len(results),
            "env_errors": 0,
            "exit_code": 2,
            "reason": "all_cases_skipped",
            "results": [asdict(r) for r in results],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if args.evidence_dir:
            args.evidence_dir.mkdir(parents=True, exist_ok=True)
            (args.evidence_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 2

    try:
        sandbox = SyntheticSandbox(repo_root, custom_chat_file=args.fixture_chat)
        for name, fn in selected:
            t0 = datetime.now(timezone.utc)
            try:
                detail, cmds, codes = fn(sandbox)
                ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
                results.append(CaseResult(name=name, status="passed", duration_ms=ms, detail=detail, commands=cmds, exit_codes=codes))
            except VerificationFailure as exc:
                ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
                results.append(CaseResult(name=name, status="failed", duration_ms=ms, detail=str(exc), commands=[], exit_codes=[]))
            except EnvironmentAnomaly as exc:
                ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
                results.append(CaseResult(name=name, status="env_error", duration_ms=ms, detail=str(exc), commands=[], exit_codes=[]))
            except Exception as exc:
                ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
                results.append(
                    CaseResult(
                        name=name,
                        status="env_error",
                        duration_ms=ms,
                        detail=f"unexpected harness exception: {exc}\n{traceback.format_exc()}",
                        commands=[],
                        exit_codes=[],
                    )
                )
    except EnvironmentAnomaly as exc:
        results.append(CaseResult(name="sandbox_setup", status="env_error", duration_ms=0, detail=str(exc), commands=[], exit_codes=[]))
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

    summary = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "repo_root": str(repo_root),
        "selected": len(selected),
        "executed": executed,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "env_errors": env_errors,
        "exit_code": exit_code,
        "reason": reason,
        "results": [asdict(r) for r in results],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.evidence_dir:
        args.evidence_dir.mkdir(parents=True, exist_ok=True)
        (args.evidence_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

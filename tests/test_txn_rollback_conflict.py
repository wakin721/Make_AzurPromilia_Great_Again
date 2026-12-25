#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for the transaction-rollback conflict reported in issue #1.

Issue #1: when globalgamemanagers is modified externally after boot.config has
already been replaced, the immediate rollback in commit_two_files_transactional()
restored BOTH files from the pre-transaction copies, destroying the external
write and deleting .txn.json with it.

These tests reproduce the reported scenario against a throwaway temp directory
(no game, no launcher needed) and pin the corrected behaviour:
  - the external write is preserved,
  - only files this transaction actually wrote are undone,
  - .txn.json / .txn_rollback evidence is kept when a conflict is seen.

Run standalone (Windows or Linux):  python tests/test_txn_rollback_conflict.py
Or under pytest:                    pytest tests/test_txn_rollback_conflict.py
"""
import hashlib
import os
import pathlib
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "AzurOptMod"))

import subprocess as _subprocess  # noqa: F401 -- import the REAL subprocess first:
# CPython detects Windows by the presence of `msvcrt` in sys.modules (bpo-8110),
# so the stubs below must not be installed before subprocess has been imported.

if os.name != "nt":  # mod_tool imports winreg/msvcrt at module level; stub them off-Windows
    import types
    sys.modules.setdefault("winreg", types.ModuleType("winreg"))
    sys.modules.setdefault("msvcrt", types.ModuleType("msvcrt"))

import mod_tool

OLD_BOOT = b"old boot"
OLD_GGM = b"old ggm"
NEW_BOOT = b"new boot payload"
NEW_GGM = b"new ggm payload"
EXTERNAL = b"external update"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Harness:
    """Redirect mod_tool's module-level paths into a throwaway directory."""

    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)
        self.game_root = root / "game"
        self.data_dir = self.game_root / "AzurPromilia_Data"
        self.data_dir.mkdir(parents=True)
        self.boot_dst = self.data_dir / "boot.config"
        self.ggm_dst = self.data_dir / "globalgamemanagers"
        mod_dir = root / "mod"
        mod_dir.mkdir()
        self._saved = {}
        for name in ("GAME_ROOT", "STATE_FILE", "TXN_FILE", "TXN_ROLLBACK_DIR"):
            self._saved[name] = getattr(mod_tool, name)
        mod_tool.GAME_ROOT = self.game_root
        mod_tool.STATE_FILE = mod_dir / "state.json"
        mod_tool.TXN_FILE = mod_dir / ".txn.json"
        mod_tool.TXN_ROLLBACK_DIR = mod_dir / ".txn_rollback"
        return self

    def __exit__(self, *exc):
        for name, value in self._saved.items():
            setattr(mod_tool, name, value)
        self._tmp.cleanup()


def expected_live_of(boot_bytes: bytes, ggm_bytes: bytes) -> dict:
    return {
        "boot": {"exists": True, "sha256": sha(boot_bytes)},
        "ggm": {"exists": True, "sha256": sha(ggm_bytes)},
    }


def new_state_payload() -> dict:
    return {"boot_sha256": sha(NEW_BOOT), "ggm_sha256": sha(NEW_GGM)}


def test_success_path_is_unchanged():
    """Control: a clean commit still commits and cleans up."""
    with Harness() as h:
        h.boot_dst.write_bytes(OLD_BOOT)
        h.ggm_dst.write_bytes(OLD_GGM)
        mod_tool.commit_two_files_transactional(
            h.boot_dst, NEW_BOOT, h.ggm_dst, NEW_GGM, new_state_payload(),
            expected_live_of(OLD_BOOT, OLD_GGM),
        )
        assert h.boot_dst.read_bytes() == NEW_BOOT
        assert h.ggm_dst.read_bytes() == NEW_GGM
        assert not mod_tool.TXN_FILE.exists()
        assert not mod_tool.TXN_ROLLBACK_DIR.exists()
    return "success-path control OK"


def test_external_conflict_preserves_foreign_write():
    """Issue #1 scenario: the external write to globalgamemanagers must
    survive the rollback; boot.config (the only file this transaction wrote)
    is restored; .txn.json / .txn_rollback evidence is kept."""
    with Harness() as h:
        h.boot_dst.write_bytes(OLD_BOOT)
        h.ggm_dst.write_bytes(OLD_GGM)

        # Simulate the concurrent writer exactly as the issue describes it:
        # the external write lands after boot.config has been replaced for
        # this transaction and before globalgamemanagers is re-checked.
        original_replace = os.replace
        injected = False

        def replace_with_intruder(src, dst):
            nonlocal injected
            result = original_replace(src, dst)
            if dst == h.boot_dst and not injected:
                injected = True
                h.ggm_dst.write_bytes(EXTERNAL)
            return result

        os.replace = replace_with_intruder
        try:
            try:
                mod_tool.commit_two_files_transactional(
                    h.boot_dst, NEW_BOOT, h.ggm_dst, NEW_GGM, new_state_payload(),
                    expected_live_of(OLD_BOOT, OLD_GGM),
                )
            except RuntimeError as exc:
                message = str(exc)
            else:
                raise AssertionError("transaction should have aborted on the external modification")

            # The issue's regression assertion: the external write is untouched.
            assert h.ggm_dst.read_bytes() == EXTERNAL, (
                "globalgamemanagers 的外部写入被回滚覆盖（issue #1 复现）"
            )
            # boot.config is confirmed to still hold this transaction's content,
            # so it is the only file auto-restored.
            assert h.boot_dst.read_bytes() == OLD_BOOT
            # Evidence is preserved for manual review.
            assert mod_tool.TXN_FILE.exists(), "事务记录 .txn.json 被清理，冲突现场丢失"
            rb_ggm = mod_tool.TXN_ROLLBACK_DIR / "globalgamemanagers.pre"
            assert rb_ggm.exists() and rb_ggm.read_bytes() == OLD_GGM
            assert "外部修改" in message
        finally:
            os.replace = original_replace
    return "external-conflict behaviour OK"


def test_failure_without_external_change_still_full_rolls_back():
    """No foreign content: a failure after both files were replaced still
    restores both files and cleans the transaction, as before."""
    with Harness() as h:
        h.boot_dst.write_bytes(OLD_BOOT)
        h.ggm_dst.write_bytes(OLD_GGM)

        original_awj = mod_tool.atomic_write_json

        def fail_state_write(dst, obj):
            if dst == mod_tool.STATE_FILE:
                raise RuntimeError("injected state write failure")
            return original_awj(dst, obj)

        mod_tool.atomic_write_json = fail_state_write
        try:
            try:
                mod_tool.commit_two_files_transactional(
                    h.boot_dst, NEW_BOOT, h.ggm_dst, NEW_GGM, new_state_payload(),
                    expected_live_of(OLD_BOOT, OLD_GGM),
                )
            except RuntimeError as exc:
                message = str(exc)
            else:
                raise AssertionError("transaction should have failed on the injected error")

            assert "injected state write failure" in message
            assert h.boot_dst.read_bytes() == OLD_BOOT
            assert h.ggm_dst.read_bytes() == OLD_GGM
            assert not mod_tool.TXN_FILE.exists()
            assert not mod_tool.TXN_ROLLBACK_DIR.exists()
        finally:
            mod_tool.atomic_write_json = original_awj
    return "full-rollback control OK"


TESTS = [
    test_success_path_is_unchanged,
    test_external_conflict_preserves_foreign_write,
    test_failure_without_external_change_still_full_rolls_back,
]

if __name__ == "__main__":
    failures = 0
    for test in TESTS:
        try:
            print(f"PASS  {test.__name__}: {test()}")
        except Exception as exc:
            failures += 1
            print(f"FAIL  {test.__name__}: {exc}")
    print(f"{len(TESTS) - failures}/{len(TESTS)} tests passed")
    sys.exit(1 if failures else 0)

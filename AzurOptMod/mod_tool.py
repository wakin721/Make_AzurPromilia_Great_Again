import argparse
from contextlib import contextmanager
import ctypes
import ctypes.wintypes as wt
import datetime
import hashlib
import json
import math
import msvcrt
import os
import pathlib
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import winreg

GAME_ROOT = pathlib.Path(__file__).resolve().parent.parent
GAME_ROOT_SOURCE = "脚本父目录"
MOD_DIR = pathlib.Path(__file__).resolve().parent
BACKUP_DIR = MOD_DIR / "backup"
STATE_FILE = MOD_DIR / "state.json"
LOCK_FILE = MOD_DIR / ".operation.lock"
TXN_FILE = MOD_DIR / ".txn.json"
TXN_ROLLBACK_DIR = MOD_DIR / ".txn_rollback"
CACHE_MIGRATION_STATE_FILE = MOD_DIR / ".cache_migration_state.json"
CACHE_MIGRATION_MANIFEST_FILE = MOD_DIR / ".cache_migration_manifest.json"
PLAYER_LOG = pathlib.Path.home() / "AppData/LocalLow/manjuu/AzurPromilia/Player.log"
MIGRATED_CACHE_DIR = MOD_DIR / "ShaderCache_Manjuu"
SHADER_CACHE_REL = pathlib.Path("AzurPromilia/ShaderProgramCodeCache")

BOOT_CONFIG_REL = pathlib.Path("AzurPromilia_Data/boot.config")
GGM_REL = pathlib.Path("AzurPromilia_Data/globalgamemanagers")
GAME_EXE_NAME = "AzurPromilia.exe"


def is_valid_game_root(path: pathlib.Path) -> bool:
    # A single config file can be missing after an interrupted/manual change.
    # restore is still able to rebuild it from a fully verified stock backup.
    try:
        return (
            path.is_dir()
            and (path / GAME_EXE_NAME).is_file()
            and (path / BOOT_CONFIG_REL).parent.is_dir()
        )
    except OSError:
        return False


def _clean_registry_path(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    if text.startswith('"'):
        end_q = text.find('"', 1)
        if end_q > 1:
            text = text[1:end_q]
    else:
        m_exe = re.search(r"^(.*?\.(?:exe|lnk))(?:\s|,|$)", text, re.IGNORECASE)
        if m_exe:
            text = m_exe.group(1)
    for suffix in (".FriendlyAppName", ".ApplicationCompany"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    if "," in text and text.rsplit(",", 1)[1].lstrip("-").isdigit():
        text = text.rsplit(",", 1)[0]
    return text.strip().strip('"')


def _expand_game_root_candidates(raw_path: str) -> list[pathlib.Path]:
    cleaned = _clean_registry_path(raw_path)
    if not cleaned:
        return []
    p = pathlib.Path(cleaned)
    base_dirs: list[pathlib.Path] = []
    if p.suffix.lower() in (".exe", ".lnk", ".ico", ".dll"):
        base_dirs.append(p.parent)
        if p.parent.parent != p.parent:
            base_dirs.append(p.parent.parent)
    else:
        base_dirs.append(p)
        if p.parent != p:
            base_dirs.append(p.parent)

    out: list[pathlib.Path] = []
    for bd in base_dirs:
        out.append(bd)
        out.append(bd / "AzurPromilia_Game")
    return out


def discover_game_roots_from_registry() -> list[tuple[pathlib.Path, str]]:
    """Discover valid AzurPromilia_Game directories from Windows Registry."""
    results: list[tuple[pathlib.Path, str]] = []
    seen: set[str] = set()

    def _try_add(candidate: pathlib.Path, source: str) -> None:
        if not is_valid_game_root(candidate):
            return
        try:
            resolved = candidate.resolve()
            norm = os.path.normcase(os.path.realpath(str(resolved)))
        except OSError:
            return
        if norm not in seen:
            seen.add(norm)
            results.append((resolved, source))

    # 1. Official Uninstall keys (HKLM 64-bit, HKLM 32-bit, HKCU)
    uninstall_roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", winreg.KEY_READ | winreg.KEY_WOW64_64KEY, "HKLM\\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", winreg.KEY_READ | winreg.KEY_WOW64_32KEY, "HKLM32\\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", winreg.KEY_READ, "HKCU\\Uninstall"),
    ]
    for hive, subkey, access, label in uninstall_roots:
        try:
            with winreg.OpenKey(hive, subkey, 0, access) as root_k:
                idx = 0
                while True:
                    try:
                        child_name = winreg.EnumKey(root_k, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(root_k, child_name, 0, access) as ck:
                            vals: dict[str, str] = {}
                            for vname in ("DisplayName", "Publisher", "InstallLocation", "DisplayIcon", "UninstallString"):
                                try:
                                    v, _ = winreg.QueryValueEx(ck, vname)
                                    if isinstance(v, str):
                                        vals[vname] = v
                                except OSError:
                                    pass
                            blob = " ".join([child_name, vals.get("DisplayName", ""), vals.get("Publisher", ""), vals.get("InstallLocation", "")]).lower()
                            if any(tok in blob for tok in ("azurpromilia", "蓝色星原", "旅谣", "蛮奈", "蛮啾", "manjuu")):
                                for vname in ("InstallLocation", "DisplayIcon", "UninstallString"):
                                    raw_v = vals.get(vname, "")
                                    if not raw_v:
                                        continue
                                    for cand in _expand_game_root_candidates(raw_v):
                                        _try_add(cand, f"注册表卸载项 ({label}\\{child_name})")
                    except OSError:
                        continue
        except OSError:
            continue

    # 2. User-level Windows execution / GPU preference traces (covers custom game dir separate from launcher)
    trace_keys = [
        (winreg.HKEY_CURRENT_USER, r"Software\Classes\Local Settings\Software\Microsoft\Windows\Shell\MuiCache", "注册表 MuiCache"),
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Compatibility Assistant\Store", "注册表 AppCompatFlags"),
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\DirectX\UserGpuPreferences", "注册表 DirectX"),
    ]
    for hive, subkey, label in trace_keys:
        try:
            with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as rk:
                idx = 0
                while True:
                    try:
                        vname, _, _ = winreg.EnumValue(rk, idx)
                        idx += 1
                    except OSError:
                        break
                    if isinstance(vname, str) and "azurpromilia.exe" in vname.lower():
                        for cand in _expand_game_root_candidates(vname):
                            _try_add(cand, label)
        except OSError:
            continue

    return results


def configure_game_root(game_root: pathlib.Path, source: str) -> None:
    global GAME_ROOT, GAME_ROOT_SOURCE, MIGRATED_CACHE_DIR
    GAME_ROOT = game_root.resolve()
    GAME_ROOT_SOURCE = source

    # Keep legacy MOD_DIR/ShaderCache_Manjuu when running inside the game directory or if already active/present;
    # otherwise place migrated shader cache on the game's drive to genuinely free C:\ space.
    legacy_cache = MOD_DIR / "ShaderCache_Manjuu"
    inside_game = False
    try:
        MOD_DIR.resolve().relative_to(GAME_ROOT)
        inside_game = True
    except ValueError:
        inside_game = False

    if inside_game or legacy_cache.exists():
        MIGRATED_CACHE_DIR = legacy_cache
    else:
        MIGRATED_CACHE_DIR = GAME_ROOT / "AzurOptMod_ShaderCache"


def resolve_game_root(
    explicit_dir: str | None = None,
    allow_interactive: bool = False,
) -> tuple[pathlib.Path, str]:
    # 1. Explicit CLI --game-dir or AZUR_GAME_DIR environment variable
    raw_explicit = explicit_dir or os.environ.get("AZUR_GAME_DIR")
    if raw_explicit:
        for cand in _expand_game_root_candidates(raw_explicit):
            if is_valid_game_root(cand):
                src = "命令行 --game-dir" if explicit_dir else "环境变量 AZUR_GAME_DIR"
                return cand.resolve(), src
        raise SystemExit(
            f"[错误] 指定的游戏目录无效: {raw_explicit}\n"
            f"请确认该目录（或其子目录 AzurPromilia_Game）包含 {GAME_EXE_NAME} 与 AzurPromilia_Data 目录。"
        )

    # 2. Adjacent local placement (backward compatible with AzurPromilia_Game\AzurOptMod\)
    for cand, label in (
        (MOD_DIR.parent, "脚本父目录"),
        (MOD_DIR.parent / "AzurPromilia_Game", "脚本同级 AzurPromilia_Game"),
    ):
        if is_valid_game_root(cand):
            return cand.resolve(), label

    # 3. Previously saved game_root in state.json (if still valid)
    saved_root: pathlib.Path | None = None
    if STATE_FILE.exists():
        try:
            st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            sr = st.get("game_root")
            if isinstance(sr, str) and sr:
                sp = pathlib.Path(sr)
                if is_valid_game_root(sp):
                    saved_root = sp.resolve()
        except Exception:
            pass

    # 4. Windows Registry auto-discovery
    reg_hits = discover_game_roots_from_registry()
    if saved_root is not None:
        saved_norm = os.path.normcase(os.path.realpath(str(saved_root)))
        if not any(os.path.normcase(os.path.realpath(str(p))) == saved_norm for p, _ in reg_hits):
            reg_hits.insert(0, (saved_root, "上次记录目录 (state.json)"))
        elif len(reg_hits) == 1:
            return reg_hits[0]
        else:
            return saved_root, "上次记录目录 (state.json)"

    if len(reg_hits) == 1:
        return reg_hits[0]

    if len(reg_hits) > 1:
        if allow_interactive and sys.stdin.isatty():
            print("\n[GameDir] 在注册表中发现多个《蓝色星原：旅谣》安装目录，请选择：")
            for idx, (p, src) in enumerate(reg_hits, 1):
                print(f"  [{idx}] {p}  ({src})")
            while True:
                ans = input("请输入编号（默认 1）: ").strip() or "1"
                if ans.isdigit() and 1 <= int(ans) <= len(reg_hits):
                    return reg_hits[int(ans) - 1]
                print("输入无效，请重新输入。")
        lines = "\n".join(f"  - {p}  ({src})" for p, src in reg_hits)
        raise SystemExit(
            f"[错误] 检测到多个游戏安装目录，请使用 --game-dir 显式指定目标：\n{lines}"
        )

    if allow_interactive and sys.stdin.isatty():
        print("\n[GameDir] 未在本地邻近目录或注册表中自动找到《蓝色星原：旅谣》。")
        print("请直接将游戏根目录（AzurPromilia 或 AzurPromilia_Game）拖入窗口并按回车：")
        while True:
            raw_in = input("游戏目录路径 (留空退出): ").strip()
            if not raw_in:
                raise SystemExit("已取消。")
            for cand in _expand_game_root_candidates(raw_in):
                if is_valid_game_root(cand):
                    return cand.resolve(), "手动输入路径"
            print(f"该目录未包含 {GAME_EXE_NAME} 与 AzurPromilia_Data，请重新输入。")

    raise SystemExit(
        "[错误] 未能自动定位《蓝色星原：旅谣》游戏目录（已检查脚本父目录与 Windows 注册表）。\n"
        "解决方法：\n"
        "  1. 使用参数 --game-dir \"D:\\Games\\AzurPromilia\\AzurPromilia_Game\" 指定路径；\n"
        "  2. 或运行 AzurOptMod工具箱.bat 手动输入/拖入游戏目录；\n"
        "  3. 或将 AzurOptMod 文件夹放入 AzurPromilia_Game\\ 根目录。"
    )

FILE_ATTRIBUTE_READONLY = 0x1
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
IO_REPARSE_TAG_SYMLINK = 0xA000000C

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# Exact QualitySettings object layout in AzurPromilia Unity 2022.3.62f3 globalgamemanagers:
# QualitySettings ClassID 47 starts at file offset 941776 (size 432).
# Quality[0] "Ultra"  payload starts at 941776 + 20  = 941796
# Quality[1] "Medium" payload starts at 941776 + 220 = 941996
QS_HEADER_OFF = 941776
QS_OBJ_SIZE = 432
QS_CLASS_ID = 47
ULTRA_BASE = QS_HEADER_OFF + 20
MEDIUM_BASE = QS_HEADER_OFF + 220

# Field definitions: (name, relative_offset, struct_fmt, expected_ultra_orig, expected_medium_orig)
QUALITY_FIELDS = [
    ("anisotropicTextures",               68,  "<i", 1,      1),
    ("lodBias",                           92,  "<f", 1.0,    1.0),
    ("streamingMipmapsAddAllCameras",     102, "<B", 0,      1),
    ("streamingMipmapsMemoryBudget",      104, "<f", 3500.0, 2048.0),
    ("streamingMipmapsRenderersPerFrame", 108, "<i", 3000,   100),
    ("streamingMipmapsMaxLevelReduction", 112, "<i", 1,      3),
    ("streamingMipmapsMaxFileIORequests", 116, "<i", 400,    600),
    ("asyncUploadTimeSlice",              124, "<i", 2,      2),
    ("asyncUploadBufferSize",             128, "<i", 16,     16),
    ("terrainQualityOverrides",           152, "<i", 0,      0),
    ("terrainDetailDistance",             168, "<f", 80.0,   80.0),
    ("terrainBillboardStart",             176, "<f", 50.0,   50.0),
    ("terrainFadeLength",                 180, "<f", 5.0,    5.0),
]

QUALITY_FIELD_BOUNDS = {
    "anisotropicTextures": (0, 2, "int"),
    "lodBias": (0.01, 8.0, "float"),
    "streamingMipmapsAddAllCameras": (0, 1, "int"),
    "streamingMipmapsMemoryBudget": (1.0, 65536.0, "float"),
    "streamingMipmapsRenderersPerFrame": (1, 1_000_000, "int"),
    "streamingMipmapsMaxLevelReduction": (0, 16, "int"),
    "streamingMipmapsMaxFileIORequests": (1, 1_000_000, "int"),
    "asyncUploadTimeSlice": (1, 100, "int"),
    "asyncUploadBufferSize": (1, 4096, "int"),
    "terrainQualityOverrides": (0, 255, "int"),
    "terrainDetailDistance": (0.0, 100_000.0, "float"),
    "terrainBillboardStart": (0.0, 100_000.0, "float"),
    "terrainFadeLength": (0.0, 100_000.0, "float"),
}


def validate_quality_value(name: str, value: object) -> None:
    bounds = QUALITY_FIELD_BOUNDS.get(name)
    if bounds is None:
        raise RuntimeError(f"未知 QualitySettings 字段: {name}")
    lo, hi, kind = bounds
    if kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RuntimeError(f"QualitySettings 字段 {name} 不是数值: {value!r}")
        numeric = float(value)
        if not math.isfinite(numeric) or numeric < float(lo) or numeric > float(hi):
            raise RuntimeError(
                f"QualitySettings 字段 {name} 超出安全范围: {value!r}（允许 {lo}..{hi}）"
            )
    else:
        if isinstance(value, bool) or not isinstance(value, int):
            raise RuntimeError(f"QualitySettings 字段 {name} 不是整数: {value!r}")
        if value < int(lo) or value > int(hi):
            raise RuntimeError(
                f"QualitySettings 字段 {name} 超出安全范围: {value!r}（允许 {lo}..{hi}）"
            )


def validate_quality_bytes(data: bytes) -> None:
    for name, rel_off, fmt, _exp_u, _exp_m in QUALITY_FIELDS:
        for base in (ULTRA_BASE, MEDIUM_BASE):
            pos = base + rel_off
            if pos + struct.calcsize(fmt) > QS_HEADER_OFF + QS_OBJ_SIZE:
                raise RuntimeError(f"QualitySettings 字段 {name} 超出对象边界。")
            value = struct.unpack_from(fmt, data, pos)[0]
            validate_quality_value(name, value)

# Note: d3d11-runtime-async-shader is intentionally kept at stock (0) because the engine's
# 15-worker async PSO implementation has an upstream race on ShaderProgramCodeCache/*.spcb
# that can trigger a NULL-pointer read crash at UnityPlayer.dll+0x6937e1 (0xC0000005).
BASE_BOOT_DYNAMIC = {
    "manjuu-enable-shader-variant-recording": "0",
    "gc-max-time-slice": "2",
    "memorysetup-bucket-allocator-block-count": "256",
    "memorysetup-main-allocator-block-size": "67108864",
    "memorysetup-thread-allocator-block-size": "67108864",
    "memorysetup-cache-allocator-block-size": "67108864",
    "memorysetup-gfx-main-allocator-block-size": "67108864",
    "memorysetup-gfx-thread-allocator-block-size": "33554432",
    "memorysetup-typetree-allocator-block-size": "8388608",
    "memorysetup-temp-allocator-size-main": "33554432",
    "memorysetup-job-temp-allocator-block-size": "16777216",
    "memorysetup-job-temp-allocator-block-size-background": "8388608",
    "memorysetup-temp-allocator-size-preload-manager": "4194304",
    "memorysetup-temp-allocator-size-job-worker": "2097152",
    "memorysetup-temp-allocator-size-gfx": "2097152",
    "memorysetup-temp-allocator-size-background-worker": "1048576",
}

BASE_BOOT_MIMALLOC = {
    **BASE_BOOT_DYNAMIC,
    "memorysetup-main-allocator": "mimalloc",
    "memorysetup-mimalloc-disable-bucket-allocator": "1",
    "memorysetup-mimalloc-arena-eager-commit": "1",
    "memorysetup-mimalloc-purge-delay": "-1",
    "memorysetup-mimalloc-purge-decommits": "0",
}

BASE_BOOT_MIMALLOC_LOWCPU = {
    **BASE_BOOT_MIMALLOC,
    "job-worker-count": "8",
    "background-job-worker-count": "4",
}

PROFILES = {
    "performance": {
        "description": "v0.0.4 性能档（极速低耗）：无锁 mimalloc + 全分配器与子线程临时区扩容 + 精简线程池(Job 8 / BG 4) + 轻量流送与地形",
        "boot_config": BASE_BOOT_MIMALLOC_LOWCPU,
        "ultra": {
            "anisotropicTextures": 2,
            "lodBias": 1.0,
            "streamingMipmapsAddAllCameras": 1,
            "streamingMipmapsMemoryBudget": 8192.0,
            "streamingMipmapsRenderersPerFrame": 384,
            "streamingMipmapsMaxLevelReduction": 1,
            "streamingMipmapsMaxFileIORequests": 1024,
            "asyncUploadTimeSlice": 6,
            "asyncUploadBufferSize": 64,
            "terrainQualityOverrides": 255,
            "terrainDetailDistance": 100.0,
            "terrainBillboardStart": 100.0,
            "terrainFadeLength": 20.0,
        },
        "medium": {
            "anisotropicTextures": 2,
            "lodBias": 0.9,
            "streamingMipmapsAddAllCameras": 1,
            "streamingMipmapsMemoryBudget": 6144.0,
            "streamingMipmapsRenderersPerFrame": 256,
            "streamingMipmapsMaxLevelReduction": 1,
            "streamingMipmapsMaxFileIORequests": 1024,
            "asyncUploadTimeSlice": 6,
            "asyncUploadBufferSize": 64,
            "terrainQualityOverrides": 255,
            "terrainDetailDistance": 90.0,
            "terrainBillboardStart": 80.0,
            "terrainFadeLength": 15.0,
        },
    },
    "balanced": {
        "description": "v0.0.4 平衡档（默认推荐）：无锁 mimalloc + 全分配器与子线程临时区扩容 + 精简线程池(Job 8 / BG 4) + 8 GiB 高清流送与地形柔化",
        "boot_config": BASE_BOOT_MIMALLOC_LOWCPU,
        "ultra": {
            "anisotropicTextures": 2,
            "lodBias": 1.15,
            "streamingMipmapsAddAllCameras": 1,
            "streamingMipmapsMemoryBudget": 8192.0,
            "streamingMipmapsRenderersPerFrame": 512,
            "streamingMipmapsMaxLevelReduction": 1,
            "streamingMipmapsMaxFileIORequests": 1024,
            "asyncUploadTimeSlice": 6,
            "asyncUploadBufferSize": 64,
            "terrainQualityOverrides": 255,
            "terrainDetailDistance": 160.0,
            "terrainBillboardStart": 150.0,
            "terrainFadeLength": 25.0,
        },
        "medium": {
            "anisotropicTextures": 2,
            "lodBias": 1.0,
            "streamingMipmapsAddAllCameras": 1,
            "streamingMipmapsMemoryBudget": 6144.0,
            "streamingMipmapsRenderersPerFrame": 384,
            "streamingMipmapsMaxLevelReduction": 1,
            "streamingMipmapsMaxFileIORequests": 1024,
            "asyncUploadTimeSlice": 6,
            "asyncUploadBufferSize": 64,
            "terrainQualityOverrides": 255,
            "terrainDetailDistance": 120.0,
            "terrainBillboardStart": 100.0,
            "terrainFadeLength": 20.0,
        },
    },
    "quality": {
        "description": "v0.0.4 质量档（16 GB 显存高配）：无锁 mimalloc + 全分配器与子线程临时区扩容 + 10 GiB 流送预算 + 8 ms/128 MB 上传 + 极致视距地形",
        "boot_config": BASE_BOOT_MIMALLOC,
        "ultra": {
            "anisotropicTextures": 2,
            "lodBias": 1.5,
            "streamingMipmapsAddAllCameras": 1,
            "streamingMipmapsMemoryBudget": 10240.0,
            "streamingMipmapsRenderersPerFrame": 768,
            "streamingMipmapsMaxLevelReduction": 1,
            "streamingMipmapsMaxFileIORequests": 1536,
            "asyncUploadTimeSlice": 8,
            "asyncUploadBufferSize": 128,
            "terrainQualityOverrides": 255,
            "terrainDetailDistance": 220.0,
            "terrainBillboardStart": 250.0,
            "terrainFadeLength": 30.0,
        },
        "medium": {
            "anisotropicTextures": 2,
            "lodBias": 1.25,
            "streamingMipmapsAddAllCameras": 1,
            "streamingMipmapsMemoryBudget": 6144.0,
            "streamingMipmapsRenderersPerFrame": 512,
            "streamingMipmapsMaxLevelReduction": 1,
            "streamingMipmapsMaxFileIORequests": 1024,
            "asyncUploadTimeSlice": 6,
            "asyncUploadBufferSize": 64,
            "terrainQualityOverrides": 255,
            "terrainDetailDistance": 160.0,
            "terrainBillboardStart": 150.0,
            "terrainFadeLength": 25.0,
        },
    },
}

MOD_ONLY_BOOT_KEYS = {
    "memorysetup-main-allocator",
    "memorysetup-mimalloc-disable-bucket-allocator",
    "memorysetup-mimalloc-arena-eager-commit",
    "memorysetup-mimalloc-purge-delay",
    "memorysetup-mimalloc-purge-decommits",
    "memorysetup-main-allocator-block-size",
    "memorysetup-thread-allocator-block-size",
    "memorysetup-cache-allocator-block-size",
    "memorysetup-gfx-main-allocator-block-size",
    "memorysetup-gfx-thread-allocator-block-size",
    "memorysetup-typetree-allocator-block-size",
    "memorysetup-temp-allocator-size-main",
    "memorysetup-job-temp-allocator-block-size",
    "memorysetup-job-temp-allocator-block-size-background",
    "memorysetup-temp-allocator-size-preload-manager",
    "memorysetup-temp-allocator-size-job-worker",
    "memorysetup-temp-allocator-size-gfx",
    "memorysetup-temp-allocator-size-background-worker",
    "job-worker-count",
    "background-job-worker-count",
    "gc-helper-count",
    "job-system-wait-spin-time-ns",
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_path(path: pathlib.Path) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))


def game_root_identity(path: pathlib.Path) -> str:
    return hashlib.sha256(canonical_path(path).encode("utf-8")).hexdigest()[:32]


def paths_overlap(path_a: pathlib.Path, path_b: pathlib.Path) -> bool:
    a = canonical_path(path_a)
    b = canonical_path(path_b)
    try:
        common = os.path.commonpath([a, b])
    except ValueError:
        return False
    return common == a or common == b


def get_file_readonly(path: pathlib.Path) -> bool:
    if os.name != "nt":
        return not bool(os.stat(path).st_mode & stat.S_IWUSR)
    k32 = ctypes.windll.kernel32
    k32.GetFileAttributesW.argtypes = [wt.LPCWSTR]
    k32.GetFileAttributesW.restype = wt.DWORD
    attrs = k32.GetFileAttributesW(str(path))
    if attrs == 0xFFFFFFFF:
        raise ctypes.WinError()
    return bool(attrs & FILE_ATTRIBUTE_READONLY)


def set_file_readonly(path: pathlib.Path, readonly: bool) -> None:
    if os.name != "nt":
        os.chmod(path, 0o444 if readonly else 0o644)
        return
    k32 = ctypes.windll.kernel32
    k32.GetFileAttributesW.argtypes = [wt.LPCWSTR]
    k32.GetFileAttributesW.restype = wt.DWORD
    k32.SetFileAttributesW.argtypes = [wt.LPCWSTR, wt.DWORD]
    k32.SetFileAttributesW.restype = wt.BOOL
    attrs = k32.GetFileAttributesW(str(path))
    if attrs == 0xFFFFFFFF:
        raise ctypes.WinError()
    new_attrs = (attrs | FILE_ATTRIBUTE_READONLY) if readonly else (attrs & ~FILE_ATTRIBUTE_READONLY)
    if new_attrs != attrs:
        if not k32.SetFileAttributesW(str(path), new_attrs):
            raise ctypes.WinError()


def inspect_target_file(path: pathlib.Path) -> dict:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {"exists": False, "bytes": None, "sha256": None, "readonly": None, "size": None, "mtime_ns": None}
    except OSError as exc:
        raise RuntimeError(f"读取目标文件状态失败: {path}: {exc}")
    if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        raise RuntimeError(f"目标文件是重解析点/联接，拒绝操作: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"目标路径不是普通文件: {path}")
    try:
        payload = path.read_bytes()
        readonly = get_file_readonly(path)
    except OSError as exc:
        raise RuntimeError(f"读取目标文件失败: {path}: {exc}")
    return {
        "exists": True,
        "bytes": payload,
        "sha256": sha256_bytes(payload),
        "readonly": readonly,
        "size": len(payload),
        "mtime_ns": st.st_mtime_ns,
    }


def expected_target_matches(boot_dst: pathlib.Path, ggm_dst: pathlib.Path, expected: dict) -> None:
    for label, path, key in (
        ("boot.config", boot_dst, "boot"),
        ("globalgamemanagers", ggm_dst, "ggm"),
    ):
        actual = inspect_target_file(path)
        exp = expected[key]
        if actual["exists"] != bool(exp["exists"]):
            raise RuntimeError(
                f"{label} 在分类/校验后发生存在性变化（预期存在={exp['exists']}，实际={actual['exists']}），已中止。"
            )
        if actual["exists"] and actual["sha256"] != exp["sha256"]:
            raise RuntimeError(
                f"{label} 在分类/校验后已被外部修改（SHA-256 不一致），为防止覆盖新版本，已中止。"
            )


def atomic_write_bytes(dst: pathlib.Path, data: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.azuropt.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if dst.exists():
            set_file_readonly(dst, False)
        os.replace(tmp, dst)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def atomic_write_json(dst: pathlib.Path, obj: dict) -> None:
    payload = (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    atomic_write_bytes(dst, payload)


def safe_load_json(path: pathlib.Path) -> tuple[dict | None, str | None]:
    if not path.exists():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None, f"{path.name} 根节点不是 JSON 对象"
        return data, None
    except Exception as exc:
        return None, f"{path.name} 解析失败: {exc}"


@contextmanager
def operation_lock():
    lock_dir = pathlib.Path(tempfile.gettempdir()) / "AzurOptMod_locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    # Bind the mutex to the canonical game installation, not to a copy of this tool.
    lock_path = lock_dir / f"{game_root_identity(GAME_ROOT)}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    locked = False
    try:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            locked = True
        except OSError:
            raise SystemExit("检测到另一个 AzurOptMod 操作正在运行，请等待其完成后再试。")
        yield
    finally:
        if locked:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


def parse_boot_config_kv(raw_bytes: bytes) -> tuple[dict[str, str], list[str]]:
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    kv: dict[str, str] = {}
    duplicates: list[str] = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        if key in kv:
            duplicates.append(key)
        kv[key] = v.strip()
    return kv, duplicates


def verify_stock_boot_config(raw_bytes: bytes) -> dict[str, str]:
    try:
        raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"boot.config 不是有效的 UTF-8 文本: {exc}")
    kv, _ = parse_boot_config_kv(raw_bytes)
    if "build-guid" not in kv:
        raise RuntimeError("boot.config 缺少 build-guid 字段，文件结构异常。")
    injected = sorted(k for k in MOD_ONLY_BOOT_KEYS if k in kv)
    if injected:
        raise RuntimeError(
            f"当前 boot.config 已包含 Mod 注入项 ({', '.join(injected[:3])}...)，不能将其当作原版创建备份。"
        )
    if kv.get("d3d11-runtime-async-shader") == "1":
        raise RuntimeError(
            "当前 boot.config 中 d3d11-runtime-async-shader 已为 1（疑似已打过补丁），拒绝将其当作原版备份。"
        )
    return kv


def parse_ggm_header(data: bytes) -> dict:
    if len(data) < 64:
        raise RuntimeError("globalgamemanagers 文件过短，无法解析 Unity SerializedFile 头。")
    _meta0, _fsz0, m_version, _doff0 = struct.unpack_from(">IIII", data, 0)
    if m_version != 22:
        raise RuntimeError(f"globalgamemanagers 格式版本不受支持 (version={m_version}，预期 22)。")
    endian = data[16]
    if endian != 0:
        raise RuntimeError(f"globalgamemanagers 为大端格式 (endian={endian})，本工具仅支持小端客户端。")
    meta_size, m_file_size, m_data_offset, _unk = struct.unpack_from(">IQQQ", data, 20)
    if m_file_size != len(data):
        raise RuntimeError(
            f"globalgamemanagers 文件长度与文件头声明不一致 (实际={len(data)} B，头声明={m_file_size} B)，文件可能被截断或损坏。"
        )
    if meta_size < 64 or meta_size > m_file_size:
        raise RuntimeError(f"globalgamemanagers 元数据尺寸异常 (metadata_size={meta_size})。")
    metadata_end = 48 + meta_size
    if metadata_end > m_data_offset or m_data_offset > m_file_size:
        raise RuntimeError("globalgamemanagers 数据偏移超出文件范围。")
    try:
        ver_end = data.index(b"\x00", 48, min(len(data), 128))
    except ValueError:
        raise RuntimeError("globalgamemanagers 无法读取 Unity 版本字符串。")
    unity_ver = data[48:ver_end].decode("ascii", errors="strict")
    if not unity_ver.startswith("2022.3."):
        raise RuntimeError(f"globalgamemanagers Unity 版本不匹配 ({unity_ver}，预期 2022.3.x)。")

    bo = "<"
    pos = ver_end + 1 + 4
    if pos + 4 > metadata_end:
        raise RuntimeError("globalgamemanagers 元数据截断。")
    enable_type_tree = data[pos]
    pos += 1
    if enable_type_tree != 0:
        raise RuntimeError("globalgamemanagers 包含意外的 TypeTree，暂不支持自动解析。")

    if pos + 4 > metadata_end:
        raise RuntimeError("globalgamemanagers 类型表数量截断。")
    type_count = struct.unpack_from(bo + "i", data, pos)[0]
    pos += 4
    if type_count <= 0 or type_count > 10000:
        raise RuntimeError(f"globalgamemanagers 类型表数量异常 ({type_count})。")
    types: list[int] = []
    for _ in range(type_count):
        if pos + 7 > metadata_end:
            raise RuntimeError("globalgamemanagers 类型表越界。")
        cid = struct.unpack_from(bo + "i", data, pos)[0]
        pos += 7
        if cid == 114:
            pos += 16
        pos += 16
        if pos > metadata_end:
            raise RuntimeError("globalgamemanagers 类型表越界。")
        types.append(cid)

    if pos + 4 > metadata_end:
        raise RuntimeError("globalgamemanagers 对象表数量截断。")
    obj_count = struct.unpack_from(bo + "i", data, pos)[0]
    pos += 4
    if obj_count <= 0 or obj_count > 100000:
        raise RuntimeError(f"globalgamemanagers 对象表数量异常 ({obj_count})。")
    qs_matches: list[tuple[int, int, int]] = []
    for _ in range(obj_count):
        pos = (pos + 3) & ~3
        if pos + 24 > metadata_end:
            raise RuntimeError("globalgamemanagers 对象表越界。")
        path_id = struct.unpack_from(bo + "q", data, pos)[0]
        byte_start = struct.unpack_from(bo + "Q", data, pos + 8)[0]
        byte_size = struct.unpack_from(bo + "I", data, pos + 16)[0]
        type_id = struct.unpack_from(bo + "i", data, pos + 20)[0]
        pos += 24
        if not (0 <= type_id < len(types)):
            raise RuntimeError("globalgamemanagers 对象 type_id 越界。")
        if byte_start > m_file_size - m_data_offset:
            raise RuntimeError(
                f"globalgamemanagers 对象数据偏移越界 (path_id={path_id}, byte_start={byte_start})。"
            )
        abs_offset = m_data_offset + byte_start
        if abs_offset < m_data_offset or abs_offset > m_file_size:
            raise RuntimeError(
                f"globalgamemanagers 对象数据偏移越界 (path_id={path_id}, absolute={abs_offset})。"
            )
        if byte_size > m_file_size - abs_offset:
            raise RuntimeError(
                f"globalgamemanagers 对象数据长度越界 (path_id={path_id}, offset={abs_offset}, size={byte_size})。"
            )
        if types[type_id] == QS_CLASS_ID:
            qs_matches.append((path_id, abs_offset, byte_size))

    if len(qs_matches) != 1:
        raise RuntimeError(f"globalgamemanagers 中 QualitySettings(ClassID 47) 数量异常 ({len(qs_matches)})。")
    path_id, qs_off, qs_sz = qs_matches[0]
    if qs_off != QS_HEADER_OFF or qs_sz != QS_OBJ_SIZE or qs_off + qs_sz > len(data):
        raise RuntimeError(
            f"QualitySettings 对象区间变化 (offset={qs_off}, size={qs_sz}；预期 offset={QS_HEADER_OFF}, size={QS_OBJ_SIZE})，客户端可能已更新，已中止写入。"
        )
    return {
        "unity_version": unity_ver,
        "file_size": m_file_size,
        "metadata_size": meta_size,
        "metadata_end": metadata_end,
        "data_offset": m_data_offset,
        "qs_path_id": path_id,
        "qs_offset": qs_off,
        "qs_size": qs_sz,
    }


def verify_ggm_structure(data: bytes) -> dict:
    hdr = parse_ggm_header(data)
    cur_q, q_cnt = struct.unpack_from("<ii", data, QS_HEADER_OFF)
    u_len = struct.unpack_from("<I", data, QS_HEADER_OFF + 8)[0]
    if u_len > 64 or QS_HEADER_OFF + 12 + u_len > QS_HEADER_OFF + QS_OBJ_SIZE:
        raise RuntimeError("QualitySettings Ultra 名称长度异常。")
    u_name = data[QS_HEADER_OFF + 12 : QS_HEADER_OFF + 12 + u_len]
    m_len = struct.unpack_from("<I", data, QS_HEADER_OFF + 208)[0]
    if m_len > 64 or QS_HEADER_OFF + 212 + m_len > QS_HEADER_OFF + QS_OBJ_SIZE:
        raise RuntimeError("QualitySettings Medium 名称长度异常。")
    m_name = data[QS_HEADER_OFF + 212 : QS_HEADER_OFF + 212 + m_len]
    if q_cnt != 2 or u_name != b"Ultra" or m_name != b"Medium":
        raise RuntimeError(
            f"QualitySettings 结构签名不匹配 (count={q_cnt}, names={u_name!r}/{m_name!r})，客户端可能已更新，已中止写入。"
        )
    return hdr


def verify_original_values(data: bytes) -> dict:
    hdr = verify_ggm_structure(data)
    for name, rel_off, fmt, exp_u, exp_m in QUALITY_FIELDS:
        exp_u_bytes = struct.pack(fmt, exp_u)
        exp_m_bytes = struct.pack(fmt, exp_m)
        fsize = len(exp_u_bytes)
        got_u_bytes = data[ULTRA_BASE + rel_off : ULTRA_BASE + rel_off + fsize]
        got_m_bytes = data[MEDIUM_BASE + rel_off : MEDIUM_BASE + rel_off + fsize]
        if got_u_bytes != exp_u_bytes or got_m_bytes != exp_m_bytes:
            val_u = struct.unpack_from(fmt, data, ULTRA_BASE + rel_off)[0]
            val_m = struct.unpack_from(fmt, data, MEDIUM_BASE + rel_off)[0]
            raise RuntimeError(
                f"原版字段校验失败 {name}: Ultra={val_u} (预期 {exp_u}), Medium={val_m} (预期 {exp_m})。"
            )
    validate_quality_bytes(data)
    return hdr


def load_and_verify_backup() -> tuple[dict, bytes, bytes] | None:
    meta_path = BACKUP_DIR / "backup_meta.json"
    boot_bak = BACKUP_DIR / "boot.config.orig"
    ggm_bak = BACKUP_DIR / "globalgamemanagers.orig"

    exists_map = {
        "boot.config.orig": boot_bak.exists(),
        "globalgamemanagers.orig": ggm_bak.exists(),
        "backup_meta.json": meta_path.exists(),
    }
    if not any(exists_map.values()):
        return None
    if not all(exists_map.values()):
        missing = [k for k, v in exists_map.items() if not v]
        present = [k for k, v in exists_map.items() if v]
        raise RuntimeError(
            f"原版备份集残缺！缺失: {', '.join(missing)}；尚存: {', '.join(present)}。"
            "为防止覆盖幸存的原版备份，已中止操作。请人工核对后手动修复或先验证游戏文件完整性。"
        )

    meta, err = safe_load_json(meta_path)
    if err or meta is None:
        raise RuntimeError(f"原版备份清单损坏: {err}")
    for key in ("boot.config", "globalgamemanagers"):
        if key not in meta or not isinstance(meta[key], dict) or "sha256" not in meta[key] or "size" not in meta[key]:
            raise RuntimeError(f"原版备份清单缺少 {key} 的 sha256/size 字段。")

    try:
        boot_bytes = boot_bak.read_bytes()
        ggm_bytes = ggm_bak.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"读取原版备份文件失败: {exc}")
    if len(boot_bytes) != meta["boot.config"]["size"] or sha256_bytes(boot_bytes) != meta["boot.config"]["sha256"]:
        raise RuntimeError("原版备份 boot.config.orig 校验失败（大小或 SHA-256 与清单不符），已中止操作。")
    if len(ggm_bytes) != meta["globalgamemanagers"]["size"] or sha256_bytes(ggm_bytes) != meta["globalgamemanagers"]["sha256"]:
        raise RuntimeError("原版备份 globalgamemanagers.orig 校验失败（大小或 SHA-256 与清单不符），已中止操作。")
    verify_stock_boot_config(boot_bytes)
    verify_original_values(ggm_bytes)
    return meta, boot_bytes, ggm_bytes


def _remove_own_staging_dir(path: pathlib.Path) -> None:
    if not path.exists():
        return
    for root, _dirs, files in os.walk(path):
        for name in files:
            fp = pathlib.Path(root) / name
            try:
                set_file_readonly(fp, False)
            except OSError:
                pass
    try:
        shutil.rmtree(path)
    except OSError:
        pass


def _prepare_backup_staging(boot_bytes: bytes, ggm_bytes: bytes, meta: dict) -> pathlib.Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stage = BACKUP_DIR / f".backup_staging_{os.getpid()}_{time.time_ns()}"
    stage.mkdir(parents=False, exist_ok=False)
    try:
        boot_sha = meta["boot.config"]["sha256"]
        ggm_sha = meta["globalgamemanagers"]["sha256"]
        atomic_write_bytes(stage / "boot.config.orig", boot_bytes)
        atomic_write_bytes(stage / "globalgamemanagers.orig", ggm_bytes)
        if sha256_file(stage / "boot.config.orig") != boot_sha:
            raise RuntimeError("备份暂存 boot.config.orig 校验失败。")
        if sha256_file(stage / "globalgamemanagers.orig") != ggm_sha:
            raise RuntimeError("备份暂存 globalgamemanagers.orig 校验失败。")
        set_file_readonly(stage / "boot.config.orig", True)
        set_file_readonly(stage / "globalgamemanagers.orig", True)
        atomic_write_json(stage / "backup_meta.json", meta)
        check_meta, check_err = safe_load_json(stage / "backup_meta.json")
        if check_err or check_meta != meta:
            raise RuntimeError(f"备份暂存清单校验失败: {check_err or '内容不一致'}")
        return stage
    except Exception:
        _remove_own_staging_dir(stage)
        raise


def _publish_backup_staging(stage: pathlib.Path) -> None:
    meta_path = BACKUP_DIR / "backup_meta.json"
    boot_bak = BACKUP_DIR / "boot.config.orig"
    ggm_bak = BACKUP_DIR / "globalgamemanagers.orig"
    for dst in (boot_bak, ggm_bak, meta_path):
        if dst.exists():
            try:
                set_file_readonly(dst, False)
            except OSError as exc:
                raise RuntimeError(f"无法解除旧备份只读属性: {dst}: {exc}")
    os.replace(stage / "boot.config.orig", boot_bak)
    os.replace(stage / "globalgamemanagers.orig", ggm_bak)
    # backup_meta.json is the publication marker and is always replaced last.
    os.replace(stage / "backup_meta.json", meta_path)
    stage.rmdir()


def archive_existing_backup(meta: dict) -> pathlib.Path:
    loaded = load_and_verify_backup()
    if loaded is None:
        raise RuntimeError("当前没有可归档的原版备份集。")
    loaded_meta, _boot_bytes, _ggm_bytes = loaded
    if (
        loaded_meta.get("boot.config", {}).get("sha256") != meta.get("boot.config", {}).get("sha256")
        or loaded_meta.get("globalgamemanagers", {}).get("sha256") != meta.get("globalgamemanagers", {}).get("sha256")
    ):
        raise RuntimeError("归档前发现当前备份基线已变化，已中止。")

    guid = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(meta.get("build_guid") or "unknown"))[:12]
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    arch = BACKUP_DIR / f"archive_{stamp}_{guid}"
    serial = 1
    while arch.exists():
        arch = BACKUP_DIR / f"archive_{stamp}_{guid}_{serial}"
        serial += 1

    stage = BACKUP_DIR / f".archive_staging_{os.getpid()}_{time.time_ns()}"
    stage.mkdir(parents=False, exist_ok=False)
    try:
        for fn in ("boot.config.orig", "globalgamemanagers.orig"):
            src = BACKUP_DIR / fn
            dst = stage / fn
            shutil.copy2(src, dst)
            expected_sha = meta[
                "boot.config" if fn == "boot.config.orig" else "globalgamemanagers"
            ]["sha256"]
            if sha256_file(dst) != expected_sha:
                raise RuntimeError(f"归档副本校验失败: {fn}")
            set_file_readonly(dst, True)
        shutil.copy2(BACKUP_DIR / "backup_meta.json", stage / "backup_meta.json")
        stage_meta, stage_err = safe_load_json(stage / "backup_meta.json")
        if stage_err or stage_meta != loaded_meta:
            raise RuntimeError(f"归档备份清单校验失败: {stage_err or '内容不一致'}")
        os.rename(stage, arch)
    except Exception:
        _remove_own_staging_dir(stage)
        raise
    return arch


def _restore_active_backup_from_archive(archive: pathlib.Path) -> None:
    boot_bytes = (archive / "boot.config.orig").read_bytes()
    ggm_bytes = (archive / "globalgamemanagers.orig").read_bytes()
    meta_bytes = (archive / "backup_meta.json").read_bytes()
    meta, err = safe_load_json(archive / "backup_meta.json")
    if err or meta is None:
        raise RuntimeError(f"恢复旧备份时归档清单损坏: {err}")
    if sha256_bytes(boot_bytes) != meta["boot.config"]["sha256"] or sha256_bytes(ggm_bytes) != meta["globalgamemanagers"]["sha256"]:
        raise RuntimeError("恢复旧备份时归档文件校验失败。")
    atomic_write_bytes(BACKUP_DIR / "boot.config.orig", boot_bytes)
    atomic_write_bytes(BACKUP_DIR / "globalgamemanagers.orig", ggm_bytes)
    set_file_readonly(BACKUP_DIR / "boot.config.orig", True)
    set_file_readonly(BACKUP_DIR / "globalgamemanagers.orig", True)
    atomic_write_bytes(BACKUP_DIR / "backup_meta.json", meta_bytes)


def create_backup_atomic(
    boot_src: pathlib.Path,
    ggm_src: pathlib.Path,
    archive_existing_meta: dict | None = None,
) -> tuple[dict, bytes, bytes]:
    if not boot_src.exists() or not ggm_src.exists():
        raise RuntimeError("游戏目标文件缺失，无法创建原版备份。")
    try:
        boot_bytes = boot_src.read_bytes()
        ggm_bytes = ggm_src.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"读取游戏文件以创建备份失败: {exc}")
    boot_kv = verify_stock_boot_config(boot_bytes)
    ggm_hdr = verify_original_values(ggm_bytes)

    meta_path = BACKUP_DIR / "backup_meta.json"
    boot_bak = BACKUP_DIR / "boot.config.orig"
    ggm_bak = BACKUP_DIR / "globalgamemanagers.orig"

    boot_sha = sha256_bytes(boot_bytes)
    ggm_sha = sha256_bytes(ggm_bytes)
    meta = {
        "boot.config": {"sha256": boot_sha, "size": len(boot_bytes)},
        "globalgamemanagers": {"sha256": ggm_sha, "size": len(ggm_bytes)},
        "build_guid": boot_kv.get("build-guid", ""),
        "unity_version": ggm_hdr["unity_version"],
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    active_present = [p for p in (meta_path, boot_bak, ggm_bak) if p.exists()]
    if active_present and archive_existing_meta is None:
        raise RuntimeError(
            f"备份集已存在或不完整，拒绝覆盖: {', '.join(p.name for p in active_present)}。"
        )
    stage = _prepare_backup_staging(boot_bytes, ggm_bytes, meta)
    archive: pathlib.Path | None = None
    had_active_set = bool(active_present)
    try:
        if active_present:
            archive = archive_existing_backup(archive_existing_meta or {})
        _publish_backup_staging(stage)
    except Exception:
        if stage.exists():
            _remove_own_staging_dir(stage)
        if had_active_set and archive is not None:
            try:
                _restore_active_backup_from_archive(archive)
            except Exception as restore_exc:
                raise RuntimeError(
                    f"新备份发布失败，且旧基线自动恢复失败；旧基线仍完整保存在 {archive}: {restore_exc}"
                )
        elif not had_active_set:
            for dst in (boot_bak, ggm_bak, meta_path):
                if dst.exists():
                    try:
                        set_file_readonly(dst, False)
                        dst.unlink()
                    except OSError:
                        pass
        raise
    if archive is not None:
        print(f"[Backup] 已将旧版本备份完整归档至: {archive}")
    print("[Backup] 已创建原版只读备份至:", BACKUP_DIR)
    return meta, boot_bytes, ggm_bytes


def patch_boot_config_bytes(orig_bytes: bytes, overrides: dict[str, str]) -> bytes:
    bom = b"\xef\xbb\xbf" if orig_bytes.startswith(b"\xef\xbb\xbf") else b""
    text = orig_bytes[len(bom):].decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    raw_lines = text.splitlines(keepends=True)
    had_trailing_nl = text.endswith(("\r\n", "\n", "\r"))

    seen: set[str] = set()
    out: list[str] = []
    for raw_line in raw_lines:
        if raw_line.endswith("\r\n"):
            body, eol = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n"):
            body, eol = raw_line[:-1], "\n"
        elif raw_line.endswith("\r"):
            body, eol = raw_line[:-1], "\r"
        else:
            body, eol = raw_line, ""

        stripped = body.lstrip()
        if stripped and not stripped.startswith("#") and "=" in body:
            lhs, _rhs = body.split("=", 1)
            key = lhs.strip()
            if key in overrides:
                if key in seen:
                    continue
                out.append(f"{lhs}={overrides[key]}{eol}")
                seen.add(key)
                continue
        out.append(raw_line)

    appended = [f"{key}={val}" for key, val in overrides.items() if key not in seen]
    if appended:
        if out and not out[-1].endswith(("\r\n", "\n", "\r")):
            out[-1] = out[-1] + newline
        for idx, entry in enumerate(appended):
            if idx < len(appended) - 1 or had_trailing_nl:
                out.append(entry + newline)
            else:
                out.append(entry)

    return bom + "".join(out).encode("utf-8")


def patch_boot_config(orig_text: str, overrides: dict) -> str:
    return patch_boot_config_bytes(orig_text.encode("utf-8"), overrides).decode("utf-8")


def patch_ggm(orig_bytes: bytes, ultra_cfg: dict, medium_cfg: dict) -> bytes:
    verify_original_values(orig_bytes)
    for name, value in {**ultra_cfg, **medium_cfg}.items():
        validate_quality_value(name, value)
    buf = bytearray(orig_bytes)
    for name, rel_off, fmt, _, _ in QUALITY_FIELDS:
        if name in ultra_cfg:
            struct.pack_into(fmt, buf, ULTRA_BASE + rel_off, ultra_cfg[name])
        if name in medium_cfg:
            struct.pack_into(fmt, buf, MEDIUM_BASE + rel_off, medium_cfg[name])
    if len(buf) != len(orig_bytes):
        raise RuntimeError("globalgamemanagers 补丁后字节长度变化，已中止！")
    verify_ggm_structure(buf)
    validate_quality_bytes(buf)
    return bytes(buf)


def diff_within_qs_only(orig_ggm: bytes, live_ggm: bytes) -> bool:
    if len(orig_ggm) != len(live_ggm):
        return False
    return (
        orig_ggm[:QS_HEADER_OFF] == live_ggm[:QS_HEADER_OFF]
        and orig_ggm[QS_HEADER_OFF + QS_OBJ_SIZE :] == live_ggm[QS_HEADER_OFF + QS_OBJ_SIZE :]
    )


def classify_live_files(
    meta: dict,
    orig_boot_bytes: bytes,
    orig_ggm_bytes: bytes,
    boot_dst: pathlib.Path,
    ggm_dst: pathlib.Path,
    state_data: dict | None,
) -> dict:
    orig_boot_sha = meta["boot.config"]["sha256"]
    orig_ggm_sha = meta["globalgamemanagers"]["sha256"]
    orig_boot_kv, _ = parse_boot_config_kv(orig_boot_bytes)
    orig_guid = orig_boot_kv.get("build-guid", "")

    boot_live = inspect_target_file(boot_dst)
    ggm_live = inspect_target_file(ggm_dst)
    live_boot_bytes = boot_live["bytes"]
    live_ggm_bytes = ggm_live["bytes"]
    live_boot_sha = boot_live["sha256"]
    live_ggm_sha = ggm_live["sha256"]
    live_guid = None
    if live_boot_bytes is not None:
        live_boot_kv, _ = parse_boot_config_kv(live_boot_bytes)
        live_guid = live_boot_kv.get("build-guid", "")

    profile_boot_shas: dict[str, str] = {}
    profile_ggm_shas: dict[str, str] = {}
    for pname, prof in PROFILES.items():
        profile_boot_shas[pname] = sha256_bytes(patch_boot_config_bytes(orig_boot_bytes, prof["boot_config"]))
        profile_ggm_shas[pname] = sha256_bytes(patch_ggm(orig_ggm_bytes, prof["ultra"], prof["medium"]))

    state_same_baseline = (
        isinstance(state_data, dict)
        and isinstance(state_data.get("orig_meta"), dict)
        and state_data["orig_meta"].get("boot.config", {}).get("sha256") == orig_boot_sha
        and state_data["orig_meta"].get("globalgamemanagers", {}).get("sha256") == orig_ggm_sha
    )

    boot_matches_profiles = [p for p, h in profile_boot_shas.items() if h == live_boot_sha]
    ggm_matches_profiles = [p for p, h in profile_ggm_shas.items() if h == live_ggm_sha]

    if not boot_live["exists"]:
        boot_status = "missing"
    elif live_boot_sha == orig_boot_sha:
        boot_status = "stock"
    elif boot_matches_profiles:
        boot_status = "profile:" + "/".join(boot_matches_profiles)
    elif state_same_baseline and state_data.get("boot_sha256") == live_boot_sha and live_guid == orig_guid:
        boot_status = "legacy_mod"
    else:
        boot_status = "unknown"

    if not ggm_live["exists"]:
        ggm_status = "missing"
    elif live_ggm_sha == orig_ggm_sha:
        ggm_status = "stock"
    elif ggm_matches_profiles:
        ggm_status = "profile:" + "/".join(ggm_matches_profiles)
    elif (
        state_same_baseline
        and state_data.get("ggm_sha256") == live_ggm_sha
        and diff_within_qs_only(orig_ggm_bytes, live_ggm_bytes)
    ):
        ggm_status = "legacy_mod"
    else:
        ggm_status = "unknown"

    exact_both_profiles = [p for p in PROFILES if p in boot_matches_profiles and p in ggm_matches_profiles]
    if boot_status == "unknown" or ggm_status == "unknown":
        overall = "unknown"
    elif boot_status == "missing" or ggm_status == "missing":
        overall = "missing"
    elif boot_status == "stock" and ggm_status == "stock":
        overall = "stock"
    elif exact_both_profiles:
        overall = f"profile:{exact_both_profiles[0]}"
    elif boot_status == "legacy_mod" or ggm_status == "legacy_mod":
        overall = "legacy_mod"
    else:
        overall = "partial"

    return {
        "overall": overall,
        "matched_profile": exact_both_profiles[0] if exact_both_profiles else None,
        "boot_status": boot_status,
        "ggm_status": ggm_status,
        "safe_to_overwrite": boot_status != "unknown" and ggm_status != "unknown",
        "live_boot_sha": live_boot_sha,
        "live_ggm_sha": live_ggm_sha,
        "live_boot_exists": boot_live["exists"],
        "live_ggm_exists": ggm_live["exists"],
        "live_boot_readonly": boot_live["readonly"],
        "live_ggm_readonly": ggm_live["readonly"],
        "orig_guid": orig_guid,
        "live_guid": live_guid,
    }


def _txn_file_kind(actual: dict, pre_exists: bool, pre_sha: str | None, target_sha: str | None) -> str:
    if actual["exists"] == pre_exists and (not pre_exists or actual["sha256"] == pre_sha):
        return "before"
    if actual["exists"] and target_sha and actual["sha256"] == target_sha:
        return "after"
    return "other"


def _state_json_matches(raw: bytes | None, obj: object) -> bool:
    if raw is None or not isinstance(obj, dict):
        return False
    try:
        return json.loads(raw.decode("utf-8")) == obj
    except Exception:
        return False


def _cleanup_txn_files() -> None:
    TXN_FILE.unlink(missing_ok=True)
    _remove_own_staging_dir(TXN_ROLLBACK_DIR)


def _restore_txn_state(txn: dict, pre_state_bytes: bytes | None) -> None:
    before_exists = bool(txn.get("state_before_exists"))
    if before_exists:
        if pre_state_bytes is None or sha256_bytes(pre_state_bytes) != txn.get("state_before_sha256"):
            raise RuntimeError("事务前 state.json 回滚副本校验失败。")
        atomic_write_bytes(STATE_FILE, pre_state_bytes)
    else:
        STATE_FILE.unlink(missing_ok=True)


def _restore_txn_target(path: pathlib.Path, rb_path: pathlib.Path, pre_exists: bool, pre_sha: str | None, readonly: bool | None) -> None:
    if pre_exists:
        if not rb_path.exists():
            raise RuntimeError(f"事务回滚副本缺失: {rb_path}")
        pre_bytes = rb_path.read_bytes()
        if sha256_bytes(pre_bytes) != pre_sha:
            raise RuntimeError(f"事务回滚副本校验失败: {rb_path}")
        atomic_write_bytes(path, pre_bytes)
        set_file_readonly(path, bool(readonly))
    else:
        actual = inspect_target_file(path)
        if actual["exists"]:
            set_file_readonly(path, False)
            path.unlink()


def recover_unfinished_txn() -> None:
    if not TXN_FILE.exists():
        return
    running = find_running_game_processes()
    if running:
        raise SystemExit(f"检测到游戏正在运行 ({running[0]})，拒绝在游戏运行期间执行事务恢复。")
    txn, err = safe_load_json(TXN_FILE)
    if err or txn is None:
        raise RuntimeError(
            f"检测到未完成的事务记录 {TXN_FILE.name} 但无法解析 ({err})，已保护现场，请人工核对游戏文件与备份。"
        )
    raw_root = txn.get("game_root")
    if not isinstance(raw_root, str) or not raw_root:
        raise RuntimeError("事务记录缺少 game_root，已保护现场，拒绝盲目回滚。")
    txn_root = pathlib.Path(raw_root)
    if canonical_path(txn_root) != canonical_path(GAME_ROOT):
        raise RuntimeError(
            f"事务记录属于另一个游戏目录 ({txn_root})，当前目标为 {GAME_ROOT}。"
            "已拒绝盲目回滚；请切回原目录处理该事务。"
        )
    for key in ("target_boot_sha256", "target_ggm_sha256"):
        if not isinstance(txn.get(key), str) or not txn.get(key):
            raise RuntimeError(f"事务记录缺少必要字段 {key}，已保护现场。")
    for exists_key, sha_key in (
        ("pre_boot_exists", "pre_boot_sha256"),
        ("pre_ggm_exists", "pre_ggm_sha256"),
    ):
        if bool(txn.get(exists_key, True)) and (not isinstance(txn.get(sha_key), str) or not txn.get(sha_key)):
            raise RuntimeError(f"事务记录缺少必要字段 {sha_key}，已保护现场。")

    rb_boot = TXN_ROLLBACK_DIR / "boot.config.pre"
    rb_ggm = TXN_ROLLBACK_DIR / "globalgamemanagers.pre"
    boot_dst = txn_root / BOOT_CONFIG_REL
    ggm_dst = txn_root / GGM_REL
    actual_boot = inspect_target_file(boot_dst)
    actual_ggm = inspect_target_file(ggm_dst)
    pre_boot_exists = bool(txn.get("pre_boot_exists", True))
    pre_ggm_exists = bool(txn.get("pre_ggm_exists", True))
    boot_kind = _txn_file_kind(actual_boot, pre_boot_exists, txn["pre_boot_sha256"], txn["target_boot_sha256"])
    ggm_kind = _txn_file_kind(actual_ggm, pre_ggm_exists, txn["pre_ggm_sha256"], txn["target_ggm_sha256"])

    pre_state_exists = bool(txn.get("state_before_exists", False))
    pre_state_bytes: bytes | None = None
    rb_state = TXN_ROLLBACK_DIR / "state.pre.json"
    if pre_state_exists and rb_state.exists():
        pre_state_bytes = rb_state.read_bytes()
    expected_state = txn.get("expected_state") if isinstance(txn.get("expected_state"), dict) else None
    try:
        current_state_bytes = STATE_FILE.read_bytes() if STATE_FILE.exists() else None
    except OSError as exc:
        raise RuntimeError(f"读取 state.json 失败，事务现场保持不动: {exc}")
    state_kind = "other"
    if current_state_bytes is None:
        state_kind = "before" if not pre_state_exists else "other"
    elif expected_state is not None and _state_json_matches(current_state_bytes, expected_state):
        state_kind = "expected"
    elif pre_state_bytes is not None and current_state_bytes == pre_state_bytes:
        state_kind = "before"

    if "other" in (boot_kind, ggm_kind):
        raise RuntimeError(
            "事务恢复检测到目标文件既不是事务前内容，也不是事务后内容（可能被启动器更新或人工修改）。"
            "已立即中止并保护现场，绝不写回旧文件。请先核对 .txn.json、.txn_rollback 与官方文件完整性。"
        )
    if state_kind == "other":
        raise RuntimeError(
            "事务恢复检测到 state.json 内容既不属于事务前状态，也不属于预期事务后状态。"
            "已中止并保护现场，请人工核对。"
        )

    if boot_kind == "after" and ggm_kind == "after":
        if expected_state is not None:
            expected_state_hashes_ok = (
                expected_state.get("boot_sha256") == txn["target_boot_sha256"]
                and expected_state.get("ggm_sha256") == txn["target_ggm_sha256"]
            )
            if not expected_state_hashes_ok:
                raise RuntimeError("事务记录中的预期 state.json 与目标文件哈希不一致，已中止并保护现场。")
            if state_kind != "expected":
                atomic_write_json(STATE_FILE, expected_state)
        set_file_readonly(boot_dst, bool(txn.get("pre_boot_readonly", False)))
        set_file_readonly(ggm_dst, bool(txn.get("pre_ggm_readonly", False)))
        _cleanup_txn_files()
        print("[Txn Recovery] 两个目标文件均已提交，已安全完成状态同步与日志清理。")
        return

    if boot_kind == "before" and ggm_kind == "before":
        if state_kind == "expected":
            _restore_txn_state(txn, pre_state_bytes)
        if pre_boot_exists:
            set_file_readonly(boot_dst, bool(txn.get("pre_boot_readonly", False)))
        if pre_ggm_exists:
            set_file_readonly(ggm_dst, bool(txn.get("pre_ggm_readonly", False)))
        _cleanup_txn_files()
        print("[Txn Recovery] 目标文件仍处于事务前状态，已清理事务记录。")
        return

    print("[Txn Recovery] 检测到事务只完成了一部分，正在校验回滚副本并恢复事务前状态...")
    _restore_txn_target(
        boot_dst, rb_boot, pre_boot_exists, txn["pre_boot_sha256"], txn.get("pre_boot_readonly")
    )
    _restore_txn_target(
        ggm_dst, rb_ggm, pre_ggm_exists, txn["pre_ggm_sha256"], txn.get("pre_ggm_readonly")
    )
    _restore_txn_state(txn, pre_state_bytes)
    _cleanup_txn_files()
    print("[Txn Recovery] 已成功恢复至中断前的文件与 state.json 状态。")


def commit_two_files_transactional(
    boot_dst: pathlib.Path,
    new_boot_bytes: bytes,
    ggm_dst: pathlib.Path,
    new_ggm_bytes: bytes,
    new_state: dict,
    expected_live: dict,
) -> None:
    if TXN_FILE.exists():
        raise RuntimeError("检测到未完成事务，拒绝开始新的文件提交。")
    _remove_own_staging_dir(TXN_ROLLBACK_DIR)
    pre_boot = inspect_target_file(boot_dst)
    pre_ggm = inspect_target_file(ggm_dst)
    expected_target_matches(boot_dst, ggm_dst, expected_live)
    pre_boot_bytes = pre_boot["bytes"]
    pre_ggm_bytes = pre_ggm["bytes"]
    new_boot_sha = sha256_bytes(new_boot_bytes)
    new_ggm_sha = sha256_bytes(new_ggm_bytes)
    state_before_exists = STATE_FILE.exists()
    try:
        state_before_bytes = STATE_FILE.read_bytes() if state_before_exists else None
    except OSError as exc:
        raise RuntimeError(f"读取事务前 state.json 失败: {exc}")

    TXN_ROLLBACK_DIR.mkdir(parents=True, exist_ok=False)
    rb_boot = TXN_ROLLBACK_DIR / "boot.config.pre"
    rb_ggm = TXN_ROLLBACK_DIR / "globalgamemanagers.pre"
    rb_state = TXN_ROLLBACK_DIR / "state.pre.json"
    if pre_boot["exists"]:
        atomic_write_bytes(rb_boot, pre_boot_bytes)
        if sha256_file(rb_boot) != pre_boot["sha256"]:
            _cleanup_txn_files()
            raise RuntimeError("事务前 boot.config 回滚副本校验失败。")
    if pre_ggm["exists"]:
        atomic_write_bytes(rb_ggm, pre_ggm_bytes)
        if sha256_file(rb_ggm) != pre_ggm["sha256"]:
            _cleanup_txn_files()
            raise RuntimeError("事务前 globalgamemanagers 回滚副本校验失败。")
    if state_before_exists and state_before_bytes is not None:
        atomic_write_bytes(rb_state, state_before_bytes)
        if sha256_file(rb_state) != sha256_bytes(state_before_bytes):
            _cleanup_txn_files()
            raise RuntimeError("事务前 state.json 回滚副本校验失败。")
    atomic_write_json(
        TXN_FILE,
        {
            "version": 2,
            "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "game_root": str(GAME_ROOT),
            "game_root_id": game_root_identity(GAME_ROOT),
            "pre_boot_exists": pre_boot["exists"],
            "pre_boot_sha256": pre_boot["sha256"],
            "pre_boot_readonly": pre_boot["readonly"],
            "pre_ggm_exists": pre_ggm["exists"],
            "pre_ggm_sha256": pre_ggm["sha256"],
            "pre_ggm_readonly": pre_ggm["readonly"],
            "target_boot_sha256": new_boot_sha,
            "target_ggm_sha256": new_ggm_sha,
            "state_before_exists": state_before_exists,
            "state_before_sha256": sha256_bytes(state_before_bytes) if state_before_bytes is not None else None,
            "expected_state": new_state,
        },
    )

    boot_tmp = boot_dst.parent / f".{boot_dst.name}.azuropt.{os.getpid()}.tmp"
    ggm_tmp = ggm_dst.parent / f".{ggm_dst.name}.azuropt.{os.getpid()}.tmp"
    boot_replaced = False
    ggm_replaced = False
    try:
        for tmp_path, payload, exp_sha in (
            (boot_tmp, new_boot_bytes, new_boot_sha),
            (ggm_tmp, new_ggm_bytes, new_ggm_sha),
        ):
            with tmp_path.open("wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            if sha256_file(tmp_path) != exp_sha:
                raise RuntimeError(f"暂存文件校验失败: {tmp_path.name}")

        expected_target_matches(boot_dst, ggm_dst, expected_live)
        if pre_boot["exists"]:
            set_file_readonly(boot_dst, False)
        os.replace(boot_tmp, boot_dst)
        boot_replaced = True
        expected_single = expected_live["ggm"]
        actual_ggm = inspect_target_file(ggm_dst)
        if actual_ggm["exists"] != bool(expected_single["exists"]) or (
            actual_ggm["exists"] and actual_ggm["sha256"] != expected_single["sha256"]
        ):
            raise RuntimeError("globalgamemanagers 在提交过程中被外部修改，已中止并回滚。")
        if actual_ggm["exists"]:
            set_file_readonly(ggm_dst, False)
        os.replace(ggm_tmp, ggm_dst)
        ggm_replaced = True

        if sha256_file(boot_dst) != new_boot_sha or sha256_file(ggm_dst) != new_ggm_sha:
            raise RuntimeError("目标文件替换后 SHA-256 校验失败，触发回滚。")

        set_file_readonly(boot_dst, bool(pre_boot["readonly"]) if pre_boot["exists"] else False)
        set_file_readonly(ggm_dst, bool(pre_ggm["readonly"]) if pre_ggm["exists"] else False)
        atomic_write_json(STATE_FILE, new_state)
        txn, txn_err = safe_load_json(TXN_FILE)
        if txn is not None and not txn_err:
            txn["phase"] = "state_committed"
            atomic_write_json(TXN_FILE, txn)
    except Exception:
        for p in (boot_tmp, ggm_tmp):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
        if boot_replaced or ggm_replaced:
            try:
                boot_kind = _txn_file_kind(
                    inspect_target_file(boot_dst), pre_boot["exists"], pre_boot["sha256"], new_boot_sha
                )
                ggm_kind = _txn_file_kind(
                    inspect_target_file(ggm_dst), pre_ggm["exists"], pre_ggm["sha256"], new_ggm_sha
                )
            except Exception as rb_exc:
                raise RuntimeError(
                    f"事务提交失败且回滚现场校验失败，现场已保留在 .txn.json / .txn_rollback: {rb_exc}"
                )
            if "other" in (boot_kind, ggm_kind):
                conflict = "、".join(
                    label
                    for label, kind in (("boot.config", boot_kind), ("globalgamemanagers", ggm_kind))
                    if kind == "other"
                )
                try:
                    if boot_replaced and boot_kind == "after":
                        _restore_txn_target(
                            boot_dst, rb_boot, pre_boot["exists"], pre_boot["sha256"], pre_boot["readonly"]
                        )
                    if ggm_replaced and ggm_kind == "after":
                        _restore_txn_target(
                            ggm_dst, rb_ggm, pre_ggm["exists"], pre_ggm["sha256"], pre_ggm["readonly"]
                        )
                    _restore_txn_state(
                        {
                            "state_before_exists": state_before_exists,
                            "state_before_sha256": sha256_bytes(state_before_bytes) if state_before_bytes is not None else None,
                        },
                        state_before_bytes,
                    )
                except Exception as rb_exc:
                    raise RuntimeError(
                        f"事务提交失败且部分撤销失败，外部修改与回滚现场均已保留在 .txn.json / .txn_rollback: {rb_exc}"
                    )
                raise RuntimeError(
                    f"检测到 {conflict} 在提交过程中被外部修改（内容既非事务前副本，也非本次事务写入），已中止并回滚。"
                    "逐文件判定：仅自动撤销确认仍为本事务写入的文件，外部修改保持不变；"
                    ".txn.json 与 .txn_rollback 已保留，请人工核对冲突文件后再重试。"
                )
            try:
                _restore_txn_target(
                    boot_dst, rb_boot, pre_boot["exists"], pre_boot["sha256"], pre_boot["readonly"]
                )
                _restore_txn_target(
                    ggm_dst, rb_ggm, pre_ggm["exists"], pre_ggm["sha256"], pre_ggm["readonly"]
                )
                _restore_txn_state(
                    {
                        "state_before_exists": state_before_exists,
                        "state_before_sha256": sha256_bytes(state_before_bytes) if state_before_bytes is not None else None,
                    },
                    state_before_bytes,
                )
            except Exception as rb_exc:
                raise RuntimeError(
                    f"事务提交失败且回滚失败，现场已保留在 .txn.json / .txn_rollback: {rb_exc}"
                )
        _cleanup_txn_files()
        raise

    _cleanup_txn_files()


def cmd_apply(profile_name: str, refresh_backup: bool = False) -> None:
    if profile_name not in PROFILES:
        raise SystemExit(f"未知预设: {profile_name}，可选: {', '.join(PROFILES.keys())}")
    prof = PROFILES[profile_name]
    boot_dst = GAME_ROOT / BOOT_CONFIG_REL
    ggm_dst = GAME_ROOT / GGM_REL

    with operation_lock():
        running = find_running_game_processes()
        if running:
            raise SystemExit(f"检测到游戏正在运行 ({running[0]})，请先退出游戏后再应用 Mod。")
        recover_unfinished_txn()

        backup_loaded = load_and_verify_backup()
        state_data, _ = safe_load_json(STATE_FILE)
        if backup_loaded is None:
            meta, orig_boot_bytes, orig_ggm_bytes = create_backup_atomic(boot_dst, ggm_dst)
        else:
            meta, orig_boot_bytes, orig_ggm_bytes = backup_loaded
            cls = classify_live_files(meta, orig_boot_bytes, orig_ggm_bytes, boot_dst, ggm_dst, state_data)
            if not cls["safe_to_overwrite"]:
                if refresh_backup:
                    verify_stock_boot_config(boot_dst.read_bytes())
                    verify_original_values(ggm_dst.read_bytes())
                    meta, orig_boot_bytes, orig_ggm_bytes = create_backup_atomic(
                        boot_dst, ggm_dst, archive_existing_meta=meta
                    )
                else:
                    guid_note = (
                        f"（build-guid 已变更: {cls['orig_guid']} -> {cls['live_guid']}）"
                        if cls["live_guid"] and cls["live_guid"] != cls["orig_guid"]
                        else ""
                    )
                    raise SystemExit(
                        f"检测到现场游戏文件与当前原版备份基线不匹配{guid_note} "
                        f"[boot={cls['boot_status']}, ggm={cls['ggm_status']}]。\n"
                        "客户端可能已更新或被外部修改，为防止用旧备份覆盖新版客户端，已中止写入。\n"
                        "若确认这是官方更新后的原版文件，请带 --refresh-backup 参数重新执行 apply 以归档旧备份并建立新基线。"
                    )

        cls = classify_live_files(meta, orig_boot_bytes, orig_ggm_bytes, boot_dst, ggm_dst, state_data)
        if not cls["live_boot_exists"] or not cls["live_ggm_exists"]:
            raise SystemExit("游戏配置文件不完整；apply 不会在缺失文件时写入，请先执行 restore 从完整备份修复。")
        if not cls["safe_to_overwrite"]:
            raise SystemExit(
                f"提交前复核发现现场文件不可安全覆盖 [boot={cls['boot_status']}, ggm={cls['ggm_status']}]，已中止。"
            )
        new_boot_bytes = patch_boot_config_bytes(orig_boot_bytes, prof["boot_config"])
        new_ggm_bytes = patch_ggm(orig_ggm_bytes, prof["ultra"], prof["medium"])
        now_ts = time.time()
        new_state = {
            "installed": True,
            "profile": profile_name,
            "game_root": str(GAME_ROOT),
            "applied_at": datetime.datetime.fromtimestamp(now_ts).isoformat(timespec="seconds"),
            "applied_at_ts": now_ts,
            "boot_sha256": sha256_bytes(new_boot_bytes),
            "ggm_sha256": sha256_bytes(new_ggm_bytes),
            "orig_meta": meta,
        }
        expected_live = {
            "boot": {"exists": cls["live_boot_exists"], "sha256": cls["live_boot_sha"]},
            "ggm": {"exists": cls["live_ggm_exists"], "sha256": cls["live_ggm_sha"]},
        }
        commit_two_files_transactional(
            boot_dst, new_boot_bytes, ggm_dst, new_ggm_bytes, new_state, expected_live
        )
        print(f"[Apply] 已成功应用预设: {profile_name}")
        print(f"        说明: {prof['description']}")
    cmd_status()


def cmd_restore(force: bool = False) -> None:
    boot_dst = GAME_ROOT / BOOT_CONFIG_REL
    ggm_dst = GAME_ROOT / GGM_REL
    with operation_lock():
        running = find_running_game_processes()
        if running:
            raise SystemExit(f"检测到游戏正在运行 ({running[0]})，请先退出游戏后再还原原版。")
        recover_unfinished_txn()

        backup_loaded = load_and_verify_backup()
        if backup_loaded is None:
            raise SystemExit("未找到原版备份目录，无法还原。")
        meta, orig_boot_bytes, orig_ggm_bytes = backup_loaded
        state_data, _ = safe_load_json(STATE_FILE)
        cls = classify_live_files(meta, orig_boot_bytes, orig_ggm_bytes, boot_dst, ggm_dst, state_data)

        now_ts = time.time()
        restored_state = {
            "installed": False,
            "profile": None,
            "game_root": str(GAME_ROOT),
            "restored_at": datetime.datetime.fromtimestamp(now_ts).isoformat(timespec="seconds"),
            "restored_at_ts": now_ts,
            "boot_sha256": sha256_bytes(orig_boot_bytes),
            "ggm_sha256": sha256_bytes(orig_ggm_bytes),
            "orig_meta": meta,
        }
        if cls["overall"] == "stock":
            atomic_write_json(STATE_FILE, restored_state)
            print("[Restore] 现场文件当前已是原版（SHA-256 一致），已同步更新状态记录。")
            return

        if not cls["safe_to_overwrite"] and not force:
            guid_note = (
                f"（build-guid 已变更: {cls['orig_guid']} -> {cls['live_guid']}）"
                if cls["live_guid"] and cls["live_guid"] != cls["orig_guid"]
                else ""
            )
            raise SystemExit(
                f"检测到现场游戏文件并非本工具从当前备份生成{guid_note} "
                f"[boot={cls['boot_status']}, ggm={cls['ggm_status']}]。\n"
                "客户端可能已更新，为防止旧备份覆盖新版客户端，已中止还原。\n"
                "如确认要强行用旧备份覆盖现场文件，请手动附加 --force 参数执行。"
            )

        expected_live = {
            "boot": {"exists": cls["live_boot_exists"], "sha256": cls["live_boot_sha"]},
            "ggm": {"exists": cls["live_ggm_exists"], "sha256": cls["live_ggm_sha"]},
        }
        commit_two_files_transactional(
            boot_dst, orig_boot_bytes, ggm_dst, orig_ggm_bytes, restored_state, expected_live
        )
        print("[Restore] 已按 SHA-256 事务性无损还原原版 boot.config 与 globalgamemanagers。")


def cmd_status() -> None:
    boot_dst = GAME_ROOT / BOOT_CONFIG_REL
    ggm_dst = GAME_ROOT / GGM_REL

    state, state_err = safe_load_json(STATE_FILE)
    backup_note = "尚未创建"
    orig_boot_bytes: bytes | None = None
    live_summary = "无法判定（无原版备份）"
    cls: dict | None = None
    try:
        backup_loaded = load_and_verify_backup()
        if backup_loaded is not None:
            meta, orig_boot_bytes, orig_ggm_bytes = backup_loaded
            guid_disp = meta.get("build_guid") or parse_boot_config_kv(orig_boot_bytes)[0].get("build-guid", "?")
            backup_note = f"完整且校验通过 (build-guid={guid_disp})"
            cls = classify_live_files(meta, orig_boot_bytes, orig_ggm_bytes, boot_dst, ggm_dst, state)
            ov = cls["overall"]
            if ov == "stock":
                live_summary = "原版 / 未启用（两份文件均与原版备份 SHA-256 一致）"
            elif ov.startswith("profile:"):
                live_summary = f"已验证启用 ({ov.split(':', 1)[1]})"
            elif ov == "legacy_mod":
                live_summary = "已启用（旧版 Mod 输出，与原版备份同基线）"
            elif ov == "partial":
                live_summary = f"部分覆盖 / 状态不一致 [boot={cls['boot_status']}, ggm={cls['ggm_status']}]"
            elif ov == "missing":
                live_summary = f"配置文件缺失 [boot={cls['boot_status']}, ggm={cls['ggm_status']}]，可用 restore 从完整备份重建"
            else:
                live_summary = f"未知版本 / 外部已修改 [boot={cls['boot_status']}, ggm={cls['ggm_status']}]"
    except Exception as exc:
        backup_note = f"异常: {exc}"
        live_summary = "原版备份校验异常"

    print("\n=== AzurOptMod 当前状态 ===")
    print(f"  目标游戏目录 : {GAME_ROOT} ({GAME_ROOT_SOURCE})")
    print(f"  磁盘实测状态 : {live_summary}")
    if state_err:
        print(f"  历史安装记录 : 状态文件异常 ({state_err})")
    elif state:
        rec = f"已启用 ({state.get('profile')})" if state.get("installed") else "原版 / 未启用"
        ts = state.get("applied_at") or state.get("restored_at") or ""
        suffix = f" @ {ts}" if ts else ""
        print(f"  历史安装记录 : {rec}{suffix}")
        if cls and state.get("installed") and cls["overall"] == "stock":
            print("  [提示] 历史记录为已启用，但磁盘文件已回到原版（可能被官方启动器校验还原）。")
    else:
        print("  历史安装记录 : 无")
    print(f"  原版备份状态 : {backup_note}")
    if TXN_FILE.exists():
        print("  [警告] 存在未完成的事务记录 .txn.json，下次 apply/restore 将自动尝试恢复。")

    print("\n[1] boot.config 关键项:")
    cur_boot, _ = parse_boot_config_kv(boot_dst.read_bytes()) if boot_dst.exists() else ({}, [])
    orig_boot, _ = parse_boot_config_kv(orig_boot_bytes) if orig_boot_bytes is not None else ({}, [])
    watch_keys = [
        "d3d11-runtime-async-shader",
        "d3d11-runtime-async-shader-wait-budget-ms",
        "d3d11-runtime-async-shader-sync-prefixes",
        "manjuu-enable-shader-memory-optimization",
        "manjuu-enable-shader-variant-recording",
        "gc-max-time-slice",
        "memorysetup-main-allocator",
        "memorysetup-mimalloc-disable-bucket-allocator",
        "memorysetup-mimalloc-arena-eager-commit",
        "memorysetup-mimalloc-purge-delay",
        "memorysetup-mimalloc-purge-decommits",
        "memorysetup-bucket-allocator-block-count",
        "memorysetup-main-allocator-block-size",
        "memorysetup-thread-allocator-block-size",
        "memorysetup-cache-allocator-block-size",
        "memorysetup-gfx-main-allocator-block-size",
        "memorysetup-gfx-thread-allocator-block-size",
        "memorysetup-typetree-allocator-block-size",
        "memorysetup-temp-allocator-size-main",
        "memorysetup-job-temp-allocator-block-size",
        "memorysetup-job-temp-allocator-block-size-background",
        "memorysetup-temp-allocator-size-preload-manager",
        "memorysetup-temp-allocator-size-job-worker",
        "memorysetup-temp-allocator-size-gfx",
        "memorysetup-temp-allocator-size-background-worker",
        "job-worker-count",
        "background-job-worker-count",
        "gc-helper-count",
        "job-system-wait-spin-time-ns",
    ]
    for k in watch_keys:
        ov = orig_boot.get(k, "<未设置>")
        cv = cur_boot.get(k, "<未设置>")
        if ov == "<未设置>" and cv == "<未设置>":
            continue
        mark = " *" if ov != cv else ""
        if k == "d3d11-runtime-async-shader-sync-prefixes":
            ov_d = f"{len([x for x in ov.split(',') if x])} prefixes" if ov != "<未设置>" else ov
            cv_d = f"{len([x for x in cv.split(',') if x])} prefixes" if cv != "<未设置>" else cv
            print(f"  {k:46s}: {ov_d:>10s} -> {cv_d:>10s}{mark}")
            continue
        print(f"  {k:46s}: {ov:>10s} -> {cv:>10s}{mark}")

    print("\n[2] globalgamemanagers -> QualitySettings (Ultra / Medium):")
    if not ggm_dst.exists():
        print("  [缺失] globalgamemanagers 不存在")
        return
    ggm_bytes = ggm_dst.read_bytes()
    try:
        verify_ggm_structure(ggm_bytes)
    except Exception as exc:
        print(f"  [异常] 无法解析 QualitySettings: {exc}")
        return
    for name, rel_off, fmt, exp_u, exp_m in QUALITY_FIELDS:
        vu = struct.unpack_from(fmt, ggm_bytes, ULTRA_BASE + rel_off)[0]
        vm = struct.unpack_from(fmt, ggm_bytes, MEDIUM_BASE + rel_off)[0]
        vu_s = f"{vu:.2f}" if (fmt == "<f" and not math.isnan(vu)) else str(vu)
        vm_s = f"{vm:.2f}" if (fmt == "<f" and not math.isnan(vm)) else str(vm)
        u_changed = struct.pack(fmt, exp_u) != ggm_bytes[ULTRA_BASE + rel_off : ULTRA_BASE + rel_off + struct.calcsize(fmt)]
        m_changed = struct.pack(fmt, exp_m) != ggm_bytes[MEDIUM_BASE + rel_off : MEDIUM_BASE + rel_off + struct.calcsize(fmt)]
        mark = " *" if (u_changed or m_changed) else ""
        print(f"  {name:36s}: Ultra {exp_u!s:>7s} -> {vu_s:>7s} | Medium {exp_m!s:>7s} -> {vm_s:>7s}{mark}")


def parse_allocator_sections(lines: list[str]) -> tuple[dict[str, list[str]], list[tuple[str, list[str]]]]:
    sections: dict[str, list[str]] = {}
    buckets: list[tuple[str, list[str]]] = []
    cur_parent: str | None = None
    cur_section: str | None = None
    cur_bucket_lines: list[str] | None = None

    header_re = re.compile(r"^(\s*)\[(ALLOC_[^\]]+)\](.*)$")
    for line in lines:
        m = header_re.match(line)
        if m:
            indent = len(m.group(1))
            name = m.group(2).strip()
            if indent == 0:
                cur_parent = name
                cur_section = name
                cur_bucket_lines = None
                sections.setdefault(name, [])
            else:
                if name == "ALLOC_BUCKET":
                    cur_bucket_lines = []
                    buckets.append((cur_parent or "UNKNOWN", cur_bucket_lines))
                    cur_section = None
                else:
                    cur_bucket_lines = None
                    cur_section = name
                    sections.setdefault(name, [])
            continue

        if cur_bucket_lines is not None:
            if line.strip() == "" and len(cur_bucket_lines) > 0:
                cur_bucket_lines = None
            else:
                cur_bucket_lines.append(line)
        elif cur_section is not None:
            sections[cur_section].append(line)

    return sections, buckets


def cmd_verify(log_path: pathlib.Path | None = None) -> int:
    target_log = log_path if log_path is not None else PLAYER_LOG
    if not target_log.exists():
        print(f"[Verify] 未找到日志文件: {target_log}")
        return 2
    try:
        stat_res = target_log.stat()
        text = target_log.read_text(encoding="utf-8", errors="ignore")
    except PermissionError:
        print(f"[Verify] 无法读取日志文件（可能正被游戏独占锁定）: {target_log}")
        return 2
    except OSError as exc:
        print(f"[Verify] 读取日志文件失败: {exc}")
        return 2

    log_mtime_str = datetime.datetime.fromtimestamp(stat_res.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    print(f"=== Player.log 生效核验 ({stat_res.st_size} B, 更新时间: {log_mtime_str}) ===")
    print(f"  日志路径: {target_log}")

    if stat_res.st_size == 0 or not text.strip():
        print("[Verify Verdict] EMPTY: 日志为空（可能刚启动或被截断）。")
        return 2

    lines = text.splitlines()
    async_pso_line = None
    async_shader_line = None
    allocator_line = None
    for l in lines:
        if async_pso_line is None and "D3D11 Shader Runtime Async PSO:" in l:
            async_pso_line = l.strip()
        elif async_shader_line is None and "D3D11 Runtime Async Shader:" in l:
            async_shader_line = l.strip()
        elif allocator_line is None and "Player Main Allocator:" in l:
            allocator_line = l.strip()
        if async_pso_line and async_shader_line and allocator_line:
            break

    for line in (async_pso_line, allocator_line, async_shader_line):
        if line:
            print(" ", line)

    if not async_pso_line and not allocator_line:
        print("[Verify Verdict] INCOMPLETE: 未找到引擎启动参数记录（日志文件可能不完整或非标准 Player.log）。")
        return 2

    loads = [l.strip() for l in lines if "总计加载时长" in l]
    if loads:
        print("\n[场景加载耗时]")
        for l in loads:
            print(" ", l)

    unloads = [float(x) for x in re.findall(r"Total:\s+(\d+(?:\.\d+)?)\s+ms\s+\(FindLiveObjects:", text)]
    if unloads:
        print(f"\n[UnloadUnusedAssets] count={len(unloads)}, avg={sum(unloads)/len(unloads):.1f} ms, max={max(unloads):.1f} ms")

    sections, buckets = parse_allocator_sections(lines)
    if buckets:
        seen_sigs: dict[tuple[str, int], list[str]] = {}
        for parent, blines in buckets:
            body = "\n".join(blines)
            m_blk = re.search(r"Used Block count\s+(\d+)", body)
            used_blk = m_blk.group(1) if m_blk else "?"
            fails = sum(int(x) for x in re.findall(r"Failed count:\s+(\d+)", body))
            seen_sigs.setdefault((used_blk, fails), []).append(parent)
        for (used_blk, fails), parents in seen_sigs.items():
            print(
                f"\n[ALLOC_BUCKET] Used Block count={used_blk}, Total Failed Allocations={fails:,}"
                f" (共享自: {', '.join(parents)})"
            )
    elif not sections:
        print("\n[ALLOC_BUCKET] 未找到退出内存统计（游戏可能仍在运行或异常中断）。")
    else:
        print("\n[ALLOC_BUCKET] 未出现。")

    for sec_prefix in ("ALLOC_DEFAULT_MAIN", "ALLOC_CACHEOBJECTS_MAIN", "ALLOC_GFX_MAIN", "ALLOC_TEMP_JOB_ASYNC"):
        matched_key = next((k for k in sections if k.startswith(sec_prefix)), None)
        if matched_key is None:
            continue
        print(f"\n[{matched_key}]")
        for c in sections[matched_key]:
            cs = c.strip()
            if any(
                w in cs
                for w in (
                    "Requested Block Size",
                    "Initial Block Size",
                    "Peak Block count",
                    "Peak Allocated",
                    "Peak Large",
                    "Overflow Count",
                    "Mimalloc statistics",
                    "heap waits",
                    "purged",
                    "purges",
                    "commits",
                    "peak rss",
                )
            ):
                print(" ", cs)

    expected_profile: str | None = None
    live_overall = "unknown"
    backup_error: str | None = None
    state_data, _ = safe_load_json(STATE_FILE)
    try:
        backup_loaded = load_and_verify_backup()
        if backup_loaded is not None:
            meta, orig_boot_bytes, orig_ggm_bytes = backup_loaded
            cls = classify_live_files(
                meta, orig_boot_bytes, orig_ggm_bytes, GAME_ROOT / BOOT_CONFIG_REL, GAME_ROOT / GGM_REL, state_data
            )
            live_overall = cls["overall"]
            expected_profile = cls["matched_profile"]
        else:
            backup_error = "未找到原版备份集"
    except Exception as exc:
        backup_error = str(exc)
        print(f"\n[Verify] 原版备份读取/解析异常（无法判定）: {exc}")

    ref_ts = None
    if isinstance(state_data, dict):
        ref_ts = state_data.get("applied_at_ts") if expected_profile else state_data.get("restored_at_ts")
    if ref_ts is None and STATE_FILE.exists() and expected_profile is not None:
        ref_ts = STATE_FILE.stat().st_mtime

    if ref_ts is not None and stat_res.st_mtime + 1.0 < ref_ts:
        ref_str = datetime.datetime.fromtimestamp(ref_ts).strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"\n[Verify Verdict] STALE: 日志时间 ({log_mtime_str}) 早于最近一次配置变更 ({ref_str})。\n"
            "  提示：请用常规方式（勿用 -nolog）启动并退出游戏一次后再运行 verify。"
        )
        return 2

    m_pso = re.search(
        r"D3D11 Shader Runtime Async PSO:\s*(enabled|disabled).*?Wait Budget:\s*([0-9.]+)\s*ms",
        async_pso_line or "",
    )
    obs_pso = m_pso.group(1) if m_pso else None
    obs_budget = float(m_pso.group(2)) if m_pso else None
    m_alloc = re.search(r"Player Main Allocator:\s*(\S+)", allocator_line or "")
    obs_alloc = m_alloc.group(1) if m_alloc else None
    m_pref = re.search(r"Sync Prefixes:\s*(\d+)", async_shader_line or "")
    obs_prefixes = int(m_pref.group(1)) if m_pref else None

    mismatches: list[str] = []
    missing_observations: list[str] = []
    if expected_profile is not None:
        prof_boot = PROFILES[expected_profile]["boot_config"]
        exp_pso = "enabled" if prof_boot.get("d3d11-runtime-async-shader") == "1" else "disabled"
        exp_alloc = prof_boot.get("memorysetup-main-allocator", "dynamic")
        budget_key = "d3d11-runtime-async-shader-wait-budget-ms"
        exp_budget = float(prof_boot[budget_key]) if budget_key in prof_boot else None
        exp_pref = len([x for x in prof_boot.get("d3d11-runtime-async-shader-sync-prefixes", "").split(",") if x])
        if obs_pso is None:
            missing_observations.append("日志中缺少 D3D11 Shader Runtime Async PSO 实测值")
        if obs_alloc is None:
            missing_observations.append("日志中缺少 Player Main Allocator 实测值")
        if obs_pso != exp_pso:
            mismatches.append(f"Async PSO 实测={obs_pso}，预期={exp_pso}")
        if obs_alloc != exp_alloc:
            mismatches.append(f"Main Allocator 实测={obs_alloc}，预期={exp_alloc}")
        if exp_pso == "enabled":
            if obs_prefixes is None:
                missing_observations.append("日志中缺少 Sync Prefixes 实测值")
            elif obs_prefixes != exp_pref:
                mismatches.append(f"Sync Prefixes 实测={obs_prefixes}，预期={exp_pref}")
        if exp_budget is not None:
            if obs_budget is None:
                missing_observations.append("日志中缺少 Wait Budget 实测值")
            elif abs(obs_budget - exp_budget) > 0.05:
                mismatches.append(f"Wait Budget 实测={obs_budget} ms，预期={exp_budget:.1f} ms")
        if sections and "ALLOC_CACHEOBJECTS_MAIN" in sections:
            co_text = "\n".join(sections["ALLOC_CACHEOBJECTS_MAIN"])
            if "Requested Block Size 64.0 MB" not in co_text:
                mismatches.append("ALLOC_CACHEOBJECTS_MAIN 未见 64.0 MB 扩容块大小")
    elif live_overall == "stock":
        if obs_pso != "disabled":
            mismatches.append(f"当前磁盘为原版，但日志显示 Async PSO={obs_pso}")
        if obs_alloc != "dynamic":
            mismatches.append(f"当前磁盘为原版，但日志显示 Allocator={obs_alloc}")

    if backup_error is not None:
        print(f"\n[Verify Verdict] UNVERIFIED / INDETERMINATE: 原版备份不可用（{backup_error}），无法可靠判定。")
        return 2
    if live_overall != "stock" and not live_overall.startswith("profile:"):
        print(
            f"\n[Verify Verdict] UNVERIFIED / INDETERMINATE: 当前磁盘状态为 {live_overall}，"
            "既不是明确原版也不是已知预设，禁止输出 MATCH。"
        )
        return 2
    if missing_observations:
        print("\n[Verify Verdict] UNVERIFIED / INDETERMINATE: 日志证据不完整，无法确认所有适用校验项：")
        for item in missing_observations:
            print("  -", item)
        return 2
    if mismatches:
        print("\n[Verify Verdict] MISMATCH: 日志中的引擎配置与当前磁盘状态不符：")
        for item in mismatches:
            print("  -", item)
        return 1

    shutdown_note = "" if sections else "（注意：尚未记录退出内存汇总，游戏可能仍在运行）"
    print(f"\n[Verify Verdict] MATCH: 日志引擎参数与当前磁盘状态 ({live_overall}) 一致。{shutdown_note}")
    return 0


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


def _query_process_image(pid: int) -> str | None:
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k32.OpenProcess.restype = wt.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    k32.QueryFullProcessImageNameW.restype = wt.BOOL
    k32.CloseHandle.argtypes = [wt.HANDLE]
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(32768)
        sz = wt.DWORD(len(buf))
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
            return buf.value
        return None
    finally:
        k32.CloseHandle(h)


def find_running_game_processes(target_exe: str = "azurpromilia.exe") -> list[str]:
    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wt.BOOL
    k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.Process32NextW.restype = wt.BOOL
    k32.CloseHandle.argtypes = [wt.HANDLE]

    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE or not snap:
        raise RuntimeError("系统进程枚举失败（CreateToolhelp32Snapshot 返回无效句柄），为保证安全已中止操作。")
    matches: list[str] = []
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(pe)
        if not k32.Process32FirstW(snap, ctypes.byref(pe)):
            raise RuntimeError("系统进程枚举失败（Process32FirstW 失败），为保证安全已中止操作。")
        while True:
            if pe.szExeFile.lower() == target_exe.lower():
                img = _query_process_image(pe.th32ProcessID)
                matches.append(f"PID={pe.th32ProcessID} {img or pe.szExeFile}")
            if not k32.Process32NextW(snap, ctypes.byref(pe)):
                break
    finally:
        k32.CloseHandle(snap)
    return matches


def is_game_running() -> bool:
    return bool(find_running_game_processes())


def resolve_temp_manjuu_dir(temp_root_override: str | None = None) -> tuple[pathlib.Path, str]:
    if temp_root_override:
        return pathlib.Path(temp_root_override).expanduser().resolve() / "manjuu", "命令行 --temp-root"

    env_temp = os.environ.get("TEMP") or os.environ.get("TMP")
    is_appcontainer = bool(
        env_temp and ("\\AppData\\Local\\Packages\\" in env_temp and "\\AC\\Temp" in env_temp)
    )
    if env_temp and not is_appcontainer:
        return pathlib.Path(env_temp) / "manjuu", "环境变量 %TEMP%"

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            raw_val, _typ = winreg.QueryValueEx(key, "TEMP")
            expanded = os.path.expandvars(str(raw_val))
            if expanded:
                return pathlib.Path(expanded) / "manjuu", "用户注册表 HKCU\\Environment\\TEMP"
    except OSError:
        pass

    return pathlib.Path.home() / "AppData/Local/Temp/manjuu", "默认用户临时目录"


def normalize_win_link_target(raw_target: str) -> str:
    t = raw_target
    if t.startswith("\\\\?\\UNC\\"):
        return "\\\\" + t[8:]
    if t.startswith("\\??\\UNC\\"):
        return "\\\\" + t[8:]
    if t.startswith("\\\\?\\"):
        return t[4:]
    if t.startswith("\\??\\"):
        return t[4:]
    return t


def get_reparse_info(path: pathlib.Path) -> dict:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {"exists": False, "is_reparse": False, "is_junction": False, "is_dir": False, "target": None, "tag": 0}
    attrs = getattr(st, "st_file_attributes", 0)
    is_reparse = bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    tag = getattr(st, "st_reparse_tag", 0) if is_reparse else 0
    is_dir = stat.S_ISDIR(st.st_mode)
    is_junc = is_reparse and tag == IO_REPARSE_TAG_MOUNT_POINT
    target = None
    if is_reparse:
        try:
            target = normalize_win_link_target(os.readlink(path))
        except OSError:
            target = "<无法读取目标>"
    return {
        "exists": True,
        "is_reparse": is_reparse,
        "is_junction": is_junc,
        "is_dir": is_dir,
        "target": target,
        "tag": tag,
    }


def is_our_managed_junction(manjuu_dir: pathlib.Path, target_dir: pathlib.Path) -> bool:
    info = get_reparse_info(manjuu_dir)
    if not info["is_junction"] or not info["target"] or info["target"].startswith("<"):
        return False
    try:
        cur_norm = os.path.normcase(os.path.abspath(info["target"]))
        exp_norm = os.path.normcase(os.path.abspath(str(target_dir)))
        if cur_norm != exp_norm:
            return False
        if target_dir.exists() and manjuu_dir.exists():
            return os.path.samefile(manjuu_dir, target_dir)
        return True
    except OSError:
        return False


def assert_no_reparse_in_chain(base: pathlib.Path, rel_subpath: pathlib.Path | None = None) -> None:
    check_paths = [base]
    if rel_subpath is not None:
        cur = base
        for part in rel_subpath.parts:
            cur = cur / part
            check_paths.append(cur)
    for p in check_paths:
        info = get_reparse_info(p)
        if info["is_reparse"]:
            raise RuntimeError(f"安全检查中止：路径 {p} 为重解析点/联接 (-> {info['target']})，拒绝穿越操作。")


def assert_no_reparse_in_full_chain(path: pathlib.Path) -> None:
    absolute = pathlib.Path(os.path.abspath(str(path)))
    cur = pathlib.Path(absolute.anchor)
    parts = absolute.parts[1:] if absolute.anchor else absolute.parts
    for part in parts:
        cur = cur / part
        info = get_reparse_info(cur)
        if info["exists"] and info["is_reparse"]:
            raise RuntimeError(
                f"安全检查中止：目标完整路径链中的 {cur} 是重解析点/联接 (-> {info['target']})，拒绝穿越。"
            )


def assert_no_reparse_tree(root: pathlib.Path) -> None:
    info = get_reparse_info(root)
    if not info["exists"]:
        return
    if info["is_reparse"]:
        raise RuntimeError(f"安全检查中止：{root} 是重解析点/联接 (-> {info['target']})。")
    if not info["is_dir"]:
        raise RuntimeError(f"安全检查中止：{root} 不是常规目录。")
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    ep = pathlib.Path(entry.path)
                    st = os.lstat(ep)
                    if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
                        raise RuntimeError(f"安全检查中止：目标既有目录树中发现重解析点/联接 {ep}。")
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(ep)
                    elif not stat.S_ISREG(st.st_mode):
                        raise RuntimeError(f"安全检查中止：目标既有目录树中出现非普通文件/目录 {ep}。")
        except RuntimeError:
            raise
        except OSError as exc:
            raise RuntimeError(f"安全检查中止：无法完整扫描目标目录树 {cur}: {exc}")


def walk_safe_tree(root: pathlib.Path) -> tuple[list[pathlib.Path], list[tuple[pathlib.Path, int]], list[pathlib.Path]]:
    dirs: list[pathlib.Path] = []
    files: list[tuple[pathlib.Path, int]] = []
    reparse_hits: list[pathlib.Path] = []
    root_resolved = root.resolve()

    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    ep = pathlib.Path(entry.path)
                    try:
                        st = os.lstat(ep)
                    except OSError as exc:
                        raise RuntimeError(f"扫描目录时无法读取条目状态: {ep}: {exc}")
                    if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
                        reparse_hits.append(ep)
                        continue
                    try:
                        ep.resolve().relative_to(root_resolved)
                    except ValueError:
                        reparse_hits.append(ep)
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        dirs.append(ep)
                        stack.append(ep)
                    elif stat.S_ISREG(st.st_mode):
                        files.append((ep, st.st_size))
        except FileNotFoundError as exc:
            raise RuntimeError(f"扫描目录时条目消失，已中止以保证快照稳定: {cur}: {exc}")
        except OSError as exc:
            raise RuntimeError(f"扫描目录失败，已中止: {cur}: {exc}")
    return dirs, files, reparse_hits


def safe_scan_spcb(manjuu_root: pathlib.Path) -> tuple[int, int, list[pathlib.Path]]:
    cache_dir = manjuu_root / SHADER_CACHE_REL
    if not get_reparse_info(cache_dir)["exists"]:
        return 0, 0, []
    assert_no_reparse_in_chain(manjuu_root, SHADER_CACHE_REL)
    _dirs, files, reparse_hits = walk_safe_tree(cache_dir)
    spcb = [(p, sz) for p, sz in files if p.suffix.lower() == ".spcb"]
    return len(spcb), sum(sz for _, sz in spcb), reparse_hits


def safe_clean_spcb_under(manjuu_root: pathlib.Path) -> tuple[int, int]:
    cache_dir = manjuu_root / SHADER_CACHE_REL
    info = get_reparse_info(cache_dir)
    if not info["exists"]:
        return 0, 0
    if info["is_reparse"] or not info["is_dir"]:
        raise RuntimeError(f"安全检查中止：{cache_dir} 不是常规目录（reparse={info['is_reparse']}）。")
    assert_no_reparse_in_chain(manjuu_root, SHADER_CACHE_REL)
    _dirs, files, reparse_hits = walk_safe_tree(cache_dir)
    if reparse_hits:
        print(f"[Cache Clean] 已安全跳过 {len(reparse_hits)} 个重解析点/联接子项。")
    removed, freed = 0, 0
    for p, sz in files:
        if p.suffix.lower() != ".spcb":
            continue
        st = os.lstat(p)
        if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
            continue
        p.unlink()
        removed += 1
        freed += sz
    return removed, freed


def create_ntfs_junction(link_path: pathlib.Path, target_path: pathlib.Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["AZUROPT_JUNC_PARENT"] = str(link_path.parent)
    env["AZUROPT_JUNC_NAME"] = link_path.name
    env["AZUROPT_JUNC_TARGET"] = str(target_path)
    ps_script = (
        "New-Item -ItemType Junction "
        "-Path $env:AZUROPT_JUNC_PARENT "
        "-Name $env:AZUROPT_JUNC_NAME "
        "-Value $env:AZUROPT_JUNC_TARGET "
        "-ErrorAction Stop | Out-Null"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
        capture_output=True,
        text=True,
        env=env,
    )
    if res.returncode != 0:
        raise RuntimeError(f"创建 NTFS 目录联接失败: {(res.stderr or res.stdout).strip()}")


def copy_tree_verified(
    src_root: pathlib.Path,
    dst_root: pathlib.Path,
    skip_spcb: bool = False,
    check_conflicts: bool = True,
    manifest_out: list[dict] | None = None,
) -> tuple[int, int]:
    dirs, files, reparse_hits = walk_safe_tree(src_root)
    if reparse_hits:
        raise RuntimeError(
            f"源目录 {src_root} 内存在嵌套重解析点/联接 ({reparse_hits[0]})，为防跨目录操作已中止。"
        )
    spcb_root = (src_root / SHADER_CACHE_REL).resolve()
    selected_files: list[tuple[pathlib.Path, pathlib.Path, dict]] = []
    manifest: list[dict] = []
    skipped_spcb_cnt = 0
    for fp, sz in files:
        try:
            st = os.lstat(fp)
            if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
                raise RuntimeError(f"源文件是重解析点，拒绝复制: {fp}")
            if not stat.S_ISREG(st.st_mode):
                raise RuntimeError(f"源条目不是普通文件，拒绝复制: {fp}")
            rel = fp.relative_to(src_root)
            src_sha = sha256_file(fp)
        except RuntimeError:
            raise
        except OSError as exc:
            raise RuntimeError(f"扫描源文件失败，已中止: {fp}: {exc}")
        copy_this = True
        if skip_spcb and fp.suffix.lower() == ".spcb":
            try:
                fp.resolve().relative_to(spcb_root)
                skipped_spcb_cnt += 1
                copy_this = False
            except ValueError:
                pass
        dst_fp = dst_root / rel
        entry = {
            "path": rel.as_posix(),
            "size": sz,
            "mtime_ns": st.st_mtime_ns,
            "sha256": src_sha,
            "copy": copy_this,
        }
        manifest.append(entry)
        if not copy_this:
            continue
        if check_conflicts:
            dst_info = get_reparse_info(dst_fp)
            if dst_info["exists"]:
                if dst_info["is_reparse"] or dst_info["is_dir"] or sha256_file(dst_fp) != src_sha:
                    raise RuntimeError(f"目标位置已存在不同内容或异常类型的文件，拒绝覆盖: {dst_fp}")
        selected_files.append((fp, dst_fp, entry))

    for d in sorted(dirs, key=lambda p: len(p.parts)):
        dst_dir = dst_root / d.relative_to(src_root)
        dst_info = get_reparse_info(dst_dir)
        if dst_info["exists"] and (dst_info["is_reparse"] or not dst_info["is_dir"]):
            raise RuntimeError(f"目标子目录路径异常（重解析点或非目录），拒绝写入: {dst_dir}")
        dst_dir.mkdir(parents=True, exist_ok=True)

    copied_cnt = 0
    for fp, dst_fp, entry in selected_files:
        dst_fp.parent.mkdir(parents=True, exist_ok=True)
        if not dst_fp.exists():
            try:
                shutil.copy2(fp, dst_fp)
            except OSError as exc:
                raise RuntimeError(f"复制文件失败，已中止: {fp} -> {dst_fp}: {exc}")
            copied_cnt += 1
        dst_st = os.lstat(dst_fp)
        if getattr(dst_st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
            raise RuntimeError(f"复制目标变成重解析点，已中止: {dst_fp}")
        if not stat.S_ISREG(dst_st.st_mode) or dst_st.st_size != entry["size"]:
            raise RuntimeError(f"文件复制后大小/类型校验不一致: {dst_fp}")
        if sha256_file(dst_fp) != entry["sha256"]:
            raise RuntimeError(f"文件复制后 SHA-256 校验不一致: {dst_fp}")
        src_st = os.lstat(fp)
        if src_st.st_size != entry["size"] or src_st.st_mtime_ns != entry["mtime_ns"] or sha256_file(fp) != entry["sha256"]:
            raise RuntimeError(f"复制期间源文件发生改变，已中止以保证快照一致: {fp}")
    if manifest_out is not None:
        manifest_out.extend(manifest)
    return copied_cnt, skipped_spcb_cnt


def merge_staged_tree_verified(staging: pathlib.Path, target: pathlib.Path, manifest: list[dict]) -> int:
    moved = 0
    for entry in manifest:
        if not entry.get("copy"):
            continue
        rel = pathlib.Path(entry["path"])
        src = staging / rel
        dst = target / rel
        if not src.is_file() or get_reparse_info(src)["is_reparse"]:
            raise RuntimeError(f"迁移暂存文件缺失或异常: {src}")
        if sha256_file(src) != entry["sha256"]:
            raise RuntimeError(f"迁移暂存文件校验失败: {src}")
        if dst.exists():
            dst_info = get_reparse_info(dst)
            if dst_info["is_reparse"] or dst_info["is_dir"] or sha256_file(dst) != entry["sha256"]:
                raise RuntimeError(f"合并目标存在不同内容或异常类型，拒绝覆盖: {dst}")
            continue
        assert_no_reparse_in_full_chain(dst.parent)
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)
        if sha256_file(dst) != entry["sha256"]:
            raise RuntimeError(f"迁移合并后 SHA-256 校验失败: {dst}")
        moved += 1
    return moved


def safe_remove_manifest_matched(root: pathlib.Path, manifest: list[dict]) -> tuple[int, list[str]]:
    info = get_reparse_info(root)
    if not info["exists"]:
        return 0, []
    if info["is_reparse"] or not info["is_dir"]:
        raise RuntimeError(f"清理旧目录时发现根路径不是常规目录: {root}")
    dirs, files, reparse_hits = walk_safe_tree(root)
    if reparse_hits:
        return 0, [f"旧目录中发现重解析点 {reparse_hits[0]}，已整体保留现场，未删除任何文件"]

    manifest_map: dict[str, dict] = {}
    for entry in manifest:
        rel_text = str(entry.get("path") or "")
        rel = pathlib.PurePosixPath(rel_text)
        if not rel_text or rel.is_absolute() or ".." in rel.parts:
            return 0, [f"迁移清单包含非法相对路径 {rel_text!r}，已整体保留现场"]
        manifest_map[rel_text] = entry
    actual_paths = {fp.relative_to(root).as_posix() for fp, _sz in files}
    warnings = [
        f"复制后出现未列入已验证清单的新文件，已保留: {root / pathlib.PurePosixPath(rel)}"
        for rel in sorted(actual_paths - set(manifest_map))
    ]

    removed = 0
    for rel_text, entry in manifest_map.items():
        fp = root / pathlib.PurePosixPath(rel_text)
        try:
            st = os.lstat(fp)
        except FileNotFoundError:
            warnings.append(f"已验证清单中的文件已不存在，已跳过: {fp}")
            continue
        except OSError as exc:
            warnings.append(f"无法核对文件 {fp}: {exc}，已保留")
            continue
        if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT or not stat.S_ISREG(st.st_mode):
            warnings.append(f"文件类型已变化（重解析点/非普通文件），已保留: {fp}")
            continue
        if st.st_size != entry.get("size") or sha256_file(fp) != entry.get("sha256"):
            warnings.append(f"复制后文件大小或 SHA-256 已变化，已保留原文件: {fp}")
            continue
        try:
            set_file_readonly(fp, False)
            fp.unlink()
            removed += 1
        except OSError as exc:
            warnings.append(f"删除已验证文件失败，已保留: {fp}: {exc}")

    candidates: set[pathlib.Path] = set()
    for rel_text in manifest_map:
        cur = (root / pathlib.PurePosixPath(rel_text)).parent
        while cur != root.parent and cur != root:
            candidates.add(cur)
            cur = cur.parent
    for d in sorted(candidates, key=lambda p: len(p.parts), reverse=True):
        d_info = get_reparse_info(d)
        if not d_info["exists"]:
            continue
        if d_info["is_reparse"] or not d_info["is_dir"]:
            warnings.append(f"待清理路径类型异常，已保留: {d}")
            continue
        try:
            d.rmdir()
        except OSError:
            pass
    try:
        root.rmdir()
    except OSError:
        pass
    return removed, warnings


def safe_remove_regular_tree(root: pathlib.Path) -> None:
    dirs, files, reparse_hits = walk_safe_tree(root)
    if reparse_hits:
        raise RuntimeError(f"清理临时旧目录时发现重解析点 {reparse_hits[0]}，已中止删除。")
    for fp, _sz in files:
        set_file_readonly(fp, False)
        fp.unlink()
    for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        d.rmdir()
    root.rmdir()


def cmd_cache_status(temp_root_override: str | None = None) -> None:
    manjuu_dir, src_label = resolve_temp_manjuu_dir(temp_root_override)
    src_vol = pathlib.Path(manjuu_dir.anchor).drive or manjuu_dir.anchor
    dst_vol = pathlib.Path(MIGRATED_CACHE_DIR.anchor).drive or MIGRATED_CACHE_DIR.anchor
    info = get_reparse_info(manjuu_dir)
    managed = is_our_managed_junction(manjuu_dir, MIGRATED_CACHE_DIR)

    print("=== 着色器缓存状态 ===")
    print(f"  源缓存目录 : {manjuu_dir} (卷 {src_vol}, 来源: {src_label})")
    print(f"  迁移目标   : {MIGRATED_CACHE_DIR} (卷 {dst_vol})")
    if src_vol.lower() == dst_vol.lower():
        print("  [提示] 源目录与游戏目录位于同一磁盘卷，迁移仅集中管理目录，不改变物理写入磁盘。")

    if managed:
        print(f"  目录类型   : 本工具托管的 NTFS 目录联接 (Junction) -> {info['target']}")
    elif info["is_reparse"]:
        tag_desc = "NTFS Junction" if info["is_junction"] else f"重解析点(tag=0x{info['tag']:x})"
        print(f"  目录类型   : [外部/非本工具托管] {tag_desc} -> {info['target']}")
    elif info["exists"] and info["is_dir"]:
        print("  目录类型   : 普通目录（未迁移）")
    elif info["exists"]:
        print("  目录类型   : [异常] 非目录文件")
    else:
        print("  目录类型   : 当前不存在")

    if managed:
        cnt_d, sz_d, _ = safe_scan_spcb(MIGRATED_CACHE_DIR)
        print(f"  生效缓存   : {cnt_d} 个 .spcb 文件，共 {sz_d / (1024*1024):.2f} MiB (位于 {MIGRATED_CACHE_DIR / SHADER_CACHE_REL})")
    elif not info["is_reparse"] and info["is_dir"]:
        cnt_c, sz_c, _ = safe_scan_spcb(manjuu_dir)
        print(f"  生效缓存   : {cnt_c} 个 .spcb 文件，共 {sz_c / (1024*1024):.2f} MiB (位于 {manjuu_dir / SHADER_CACHE_REL})")
        if MIGRATED_CACHE_DIR.exists() and not get_reparse_info(MIGRATED_CACHE_DIR)["is_reparse"]:
            cnt_d, sz_d, _ = safe_scan_spcb(MIGRATED_CACHE_DIR)
            print(f"  迁移目录残留 : {cnt_d} 个 .spcb 文件，共 {sz_d / (1024*1024):.2f} MiB")
    elif info["is_reparse"]:
        print("  生效缓存   : 已跳过扫描（外部联接，为保证安全不自动下钻）")
    else:
        print("  生效缓存   : 0 个 .spcb 文件，共 0.00 MiB")


def cmd_cache_clean(temp_root_override: str | None = None) -> None:
    manjuu_dir, _ = resolve_temp_manjuu_dir(temp_root_override)
    with operation_lock():
        running = find_running_game_processes()
        if running:
            raise SystemExit(f"检测到游戏正在运行 ({running[0]})，请先退出游戏再清理缓存。")

        info = get_reparse_info(manjuu_dir)
        managed = is_our_managed_junction(manjuu_dir, MIGRATED_CACHE_DIR)
        if info["is_reparse"] and not managed:
            raise SystemExit(
                f"安全中止：{manjuu_dir} 是非本工具创建的外部重解析点/联接 (-> {info['target']})，拒绝穿越清理。"
            )
        if MIGRATED_CACHE_DIR.exists() and get_reparse_info(MIGRATED_CACHE_DIR)["is_reparse"]:
            raise SystemExit(f"安全中止：迁移目标 {MIGRATED_CACHE_DIR} 本身是重解析点，拒绝清理。")

        total_removed, total_freed = 0, 0
        if managed:
            r, f = safe_clean_spcb_under(MIGRATED_CACHE_DIR)
            total_removed += r
            total_freed += f
        else:
            if info["exists"] and info["is_dir"]:
                r, f = safe_clean_spcb_under(manjuu_dir)
                total_removed += r
                total_freed += f
            if MIGRATED_CACHE_DIR.exists() and MIGRATED_CACHE_DIR.is_dir():
                r, f = safe_clean_spcb_under(MIGRATED_CACHE_DIR)
                total_removed += r
                total_freed += f
        print(f"[Cache Clean] 已安全清理 {total_removed} 个 .spcb 缓存文件，释放 {total_freed / (1024*1024):.2f} MiB。")
    cmd_cache_status(temp_root_override)


def _write_cache_migration_state(state: dict) -> None:
    atomic_write_json(CACHE_MIGRATION_STATE_FILE, state)


def cmd_cache_migrate(
    clean_existing_junction: bool = False,
    keep_spcb: bool = False,
    temp_root_override: str | None = None,
) -> None:
    manjuu_dir, _ = resolve_temp_manjuu_dir(temp_root_override)
    with operation_lock():
        running = find_running_game_processes()
        if running:
            raise SystemExit(f"检测到游戏正在运行 ({running[0]})，请先退出游戏再迁移缓存。")

        target_info = get_reparse_info(MIGRATED_CACHE_DIR)
        if target_info["is_reparse"]:
            raise SystemExit(f"安全中止：目标目录 {MIGRATED_CACHE_DIR} 本身是重解析点，无法作为迁移目标。")

        info = get_reparse_info(manjuu_dir)
        if is_our_managed_junction(manjuu_dir, MIGRATED_CACHE_DIR):
            print(f"[Cache Migrate] 目录联接已就绪并指向目标目录: {MIGRATED_CACHE_DIR}")
            if clean_existing_junction:
                r, f = safe_clean_spcb_under(MIGRATED_CACHE_DIR)
                print(f"[Cache Migrate] 按 --clean 要求已清理 {r} 个 .spcb 文件（{f / (1024*1024):.2f} MiB）。")
            else:
                print("  提示：当前已迁移，未删除现有缓存；如需清理 .spcb 请运行 cache-clean 或附加 --clean。")
            cmd_cache_status(temp_root_override)
            return

        if info["is_reparse"]:
            raise SystemExit(
                f"安全中止：{manjuu_dir} 存在非本工具创建的重解析点/联接 (-> {info['target']})，拒绝自动删除或覆盖。"
            )
        if info["exists"] and not info["is_dir"]:
            raise SystemExit(f"安全中止：{manjuu_dir} 是普通文件而非目录，拒绝迁移。")
        if target_info["exists"] and not target_info["is_dir"]:
            raise SystemExit(f"安全中止：迁移目标 {MIGRATED_CACHE_DIR} 是普通文件而非目录。")
        if paths_overlap(manjuu_dir, MIGRATED_CACHE_DIR):
            raise SystemExit(
                f"安全中止：源目录 {manjuu_dir} 与迁移目标 {MIGRATED_CACHE_DIR} 相同或存在祖先/后代包含关系，"
                "继续操作可能形成循环联接。"
            )
        assert_no_reparse_in_full_chain(manjuu_dir)
        assert_no_reparse_in_full_chain(MIGRATED_CACHE_DIR)
        MIGRATED_CACHE_DIR.parent.mkdir(parents=True, exist_ok=True)
        assert_no_reparse_in_full_chain(MIGRATED_CACHE_DIR.parent)
        target_exists = get_reparse_info(MIGRATED_CACHE_DIR)["exists"]
        if target_exists:
            # Merging is allowed only after every existing target path is known to be link-free.
            assert_no_reparse_tree(MIGRATED_CACHE_DIR)

        migration_id = f"{os.getpid()}_{time.time_ns()}"
        staging = MIGRATED_CACHE_DIR.parent / f".{MIGRATED_CACHE_DIR.name}.azuropt_stage_{migration_id}"
        staging.mkdir(parents=False, exist_ok=False)
        probe = manjuu_dir.parent / f".azuropt_junc_probe_{os.getpid()}_{time.time_ns()}"
        try:
            create_ntfs_junction(probe, staging)
        finally:
            if get_reparse_info(probe)["exists"]:
                try:
                    os.rmdir(probe)
                except OSError:
                    pass
        migration_state = {
            "version": 1,
            "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "phase": "staging_created",
            "source": str(manjuu_dir),
            "target": str(MIGRATED_CACHE_DIR),
            "staging": str(staging),
            "old_backup": None,
            "manifest_file": str(CACHE_MIGRATION_MANIFEST_FILE),
        }
        _write_cache_migration_state(migration_state)

        if info["exists"] and info["is_dir"]:
            manifest: list[dict] = []
            copied_cnt, skipped_spcb = copy_tree_verified(
                manjuu_dir,
                staging,
                skip_spcb=not keep_spcb,
                check_conflicts=False,
                manifest_out=manifest,
            )
            assert_no_reparse_tree(staging)
            atomic_write_json(
                CACHE_MIGRATION_MANIFEST_FILE,
                {
                    "source": str(manjuu_dir),
                    "target": str(MIGRATED_CACHE_DIR),
                    "created_at": migration_state["started_at"],
                    "files": manifest,
                },
            )
            migration_state["phase"] = "staging_verified"
            migration_state["file_count"] = len(manifest)
            _write_cache_migration_state(migration_state)
            if target_exists:
                assert_no_reparse_tree(MIGRATED_CACHE_DIR)
                merge_staged_tree_verified(staging, MIGRATED_CACHE_DIR, manifest)
                _remove_own_staging_dir(staging)
                migration_state["phase"] = "target_merged"
            else:
                if get_reparse_info(MIGRATED_CACHE_DIR)["exists"]:
                    raise RuntimeError("迁移目标在暂存期间被其他进程创建，已中止；源目录保持不变。")
                os.rename(staging, MIGRATED_CACHE_DIR)
                migration_state["phase"] = "target_published"
            _write_cache_migration_state(migration_state)

            old_backup = manjuu_dir.parent / f".manjuu.azuropt_old_{os.getpid()}_{time.time_ns()}"
            if get_reparse_info(old_backup)["exists"]:
                raise RuntimeError(f"旧目录恢复位置已存在，拒绝覆盖: {old_backup}")
            migration_state["old_backup"] = str(old_backup)
            migration_state["phase"] = "source_rename_pending"
            _write_cache_migration_state(migration_state)
            os.rename(manjuu_dir, old_backup)
            migration_state["phase"] = "source_renamed"
            _write_cache_migration_state(migration_state)
            try:
                create_ntfs_junction(manjuu_dir, MIGRATED_CACHE_DIR)
                if not is_our_managed_junction(manjuu_dir, MIGRATED_CACHE_DIR):
                    raise RuntimeError("新创建的目录联接归属核验失败。")
            except Exception:
                if get_reparse_info(manjuu_dir)["is_reparse"]:
                    try:
                        os.rmdir(manjuu_dir)
                    except OSError:
                        pass
                if not get_reparse_info(manjuu_dir)["exists"] and old_backup.exists():
                    os.rename(old_backup, manjuu_dir)
                migration_state["phase"] = "junction_failed_source_restored"
                _write_cache_migration_state(migration_state)
                raise
            migration_state["phase"] = "junction_created"
            _write_cache_migration_state(migration_state)
            migration_state["phase"] = "cleanup_started"
            _write_cache_migration_state(migration_state)
            removed_cnt, cleanup_warnings = safe_remove_manifest_matched(old_backup, manifest)
            migration_state["phase"] = "completed"
            migration_state["cleanup_removed"] = removed_cnt
            migration_state["cleanup_warnings"] = cleanup_warnings
            migration_state["old_backup_remaining"] = old_backup.exists()
            _write_cache_migration_state(migration_state)
            for warning in cleanup_warnings:
                print(f"[Cache Migrate][警告] {warning}")
            if old_backup.exists():
                print(
                    f"[Cache Migrate][警告] 旧目录中仍有无法安全删除或复制后新增/变化的内容，"
                    f"已完整保留在: {old_backup}"
                )
            print(
                f"[Cache Migrate] 已迁移完成：保留并复制 {copied_cnt} 个常规文件，"
                f"清理旧 .spcb {skipped_spcb} 个，按验证清单删除旧文件 {removed_cnt} 个，"
                f"已创建联接 {manjuu_dir} -> {MIGRATED_CACHE_DIR}"
            )
        else:
            atomic_write_json(
                CACHE_MIGRATION_MANIFEST_FILE,
                {
                    "source": str(manjuu_dir),
                    "target": str(MIGRATED_CACHE_DIR),
                    "created_at": migration_state["started_at"],
                    "files": [],
                },
            )
            _remove_own_staging_dir(staging)
            MIGRATED_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            migration_state["phase"] = "target_created"
            _write_cache_migration_state(migration_state)
            create_ntfs_junction(manjuu_dir, MIGRATED_CACHE_DIR)
            migration_state["phase"] = "completed"
            _write_cache_migration_state(migration_state)
            print(f"[Cache Migrate] 已创建目录联接: {manjuu_dir} -> {MIGRATED_CACHE_DIR}")
    cmd_cache_status(temp_root_override)


def cmd_cache_restore(temp_root_override: str | None = None) -> None:
    manjuu_dir, _ = resolve_temp_manjuu_dir(temp_root_override)
    with operation_lock():
        running = find_running_game_processes()
        if running:
            raise SystemExit(f"检测到游戏正在运行 ({running[0]})，请先退出游戏再还原缓存位置。")

        info = get_reparse_info(manjuu_dir)
        if not info["exists"]:
            manjuu_dir.mkdir(parents=True, exist_ok=True)
            print(f"[Cache Restore] 原路径不存在，已新建普通目录: {manjuu_dir}")
            cmd_cache_status(temp_root_override)
            return
        if not info["is_reparse"]:
            print(f"[Cache Restore] {manjuu_dir} 当前已是普通目录，无需解除联接。")
            cmd_cache_status(temp_root_override)
            return
        if not is_our_managed_junction(manjuu_dir, MIGRATED_CACHE_DIR):
            raise SystemExit(
                f"安全中止：{manjuu_dir} 是外部重解析点/联接 (-> {info['target']})，并非本工具创建，拒绝解除。"
            )

        staging = manjuu_dir.parent / f".manjuu.azuropt_restore_{os.getpid()}_{time.time_ns()}"
        staging.mkdir(parents=True, exist_ok=True)
        copied_cnt = 0
        try:
            if MIGRATED_CACHE_DIR.exists() and not get_reparse_info(MIGRATED_CACHE_DIR)["is_reparse"]:
                copied_cnt, _ = copy_tree_verified(
                    MIGRATED_CACHE_DIR, staging, skip_spcb=True, check_conflicts=False
                )
            os.rmdir(manjuu_dir)
            try:
                os.rename(staging, manjuu_dir)
            except Exception:
                create_ntfs_junction(manjuu_dir, MIGRATED_CACHE_DIR)
                raise
        except Exception:
            if staging.exists():
                try:
                    safe_remove_regular_tree(staging)
                except OSError:
                    pass
            raise
        print(
            f"[Cache Restore] 已解除目录联接并恢复普通目录: {manjuu_dir}"
            f"（已迁回 {copied_cnt} 个非 .spcb 常规文件，迁移目录旧 .spcb 保留未删）。"
        )
    cmd_cache_status(temp_root_override)


def cmd_locate() -> None:
    print(f"[Locate] 当前生效游戏目录: {GAME_ROOT} ({GAME_ROOT_SOURCE})")
    print(f"[Locate] 缓存迁移目标目录: {MIGRATED_CACHE_DIR}")
    reg_hits = discover_game_roots_from_registry()
    print(f"[Locate] 注册表发现总数  : {len(reg_hits)}")
    for p, src in reg_hits:
        print(f"  - {p}  [{src}]")


def _run_perf_monitor_subcommand(sub_args: list[str]) -> None:
    pm_script = MOD_DIR / "perf_monitor.py"
    if not pm_script.is_file():
        print(f"[提示] 未找到性能监控脚本: {pm_script}")
        return
    # Place --game-dir after the subcommand so argparse subparsers cannot overwrite it with None.
    cmd = [sys.executable, str(pm_script), *sub_args, "--game-dir", str(GAME_ROOT)]
    subprocess.run(cmd, check=False)


def _brief_status_line() -> str:
    try:
        loaded = load_and_verify_backup()
        if loaded is None:
            return "原版 / 尚未创建备份"
        meta, orig_boot, orig_ggm = loaded
        state, _ = safe_load_json(STATE_FILE)
        cls = classify_live_files(meta, orig_boot, orig_ggm, GAME_ROOT / BOOT_CONFIG_REL, GAME_ROOT / GGM_REL, state)
        ov = cls["overall"]
        if ov == "stock":
            return "原版 / 未启用"
        if ov.startswith("profile:"):
            return f"已启用 ({ov.split(':', 1)[1]})"
        return ov
    except Exception as exc:
        return f"状态异常 ({exc})"


def cmd_menu() -> None:
    while True:
        status_brief = _brief_status_line()
        print("\n" + "=" * 68)
        print("  AzurOptMod 工具箱 — 《蓝色星原：旅谣》本地引擎优化与硬件诊断")
        print("=" * 68)
        print(f"  游戏目录 : {GAME_ROOT} ({GAME_ROOT_SOURCE})")
        print(f"  当前状态 : {status_brief}")
        print("-" * 68)
        print("  [1] 开启 / 更新优化 Mod（平衡档 — 默认推荐，Mimalloc 无锁）")
        print("  [2] 切换优化档位（性能档 / 平衡档 / 质量档）")
        print("  [3] 一键卸载并还原原版（SHA-256 无损还原）")
        print("  [4] 检验 Player.log 优化生效情况 (verify)")
        print("  [5] C盘着色器缓存治理（查看 / 迁移出C盘 / 仅清理 / 还原）")
        print("  [6] 性能监控采集（CPU / 内存 / GPU / 后台抢核进程）")
        print("  [7] 生成硬件性能 A/B 对比报告与曲线图")
        print("  [8] 查看详细状态 / 客户端更新后重建基线 (--refresh-backup)")
        print("  [9] 手动切换游戏目录")
        print("  [0] 退出")
        print("-" * 68)
        try:
            choice = input("请选择操作 [0-9]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return

        try:
            if choice == "0":
                return
            elif choice == "1":
                cmd_apply("balanced", refresh_backup=False)
            elif choice == "2":
                print("\n可选预设：")
                print("  [1] performance - 性能档（极速低耗：无锁 Mimalloc + Job 8/BG 4 + 轻量流送，最低 CPU 与 P99）")
                print("  [2] balanced    - 平衡档（默认推荐：无锁 Mimalloc + Job 8/BG 4 + 8 GiB 高清流送与地形柔化）")
                print("  [3] quality     - 质量档（16 GB 显存高配：无锁 Mimalloc + 10 GiB 预算 + 128 MB 上传 + 极致视距）")
                sub_c = input("请输入预设编号 [1-3，留空返回]: ").strip()
                mapping = {"1": "performance", "2": "balanced", "3": "quality"}
                if sub_c in mapping:
                    cmd_apply(mapping[sub_c], refresh_backup=False)
            elif choice == "3":
                cmd_restore(force=False)
            elif choice == "4":
                cmd_verify(None)
            elif choice == "5":
                print("\n着色器缓存治理（%TEMP%\\manjuu\\AzurPromilia\\ShaderProgramCodeCache）：")
                print("  [1] 查看当前缓存占用与联接状态")
                print("  [2] 清理并迁移出 C 盘（NTFS 目录联接至游戏盘）")
                print("  [3] 仅清理堆积的 .spcb 文件（保留现有联接）")
                print("  [4] 解除联接并还原回 C 盘原位置")
                sub_c = input("请输入编号 [1-4，留空返回]: ").strip()
                if sub_c == "1":
                    cmd_cache_status(None)
                elif sub_c == "2":
                    cmd_cache_migrate(clean_existing_junction=True, keep_spcb=False, temp_root_override=None)
                elif sub_c == "3":
                    cmd_cache_clean(None)
                elif sub_c == "4":
                    cmd_cache_restore(None)
            elif choice == "6":
                print("\n[提示] 监控启动后，请照常从官方启动器点「开始游戏」，退出游戏后自动汇总。")
                _run_perf_monitor_subcommand(["record"])
            elif choice == "7":
                _run_perf_monitor_subcommand(["compare"])
            elif choice == "8":
                cmd_status()
                ans = input("\n如游戏已更新并需归档旧备份重建基线，请输入 R（直接回车返回）: ").strip().lower()
                if ans == "r":
                    prof = input("重建基线后要应用的预设 [默认 balanced]: ").strip() or "balanced"
                    cmd_apply(prof, refresh_backup=True)
            elif choice == "9":
                raw_dir = input("\n请粘贴或拖入新的游戏目录（AzurPromilia 或 AzurPromilia_Game）: ").strip()
                if raw_dir:
                    new_root, new_src = resolve_game_root(explicit_dir=raw_dir, allow_interactive=False)
                    configure_game_root(new_root, new_src)
                    print(f"[GameDir] 已切换游戏目录至: {GAME_ROOT}")
            else:
                print("无效选项，请输入 0-9。")
        except SystemExit as exc:
            if exc.code not in (None, 0):
                print(f"\n{exc.code}")
        except Exception as exc:
            print(f"\n[错误] {exc}")

        try:
            input("\n按回车键返回主菜单...")
        except (EOFError, KeyboardInterrupt):
            print()
            return


def main() -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--game-dir",
        default=argparse.SUPPRESS,
        help="显式指定游戏根目录（不指定则自动检查本地目录与 Windows 注册表）",
    )

    parser = argparse.ArgumentParser(description="Azur Promilia 本地性能优化 Mod 工具", parents=[common])
    sub = parser.add_subparsers(dest="cmd", required=False)
    p_apply = sub.add_parser("apply", parents=[common], help="备份原版并应用优化预设")
    p_apply.add_argument("--profile", default="balanced", choices=list(PROFILES.keys()))
    p_apply.add_argument("--refresh-backup", action="store_true", help="游戏更新后归档旧备份并用新版原版文件重建基线")
    p_restore = sub.add_parser("restore", parents=[common], help="无损还原原版文件")
    p_restore.add_argument("--force", action="store_true", help="强制用备份覆盖未知版本的现场文件")
    sub.add_parser("status", parents=[common], help="查看当前生效参数")
    sub.add_parser("locate", parents=[common], help="检测并打印自动定位到的游戏目录")
    sub.add_parser("menu", parents=[common], help="启动交互式中文工具箱菜单")
    p_verify = sub.add_parser("verify", parents=[common], help="分析最新 Player.log 核验优化是否生效")
    p_verify.add_argument("--log-file", default=None, help="指定自定义 Player.log 路径")
    p_cs = sub.add_parser("cache-status", parents=[common], help="查看着色器缓存占用与联接状态")
    p_cs.add_argument("--temp-root", default=None, help="显式指定临时目录根路径（默认自动解析 %TEMP%）")
    p_cc = sub.add_parser("cache-clean", parents=[common], help="清理堆积的 .spcb 着色器缓存文件（保留联接）")
    p_cc.add_argument("--temp-root", default=None, help="显式指定临时目录根路径")
    p_cm = sub.add_parser("cache-migrate", parents=[common], help="通过 NTFS 联接将着色器缓存迁移至游戏目录")
    p_cm.add_argument("--temp-root", default=None, help="显式指定临时目录根路径")
    p_cm.add_argument("--clean", action="store_true", help="若联接已存在，仍顺带清理现有 .spcb 文件")
    p_cm.add_argument("--keep-spcb", action="store_true", help="首次迁移时保留原有 .spcb 文件一并迁移")
    p_cr = sub.add_parser("cache-restore", parents=[common], help="解除 NTFS 联接并恢复默认临时缓存目录")
    p_cr.add_argument("--temp-root", default=None, help="显式指定临时目录根路径")
    args = parser.parse_args()
    cmd = args.cmd or "menu"

    game_root, source = resolve_game_root(
        explicit_dir=getattr(args, "game_dir", None),
        allow_interactive=(cmd == "menu"),
    )
    configure_game_root(game_root, source)
    if cmd not in ("menu", "locate", "status"):
        print(f"[GameDir] 已定位游戏目录: {GAME_ROOT} ({GAME_ROOT_SOURCE})")

    if cmd == "menu":
        cmd_menu()
    elif cmd == "locate":
        cmd_locate()
    elif cmd == "apply":
        cmd_apply(args.profile, refresh_backup=args.refresh_backup)
    elif cmd == "restore":
        cmd_restore(force=args.force)
    elif cmd == "status":
        cmd_status()
    elif cmd == "verify":
        rc = cmd_verify(pathlib.Path(args.log_file) if args.log_file else None)
        raise SystemExit(rc)
    elif cmd == "cache-status":
        cmd_cache_status(temp_root_override=args.temp_root)
    elif cmd == "cache-clean":
        cmd_cache_clean(temp_root_override=args.temp_root)
    elif cmd == "cache-migrate":
        cmd_cache_migrate(
            clean_existing_junction=args.clean,
            keep_spcb=args.keep_spcb,
            temp_root_override=args.temp_root,
        )
    elif cmd == "cache-restore":
        cmd_cache_restore(temp_root_override=args.temp_root)


if __name__ == "__main__":
    main()

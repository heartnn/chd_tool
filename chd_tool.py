import os
import sys
import subprocess
import ctypes
import uuid
import re
from pathlib import Path

# 通过 Win32 API 设置控制台 UTF-8，避免调用外部 chcp 子进程
if os.name == "nt":
    try:
        ctypes.windll.kernel32.SetConsoleCP(65001)
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    except Exception:
        pass

CD_SYNC_HEADER = b"\x00\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\x00"
SUPPORTED_EXTS = {".chd", ".iso", ".cue", ".bin", ".img", ".gdi"}


def get_chdman_path():
    """获取 chdman.exe 路径，支持 PyInstaller 单文件模式"""
    if hasattr(sys, "_MEIPASS"):
        chdman = os.path.join(sys._MEIPASS, "chdman.exe")
    else:
        chdman = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chdman.exe")

    if not os.path.exists(chdman):
        chdman = os.path.join(os.getcwd(), "chdman.exe")

    return chdman


def get_unicode_args():
    """通过 Windows API 获取原始 Unicode 参数，彻底解决拖放中文乱码"""
    GetCommandLineW = ctypes.windll.kernel32.GetCommandLineW
    GetCommandLineW.restype = ctypes.c_wchar_p
    CommandLineToArgvW = ctypes.windll.shell32.CommandLineToArgvW
    CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    argc = ctypes.c_int(0)
    argv = CommandLineToArgvW(GetCommandLineW(), ctypes.byref(argc))
    return [argv[i] for i in range(1, argc.value)]


def read_text_file(file_path):
    """尝试多种常见编码读取文本文件内容"""
    for enc in ["utf-8", "utf-8-sig", "gbk", "shift-jis", "big5", "cp1252"]:
        try:
            with open(file_path, "r", encoding=enc) as f:
                return f.read()
        except Exception:
            continue
    return None


def prompt_user_format(display_name, reason):
    """无法明确区分 PS1/SS/DC(CD) 或 PS2(DVD) 时让用户确认"""
    print(f"\n[需确认格式] 文件: {display_name}")
    print(f"检测说明: {reason}")
    print("请选择压缩方式:")
    print("  [1] CD 模式 (createcd) - 适用于 PS1 / 世嘉土星(SS) / Dreamcast(DC)")
    print("  [2] DVD 模式 (createdvd + Zstd) - 适用于 PS2 单层数据盘 (MODE1 / 2048)")
    while True:
        choice = input("请输入选项 (1 或 2): ").strip()
        if choice == "1":
            return "cd"
        if choice == "2":
            return "dvd"
        print("输入无效，请仅输入 1 或 2。")


def identify_cue_format(cue_path, display_name):
    """优先通过 CUE 文本中的 MODE1/2048 与 MODE2/2352 特征判定格式"""
    content = read_text_file(cue_path)
    if not content:
        return prompt_user_format(display_name, "无法读取 CUE 文本内容，无法自动区分 MODE1/2048 与 MODE2/2352。")

    modes = [m.upper() for m in re.findall(r"\b(MODE\d+/\d+)\b", content, re.IGNORECASE)]
    has_audio = bool(re.search(r"\bAUDIO\b", content, re.IGNORECASE))
    track_count = len(re.findall(r"^\s*TRACK\s+\d+", content, re.IGNORECASE | re.MULTILINE))

    if any(m.startswith("MODE2") or "/2352" in m or "/2448" in m for m in modes) or has_audio or track_count > 1:
        return "cd"

    if modes and all(m == "MODE1/2048" for m in modes) and not has_audio and track_count <= 1:
        return "dvd"

    return prompt_user_format(
        display_name,
        f"CUE 轨道特征不明确 (检测到模式: {', '.join(modes) if modes else '无'}, 音轨数: {track_count})。"
    )


def detect_sega_disc_type(file_path):
    """
    检查镜像中是否包含世嘉土星 (SS) 或 Dreamcast (DC) 盘头特征:
    返回 "ss"、"dc" 或 None
    """
    try:
        with open(file_path, "rb") as f:
            header_chunk = f.read(64 * 1024)
            if b"SEGA SEGASATURN" in header_chunk:
                return "ss"
            if b"SEGA SEGAKATANA" in header_chunk or b"SEGA ENTERPRISES" in header_chunk:
                return "dc"
    except Exception:
        pass
    return None


def identify_iso_format(iso_path, display_name):
    """识别 SS / DC (归为 CD) 或基于 MODE1/2048 与 MODE2/2352 判定 PS2/PS1"""
    try:
        sega_type = detect_sega_disc_type(iso_path)
        if sega_type == "ss":
            print(f">>> 识别为世嘉土星 (SS) 光盘特征，按 CD 模式处理: {display_name}")
            return "cd"
        if sega_type == "dc":
            print(f">>> 识别为 Dreamcast (DC) 光盘特征，按 CD 模式处理: {display_name}")
            return "cd"

        size = iso_path.stat().st_size
        if size == 0:
            return prompt_user_format(display_name, "镜像文件为空 (0 字节)。")

        with open(iso_path, "rb") as f:
            head = f.read(16)
            has_cd_sync = head.startswith(CD_SYNC_HEADER)

            f.seek(0x8000)
            pvd_2048 = f.read(6)
            has_iso_2048 = len(pvd_2048) == 6 and pvd_2048[0] == 1 and pvd_2048[1:6] == b"CD001"

            f.seek(0x9300)
            raw_sec16 = f.read(18)
            has_raw_2352 = (
                len(raw_sec16) == 18
                and raw_sec16[0:12] == CD_SYNC_HEADER
                and raw_sec16[16] == 1
                and raw_sec16[17:18] == b"C"
            )
            if has_raw_2352:
                f.seek(0x9311)
                has_raw_2352 = f.read(4) == b"D001"

        if has_cd_sync or has_raw_2352 or (size % 2352 == 0 and not has_iso_2048):
            return "cd"

        if has_iso_2048 and size % 2048 == 0:
            return "dvd"

        return prompt_user_format(
            display_name,
            f"未能从扇区结构明确识别为 MODE1/2048 或 MODE2/2352 (2048对齐: {size % 2048 == 0}, 2352对齐: {size % 2352 == 0})。"
        )
    except Exception as e:
        return prompt_user_format(display_name, f"读取镜像扇区失败 ({e})，请手动确认。")


def identify_format(file_path, display_name):
    """统一入口：识别 SS/DC/CDI/GDI/CUE/ISO 格式，无法明确时交由用户确认"""
    ext = file_path.suffix.lower()
    if ext == ".cdi":
        print(f"--- 跳过: chdman 不支持 .cdi: {display_name}")
        return "cd"
    if ext == ".gdi":
        print(f">>> 识别为 Dreamcast (.gdi) 镜像描述，按 CD 模式处理: {display_name}")
        return "cd"
    if ext == ".cue":
        return identify_cue_format(file_path, display_name)
    if ext == ".iso":
        return identify_iso_format(file_path, display_name)

    sega_type = detect_sega_disc_type(file_path)
    if sega_type in ("ss", "dc"):
        label = "世嘉土星 (SS)" if sega_type == "ss" else "Dreamcast (DC)"
        print(f">>> 识别为 {label} 光盘特征，按 CD 模式处理: {display_name}")
        return "cd"

    return prompt_user_format(display_name, f"扩展名 {ext} 未能自动归类为 CD 或 DVD，请确认压缩模式。")


def detect_chd_is_dvd(chdman_exe, chd_filename):
    """精准检测 CHD 内部是 DVD(PS2) 还是 CD(PS1/SS/DC)，兼容旧版 chdman 压制的 PS2 CHD"""
    res = subprocess.run(
        [chdman_exe, "info", "-i", chd_filename],
        capture_output=True, text=True, encoding="utf-8", errors="ignore"
    )
    info_text = res.stdout + "\n" + res.stderr

    if re.search(r"Tag:\s*'DVD\s*'", info_text, re.IGNORECASE):
        return True

    if re.search(r"TYPE:MODE1\b", info_text, re.IGNORECASE) and not re.search(r"TRACK:2\b", info_text, re.IGNORECASE):
        return True

    unit_match = re.search(r"Unit size:\s*([\d,]+)", info_text, re.IGNORECASE)
    if unit_match:
        unit_size = int(unit_match.group(1).replace(",", ""))
        if unit_size == 2048:
            return True
        if unit_size in (2352, 2448):
            return False

    return False


def prepare_linked_text_file(file_path, temp_input, temp_stem, pattern):
    """处理 CUE / GDI 内部引用的轨道文件（兼容带引号与无引号写法），临时映射为英文名并重写临时清单"""
    content = read_text_file(file_path)
    if not content:
        os.rename(file_path, temp_input)
        return [], None

    linked_files = []
    new_content = content
    seen_targets = {}

    for match in pattern.finditer(content):
        raw_ref = match.group(1).strip()
        if not raw_ref or not os.path.exists(raw_ref):
            continue
        if raw_ref not in seen_targets:
            idx = len(seen_targets)
            ref_ext = Path(raw_ref).suffix
            t_ref_name = f"{temp_stem}_{idx}{ref_ext}"
            os.rename(raw_ref, t_ref_name)
            linked_files.append((raw_ref, t_ref_name))
            seen_targets[raw_ref] = t_ref_name
        else:
            t_ref_name = seen_targets[raw_ref]

        start, end = match.span(1)
        full_matched = content[match.start():match.end()]
        rel_start = start - match.start()
        rel_end = end - match.start()
        replaced_segment = full_matched[:rel_start] + t_ref_name + full_matched[rel_end:]
        new_content = new_content.replace(full_matched, replaced_segment, 1)

    with open(temp_input, "w", encoding="utf-8") as f:
        f.write(new_content)

    return linked_files, content


def prepare_multitrack_bin(bin_name, temp_input, temp_stem):
    """
    当单拖 .bin 且同目录存在同前缀多轨文件（如 xxx (Track 01).bin、xxx (Track 02).bin）时，
    一并将同组 .bin 临时映射为英文名，避免特殊字符/中文影响读取。
    """
    os.rename(bin_name, temp_input)
    linked_files = []

    base_prefix = re.sub(r"[\s_\-\(]*(?:track|t)[\s_\-\(]*\d+[\s\)\.]*$", "", Path(bin_name).stem, flags=re.IGNORECASE).strip()
    if len(base_prefix) >= 2:
        for entry in os.listdir("."):
            if entry == temp_input or entry == bin_name:
                continue
            ep = Path(entry)
            if ep.is_file() and ep.suffix.lower() == ".bin":
                if ep.stem.lower().startswith(base_prefix.lower()):
                    idx = len(linked_files)
                    t_name = f"{temp_stem}_ext_{idx}{ep.suffix}"
                    os.rename(entry, t_name)
                    linked_files.append((entry, t_name))

    return linked_files


def process_file(file_path, chdman_exe):
    p = Path(file_path).absolute()
    if not p.exists():
        return

    folder = p.parent
    original_cwd = os.getcwd()
    os.chdir(folder)

    ext = p.suffix.lower()
    temp_stem = "t_" + uuid.uuid4().hex[:6]
    temp_input = temp_stem + ext
    temp_output = temp_stem + ".chd"

    linked_files = []
    original_text_content = None

    try:
        # --- 步骤 1: 准备输入文件 ---
        if ext == ".cue":
            # 兼容 FILE "name.bin" BINARY 与 FILE name.bin BINARY 两种写法
            cue_file_pattern = re.compile(
                r'FILE\s+(?:"([^"]+)"|(\S+?))(?=\s+(?:BINARY|MOTOROLA|AIFF|WAVE|MP3)\b|\r|\n|$)',
                re.IGNORECASE,
            )
            content = read_text_file(p.name)
            if not content:
                os.rename(p.name, temp_input)
            else:
                new_content = content
                seen_targets = {}
                for match in cue_file_pattern.finditer(content):
                    raw_ref = (match.group(1) or match.group(2) or "").strip()
                    if not raw_ref or not os.path.exists(raw_ref):
                        continue
                    if raw_ref not in seen_targets:
                        idx = len(seen_targets)
                        ref_ext = Path(raw_ref).suffix
                        t_ref_name = f"{temp_stem}_{idx}{ref_ext}"
                        os.rename(raw_ref, t_ref_name)
                        linked_files.append((raw_ref, t_ref_name))
                        seen_targets[raw_ref] = t_ref_name
                    else:
                        t_ref_name = seen_targets[raw_ref]

                    full_matched = match.group(0)
                    # 保留双引号（若原路径带引号）
                    if match.group(1) is not None:
                        replaced_segment = re.sub(r'"[^"]+"', f'"{t_ref_name}"', full_matched, count=1)
                    else:
                        replaced_segment = re.sub(r'\S+$', t_ref_name, full_matched, count=1)
                    new_content = new_content.replace(full_matched, replaced_segment, 1)

                with open(temp_input, "w", encoding="utf-8") as f:
                    f.write(new_content)
                original_text_content = content

        elif ext == ".gdi":
            linked_files, original_text_content = prepare_linked_text_file(
                p.name, temp_input, temp_stem, re.compile(r'^\s*\d+\s+\d+\s+\S+\s+\d+\s+"?([^"\r\n]+)"?', re.MULTILINE)
            )
        elif ext == ".bin":
            linked_files = prepare_multitrack_bin(p.name, temp_input, temp_stem)
        else:
            os.rename(p.name, temp_input)

        # --- 步骤 2: 执行 CHDMAN 操作 ---

        # === 逻辑 A: 解压缩 (CHD 还原为 ISO 或 CUE+BIN) ===
        if ext == ".chd":
            is_dvd = detect_chd_is_dvd(chdman_exe, temp_input)

            if is_dvd:
                real_out = p.stem + ".iso"
                if Path(real_out).exists():
                    print(f"--- 跳过: {real_out} 已存在")
                else:
                    temp_extract_out = temp_stem + ".iso"
                    print(f">>> 智能识别 [DVD/PS2 - 2048模式], 正在还原 ISO: {p.name}")
                    res = subprocess.run([chdman_exe, "extractdvd", "-i", temp_input, "-o", temp_extract_out])
                    if res.returncode == 0 and os.path.exists(temp_extract_out):
                        os.rename(temp_extract_out, real_out)
            else:
                real_out_cue = p.stem + ".cue"
                real_out_iso = p.stem + ".iso"
                if Path(real_out_cue).exists() or Path(real_out_iso).exists():
                    print(f"--- 跳过: {p.stem} 目标文件已存在")
                else:
                    temp_extract_cue = temp_stem + ".cue"
                    print(f">>> 智能识别 [CD/PS1/SS/DC], 正在还原 CUE+BIN: {p.name}")
                    res = subprocess.run([chdman_exe, "extractcd", "-i", temp_input, "-o", temp_extract_cue])

                    if res.returncode != 0:
                        print(">>> [CD] 提取失败，自动切换为 [DVD] 模式重试...")
                        if os.path.exists(temp_extract_cue):
                            os.remove(temp_extract_cue)
                        temp_extract_iso = temp_stem + ".iso"
                        res_dvd = subprocess.run([chdman_exe, "extractdvd", "-i", temp_input, "-o", temp_extract_iso])
                        if res_dvd.returncode == 0 and os.path.exists(temp_extract_iso):
                            os.rename(temp_extract_iso, real_out_iso)
                    elif os.path.exists(temp_extract_cue):
                        temp_bin = temp_stem + ".bin"
                        real_bin = p.stem + ".bin"

                        if os.path.exists(temp_bin):
                            os.rename(temp_bin, real_bin)

                        try:
                            with open(temp_extract_cue, "r", encoding="utf-8", errors="ignore") as f:
                                cue_text = f.read()
                            cue_text = cue_text.replace(f'"{temp_bin}"', f'"{real_bin}"')
                            with open(temp_extract_cue, "w", encoding="utf-8") as f:
                                f.write(cue_text)
                        except Exception:
                            pass

                        os.rename(temp_extract_cue, real_out_cue)

        # === 逻辑 B: 压缩 (镜像 转为 CHD) ===
        elif ext in SUPPORTED_EXTS - {".chd"}:
            real_out = p.stem + ".chd"
            if not Path(real_out).exists():
                fmt = identify_format(Path(temp_input), p.name)
                if fmt == "dvd":
                    print(f">>> 按 [DVD/PS2 - MODE1/2048] 压缩，正在使用 Zstd: {p.name}")
                    cmd = [chdman_exe, "createdvd", "-hs", "2048", "-c", "zstd,zlib,huff,flac", "-i", temp_input, "-o", temp_output]
                else:
                    print(f">>> 按 [CD/PS1/SS/DC] 默认算法压缩: {p.name}")
                    cmd = [chdman_exe, "createcd", "-c", "cdlz,cdzl,cdfl", "-i", temp_input, "-o", temp_output]

                res = subprocess.run(cmd)
                if res.returncode == 0 and os.path.exists(temp_output):
                    os.rename(temp_output, real_out)
            else:
                print(f"--- 跳过: {real_out} 已存在")

    except Exception as e:
        print(f"处理 {p.name} 时出错: {e}")
    finally:
        # --- 步骤 3: 还原现场 ---
        if ext in (".cue", ".gdi") and original_text_content is not None:
            if os.path.exists(temp_input):
                os.remove(temp_input)
        elif os.path.exists(temp_input):
            os.rename(temp_input, p.name)

        for old_b, new_b in linked_files:
            if os.path.exists(new_b):
                os.rename(new_b, old_b)

        os.chdir(original_cwd)


def main():
    chdman_exe = get_chdman_path()
    if not chdman_exe or not os.path.exists(chdman_exe):
        print(f"致命错误: 无法定位 chdman.exe\n程序路径: {sys.executable}")
        try:
            input("按回车键退出...")
        except EOFError:
            pass
        return

    args = get_unicode_args()

    if not args:
        print("未检测到拖放文件，开始递归扫描当前目录...")
        for root, _, files in os.walk("."):
            for f in files:
                if Path(f).suffix.lower() in SUPPORTED_EXTS:
                    process_file(Path(root) / f, chdman_exe)
    else:
        for arg in args:
            p = Path(arg)
            if p.is_file():
                process_file(p, chdman_exe)
            elif p.is_dir():
                for f in p.rglob("*"):
                    if f.suffix.lower() in SUPPORTED_EXTS:
                        process_file(f, chdman_exe)

    print("\n[所有任务处理完成]")
    try:
        input("按回车键退出...")
    except EOFError:
        pass


if __name__ == "__main__":
    main()
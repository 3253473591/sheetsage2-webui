"""显卡后端识别：CUDA / ROCm（HIP）/ CPU。

为什么要单独一个模块：同一份代码要在 **N 卡（CUDA）** 和 **A 卡（ROCm）** 上跑，而两者的
区别几乎只体现在"这个 torch 是哪种构建"上——ROCm 构建把 HIP 映射到 `torch.cuda.*`
命名空间，所以调用代码不用改，**需要区分的只有文案、诊断信息和少数数值细节**：

- 横幅写「NVIDIA CUDA」还是「AMD ROCm」；
- 诊断包 / 日志里记 `hip` 版本（出问题时省半小时排查）；
- **bf16 探测**：RDNA2 一类卡没有 bf16 指令，硬用 bf16 会直接报错，要落 fp16。

对外只用两个函数：:func:`detect_backend` 和 :func:`bf16_supported`。两者都接受可选的
`torch_module`（测试里塞假对象），**不在这里 import torch**——启动预检不该因为缺 torch 就崩。
"""

from __future__ import annotations

import importlib
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

#: 后端的三种取值 + `unknown`（读不到 torch）。
BACKEND_CUDA = "cuda"
BACKEND_ROCM = "rocm"
BACKEND_CPU = "cpu"
BACKEND_UNKNOWN = "unknown"


def _torch(torch_module: Any | None) -> Any | None:
    """拿到 torch（或测试塞进来的假对象）；拿不到就返回 None。"""
    if torch_module is not None:
        return torch_module
    try:
        return importlib.import_module("torch")
    except Exception:                                   # noqa: BLE001 - 预检/诊断不该崩
        return None


def detect_backend(torch_module: Any | None = None) -> dict[str, Any]:
    """当前进程用的是哪种显卡后端。

    返回 ``{"kind", "name", "hip", "cuda"}``：

    - ``kind``：``cuda``（NVIDIA）/ ``rocm``（AMD）/ ``cpu``（没有可用显卡）/ ``unknown``（读不到 torch）
    - ``name``：显卡名（没有就是 None）
    - ``hip`` / ``cuda``：torch 编译时的版本号（另一个是 None）——诊断包直接打这两个

    判据只有一条：**`torch.version.hip` 有值就是 ROCm**（AMD 的构建一定带它，NVIDIA 的构建一定没有）。
    """
    torch = _torch(torch_module)
    if torch is None:
        return {"kind": BACKEND_UNKNOWN, "name": None, "hip": None, "cuda": None}
    try:
        available = bool(torch.cuda.is_available())
    except Exception:                                   # noqa: BLE001 - 驱动坏了也只是"没显卡"
        available = False
    version = getattr(torch, "version", None)
    hip = getattr(version, "hip", None)
    cuda = getattr(version, "cuda", None)
    if not available:
        return {"kind": BACKEND_CPU, "name": None, "hip": hip, "cuda": cuda}
    try:
        name = torch.cuda.get_device_name(0)
    except Exception:                                   # noqa: BLE001
        name = None
    return {
        "kind": BACKEND_ROCM if hip else BACKEND_CUDA,
        "name": name,
        "hip": hip,
        "cuda": cuda,
    }


def backend_label(kind: str) -> str:
    """给用户看的名字：`cuda` → `NVIDIA CUDA`，`rocm` → `AMD ROCm`。"""
    return {
        BACKEND_CUDA: "NVIDIA CUDA",
        BACKEND_ROCM: "AMD ROCm",
        BACKEND_CPU: "CPU",
        BACKEND_UNKNOWN: "未知",
    }.get(kind, kind)


def bf16_supported(torch_module: Any | None = None) -> bool:
    """这台机器/这个后端能不能用 bf16 算。

    - CPU：False（慢且精度可疑，`engine.py` 本来就走 fp32）
    - CUDA：torch 从 2.x 起有 `torch.cuda.is_bf16_supported()`（看算力 ≥ 8.0）
    - ROCm：同名字符串由 AMD 构建提供，但**RDNA2（gfx1030）等卡返回 False**
    - 任何异常一律按 False 处理——宁可用 fp16 慢一点，也别在加载模型时炸
    """
    torch = _torch(torch_module)
    if torch is None:
        return False
    try:
        if not torch.cuda.is_available():
            return False
        probe = getattr(torch.cuda, "is_bf16_supported", None)
        if probe is None:                               # 老 torch：保守认为不支持
            return False
        return bool(probe())
    except Exception:                                   # noqa: BLE001
        return False


def effective_dtype(requested: str, *, device: str,
                    torch_module: Any | None = None) -> str:
    """把"用户想要的精度"换成本机真能跑的精度。

    - CPU → `fp32`
    - 只有 bf16 不被支持时才降级到 `fp16`（**不是 fp32**：显存还是省一半，精度也够）
    - 其余原样返回（`fp32` / `fp16` 用户明确要求的都尊重）
    """
    if not str(device).startswith("cuda"):
        return "fp32"
    if requested == "bf16" and not bf16_supported(torch_module):
        return "fp16"
    return requested


def resolve_device(requested: str | None, torch_module: Any | None = None) -> str:
    """把「设备」参数换成本机真能用的设备：`auto` / `cuda*` 没卡时落到 `cpu`。

    以前歌词识别写死 `cuda:0`：没检测到显卡的机器上，扒谱会自动走 CPU，歌词识别却在
    `from_pretrained(device_map="cuda:0")` 里直接抛 `No CUDA GPUs are available`——
    用户看到的就是「CPU 跑歌词识别会崩」。这里统一兜住。
    """
    text = str(requested or "auto").strip().lower()
    if text.startswith("cpu"):
        return "cpu"
    torch = _torch(torch_module)
    try:
        available = bool(torch is not None and torch.cuda.is_available())
    except Exception:                                   # noqa: BLE001
        available = False
    if not available:
        return "cpu"
    if text in ("auto", "cuda", "gpu", ""):
        return "cuda:0"
    return text


# ---------------------------------------------------------------- 没卡诊断
#: torch 的 CUDA 大版本 -> 需要的最低 NVIDIA 驱动大版本（Windows/Linux 同口径）。
#: CUDA 13.x 起底线是 R580；12.x 是 R525（次版本兼容）。
MIN_DRIVER_FOR_CUDA = {13: 580, 12: 525, 11: 450}

#: torch 的 CUDA 大版本 -> 官方 wheel 编进去的最低算力。cu128（torch 2.10）编到 sm_70，
#: cu130 编到 sm_75——Maxwell/Pascal（9/10 系，sm_50~sm_61）在两者里都用不了，16/20 系起才行。
#: 只用来在**没卡可用**时解释原因；有卡时以 `torch.cuda.get_arch_list()` 为准。
MIN_ARCH_FOR_CUDA = {13: (7, 5), 12: (7, 0)}

GPU_OK = "ok"
GPU_NO_NVIDIA = "no_nvidia"            # nvidia-smi 不存在/读不到：没 N 卡或没装驱动
GPU_DRIVER_TOO_OLD = "driver_too_old"  # 卡没问题，驱动低于 torch 要求
GPU_ARCH_UNSUPPORTED = "arch_unsupported"  # 卡太老，这版 torch 没编它的算力
GPU_CPU_TORCH = "cpu_torch"            # 装成了 CPU 版 torch（没有 CUDA）
GPU_UNKNOWN = "unknown"                # 驱动、卡都对得上，但 torch 还是说没卡


def query_nvidia_smi(runner: Callable[..., Any] | None = None) -> list[dict[str, Any]]:
    """用 `nvidia-smi` 读显卡名 / 驱动版本 / 算力。读不到就返回空列表（不抛异常）。

    不依赖 torch：torch 认不出卡时，正是要靠它说清楚「卡在不在、驱动几版」。
    """
    run = runner or subprocess.run
    flags = {"creationflags": 0x08000000} if sys.platform == "win32" else {}  # CREATE_NO_WINDOW
    try:
        result = run(["nvidia-smi", "--query-gpu=name,driver_version,compute_cap",
                      "--format=csv,noheader"], capture_output=True, text=True,
                     timeout=8, check=False, **flags)
    except Exception:                                   # noqa: BLE001 - 没装驱动/找不到命令
        return []
    if getattr(result, "returncode", 1) != 0:
        return []
    gpus: list[dict[str, Any]] = []
    for line in str(getattr(result, "stdout", "") or "").splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2 or not parts[0]:
            continue
        cap = None
        if len(parts) > 2:
            match = re.match(r"^(\d+)\.(\d+)$", parts[2])
            cap = (int(match.group(1)), int(match.group(2))) if match else None
        gpus.append({"name": parts[0], "driver": parts[1], "compute_cap": cap})
    return gpus


def _major(version: str | None) -> int | None:
    match = re.match(r"^\s*(\d+)", str(version or ""))
    return int(match.group(1)) if match else None


def diagnose_gpu(*, cuda_available: bool, torch_cuda: str | None,
                 hip: str | None = None,
                 gpus: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """**为什么**没用上显卡，给一句能照做的话。纯函数（安装器在没有 torch 的解释器里也能调）。

    返回 ``{"reason", "title", "detail", "gpu", "driver", "need_driver"}``。
    """
    info: dict[str, Any] = {"reason": GPU_OK, "title": "", "detail": "",
                            "gpu": None, "driver": None, "need_driver": None}
    if cuda_available:
        return info
    if hip:                                             # A 卡环境：nvidia-smi 不适用
        info.update(reason=GPU_UNKNOWN, title="ROCm 环境没检测到 A 卡",
                    detail="按 docs/ROCm试用说明.md 检查显卡型号和 AMD 驱动版本")
        return info
    gpus = gpus or []
    if not gpus:
        info.update(reason=GPU_NO_NVIDIA, title="没检测到 NVIDIA 显卡",
                    detail="没有 N 卡（或没装 N 卡驱动）就只能用 CPU 跑；有 N 卡请先装官方驱动")
        return info
    gpu = gpus[0]
    info.update(gpu=gpu["name"], driver=gpu["driver"])
    cuda_major = _major(torch_cuda)
    if cuda_major is None:
        info.update(reason=GPU_CPU_TORCH, title=f"检测到 {gpu['name']}，但装的是 CPU 版 torch",
                    detail="重跑一次 01_install.bat 修复环境（它会装带 CUDA 的 torch）")
        return info
    need = MIN_DRIVER_FOR_CUDA.get(cuda_major)
    info["need_driver"] = need
    driver_major = _major(gpu["driver"])
    if need is not None and driver_major is not None and driver_major < need:
        info.update(
            reason=GPU_DRIVER_TOO_OLD,
            title=f"检测到 {gpu['name']}，但显卡驱动 {gpu['driver']} 太旧",
            detail=(f"本包的 torch 基于 CUDA {torch_cuda}，要求 NVIDIA 驱动 ≥ {need}。"
                    f"到 NVIDIA 官网或 GeForce Experience / NVIDIA App 升级驱动后重启服务即可"),
        )
        return info
    min_arch = MIN_ARCH_FOR_CUDA.get(cuda_major)
    cap = gpu.get("compute_cap")
    if min_arch is not None and cap is not None and tuple(cap) < min_arch:
        info.update(
            reason=GPU_ARCH_UNSUPPORTED,
            title=f"{gpu['name']}（算力 {cap[0]}.{cap[1]}）太老，这版 torch 不支持",
            detail=(f"CUDA {torch_cuda} 版 torch 只支持 16/20 系及更新的卡"
                    f"（算力 ≥ {min_arch[0]}.{min_arch[1]}），只能用 CPU 跑"),
        )
        return info
    info.update(reason=GPU_UNKNOWN, title=f"检测到 {gpu['name']}，但 torch 用不上它",
                detail=(f"驱动 {gpu['driver']} 版本够用；试试重启电脑，或重跑 01_install.bat "
                        f"修复环境，仍不行就把诊断包发出来"))
    return info


def gpu_diagnosis(torch_module: Any | None = None,
                  smi_runner: Callable[..., Any] | None = None) -> dict[str, Any]:
    """当前进程的显卡诊断（`detect_backend` + `nvidia-smi`）。有卡时不跑 nvidia-smi。"""
    backend = detect_backend(torch_module)
    available = backend["kind"] in (BACKEND_CUDA, BACKEND_ROCM)
    gpus = [] if available or backend["hip"] else query_nvidia_smi(smi_runner)
    return diagnose_gpu(cuda_available=available, torch_cuda=backend["cuda"],
                        hip=backend["hip"], gpus=gpus)


# ---------------------------------------------------------------- 双环境
#: 每个后端用它自己的 venv 目录（包里塞不下两份 torch，见 docs/ROCm加速调研.md §1）。
VENV_DIRS = {BACKEND_CUDA: ".venv", BACKEND_ROCM: ".venv-rocm"}

#: 安装器把"这台机器用哪个后端"写在这里，启动器照着挑解释器。
BACKEND_MARKER = ".env-backend"


def read_backend_marker(root: Path | str) -> str | None:
    """读 `.env-backend`（安装器写的）；内容不是已知后端就返回 None。"""
    try:
        text = (Path(root) / BACKEND_MARKER).read_text(encoding="utf-8").strip().lower()
    except OSError:
        return None
    return text if text in (BACKEND_CUDA, BACKEND_ROCM) else None


def write_backend_marker(root: Path | str, backend: str) -> None:
    if backend not in (BACKEND_CUDA, BACKEND_ROCM):
        raise ValueError(f"未知后端 {backend}")
    (Path(root) / BACKEND_MARKER).write_text(backend + "\n", encoding="utf-8")


def venv_python(root: Path | str, backend: str | None = None) -> Path:
    """启动器该用哪个解释器：按 `.env-backend` 挑；对应环境下没装好就退回 `.venv`。

    ROCm 环境不存在时**不要**硬指向它（那会让一个装好 CUDA 的机器直接起不来）。
    """
    root = Path(root)
    chosen = backend or read_backend_marker(root) or BACKEND_CUDA
    candidate = root / VENV_DIRS.get(chosen, VENV_DIRS[BACKEND_CUDA]) / "Scripts" / "python.exe"
    if candidate.is_file():
        return candidate
    return root / VENV_DIRS[BACKEND_CUDA] / "Scripts" / "python.exe"

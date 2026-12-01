r"""`engine` 里不依赖模型加载的逻辑（显存预算的参数拼装）。

    .\.venv\Scripts\python.exe -m pytest tests -q
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from sheetsage2_webui.engine import (  # noqa: E402
    EngineConfig,
    engine_load_kwargs,
    weights_dtype_choice,
)


def test_without_a_budget_it_only_carries_the_usual_flags():
    kwargs = engine_load_kwargs(EngineConfig())
    assert kwargs == {"trust_remote_code": True}
    assert "device_map" not in kwargs


def test_flags_are_passed_through():
    kwargs = engine_load_kwargs(EngineConfig(local_files_only=True, cache_dir="D:/cache"))
    assert kwargs["local_files_only"] is True
    assert kwargs["cache_dir"] == "D:/cache"


def test_weights_dtype_is_the_only_vram_lever_for_the_engine():
    """**扒谱阶段没有 offload 这条路**：SheetSage2 的 from_pretrained 只接受单个设备
    （`device_map="auto"` 会被它强转成 `cuda`，多设备直接 ValueError），所以省显存只能靠
    把权重精度降到 bf16。这条测试锁住"我们不去给 device_map"。
    """
    assert "device_map" not in engine_load_kwargs(EngineConfig())

    assert "device_map" not in engine_load_kwargs(EngineConfig(weights_dtype="bf16"))
    assert weights_dtype_choice(EngineConfig(weights_dtype="bf16")) == "bf16"
    assert weights_dtype_choice(EngineConfig()) == "bf16"          # 默认 bf16：提速且省近半显存
    assert weights_dtype_choice(EngineConfig(weights_dtype="fp32")) == "fp32"


def test_engine_provider_recovers_gpu_after_single_song_cpu_fallback(monkeypatch):
    """3050 4G 上某首歌 OOM 退回 CPU 后，下一首歌应尝试重回 GPU，不能整批卡在 CPU。"""
    from types import SimpleNamespace
    from sheetsage2_webui.webui import runner_models

    created = []

    class FakeEngine:
        def __init__(self, config):
            self.config = config
            self.device = "cuda"
            self.effective_dtype = "bf16"
            created.append(self)

        def load(self):
            return self

    monkeypatch.setattr(runner_models, "SheetSage2Engine", FakeEngine)
    provider = runner_models.EngineProvider(EngineConfig(device="auto", weights_dtype="bf16"))
    first = provider.get()
    assert first is created[0]
    first.device = "cpu"  # 模拟单曲 OOM 退回 CPU
    second = provider.get()
    assert second is created[1]
    assert len(created) == 2
    with pytest.raises(ValueError):
        weights_dtype_choice(EngineConfig(weights_dtype="int8"))

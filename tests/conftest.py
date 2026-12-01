"""测试夹具：确定性语料生成。

语料生成器（``scripts/gen_corpus.py``）是**子进程**调用的：这样才能真正验证
「同 seed → 逐字节一致」与「断网守卫已启用」，而不是在测试进程里复用同一份
内存状态。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Callable

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GEN_SCRIPT = PROJECT_ROOT / "scripts" / "gen_corpus.py"

DEFAULT_SEED = 20260101


@pytest.fixture(scope="session")
def run_generator() -> Callable[..., tuple[Path, dict]]:
    """返回 ``run(out_root, seed=..., extra_args=...) -> (out_root, manifest)``。"""

    def _run(
        out_root: Path,
        *,
        seed: int = DEFAULT_SEED,
        extra_args: list[str] | None = None,
    ) -> tuple[Path, dict]:
        cmd = [
            sys.executable,
            str(GEN_SCRIPT),
            "--out-root",
            str(out_root),
            "--seed",
            str(seed),
            "--offline",
        ]
        if extra_args:
            cmd.extend(extra_args)
        proc = subprocess.run(cmd, cwd=PROJECT_ROOT, capture_output=True, text=True)
        assert proc.returncode == 0, (
            f"语料生成器退出码 {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
        manifest_path = out_root / "tests" / "samples" / "语料_噪声清单.json"
        assert manifest_path.exists(), f"噪声清单未生成：{manifest_path}"
        return out_root, json.loads(manifest_path.read_text(encoding="utf-8"))

    return _run


@pytest.fixture(scope="session")
def generated_corpus(tmp_path_factory, run_generator) -> tuple[Path, dict]:
    """生成一份语料供本会话内多个测试共用（session 级，只跑一次）。"""

    out_root = tmp_path_factory.mktemp("corpus")
    return run_generator(out_root)

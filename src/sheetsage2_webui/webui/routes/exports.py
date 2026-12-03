"""下载与导出路由：单个产物、整包 zip、Synthesizer V 工程（SVP）。

缓存都带**产物版本戳**（`artifacts_rev`）：重跑过就一定重算，不会把上一版发出去（G3）。
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from ..batch_export import (KINDS, BatchExportError, ensure_midi, ensure_svp,
                            export_batch, load_export_prefs, normalize_parts,
                            parse_scale_overrides, save_export_prefs)
from ..job_files import is_internal, safe_name
from ..job_models import Job
from ...svp import (SVP_VERSION, SvpUnavailable, available_parts, load_project,
                    normalize_tempo_override, tempo_info)
from ._shared import ApiDeps, cleanup_dir, require_job


def build_router(deps: ApiDeps) -> APIRouter:
    router = APIRouter()
    manager = deps.manager

    @router.get("/jobs/{job_id}/files/{path:path}")
    async def download_file(job_id: str, path: str) -> FileResponse:
        job = require_job(deps, job_id)
        root = job.out_dir.resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise HTTPException(status_code=404, detail="没有这个产物")
        if is_internal(path):                      # job.json / .webui/ 是内部文件，不对外
            raise HTTPException(status_code=404, detail="没有这个产物")
        listed = manager.manifest_files(job)
        if listed is not None and path.replace("\\", "/") not in listed and not job.imported:
            # 清单之外的文件是别的版本留下的：能留在磁盘上，但不能当这一版发出去
            raise HTTPException(status_code=404, detail="这个产物不属于当前这一版结果")
        return FileResponse(target, filename=target.name,
                            headers={"X-Artifact-Rev": str(job.artifacts_rev)})

    @router.get("/jobs/{job_id}/download")
    async def download_bundle(
        job_id: str,
        kind: str = "zip",
        parts: str = "",
        tempo_mode: str = "",
        bpm_scale: float | None = None,
        manual_bpm: float | None = None,
    ) -> FileResponse:
        """下载：默认整包 zip；`kind=svp` 导 **Synthesizer V Studio 工程**。

        SVP 的内容由下载弹窗勾选（`?parts=vocal,instrumental,chords`），默认只有人声；
        可选速度覆盖参数 `tempo_mode`（`auto` / `segmented` / `constant`）、`bpm_scale`（`0.5` / `1` / `2`）、
        `manual_bpm`（`30–300`）。同一组勾选会缓存成一份文件，重复点不重新生成。
        """
        job = require_job(deps, job_id)
        if kind == "svp":
            return await svp_download(job, parts, tempo_mode=tempo_mode,
                                      bpm_scale=bpm_scale, manual_bpm=manual_bpm)
        if kind == "midi":
            return await midi_download(job, parts, tempo_mode=tempo_mode,
                                       bpm_scale=bpm_scale, manual_bpm=manual_bpm)
        try:
            bundle = await run_in_threadpool(manager.bundle, job)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        name = f"{job.name or 'sheetsage2'}-{job.id}.zip"
        return FileResponse(bundle, filename=name, media_type="application/zip",
                            headers={"X-Artifact-Rev": str(job.artifacts_rev)})

    @router.get("/jobs/{job_id}/exports")
    async def export_options(job_id: str) -> dict[str, Any]:
        """下载弹窗要显示的内容：哪几组能导、各多少个音、会占几轨，以及速度摘要。"""
        job = require_job(deps, job_id)
        try:
            project = await run_in_threadpool(load_project, job.out_dir)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="还没扒谱，没有工程可导") from exc
        rows = await run_in_threadpool(available_parts, job.out_dir, project)
        tempo = await run_in_threadpool(tempo_info, project)
        tempo["prefs"] = load_export_prefs(job)
        return {
            "name": job.name,
            "parts": rows,
            "defaults": [row["key"] for row in rows if row["default"]],
            "tempo": tempo,
            "svp": {
                "available": any(row["available"] for row in rows),
                "version": SVP_VERSION,
                "hint": "Synthesizer V Studio 工程：带变速与歌词，可直接打开",
            },
            "midi": {
                "available": any(row["available"] for row in rows),
                "hint": "小节线对齐的 MIDI：含真实拍号、弱起与速度表，适合 DAW / SynthV",
            },
        }

    async def svp_download(
        job: Job,
        parts: str,
        *,
        tempo_mode: str = "",
        bpm_scale: float | None = None,
        manual_bpm: float | None = None,
    ) -> FileResponse:
        try:
            wanted = normalize_parts(parts)
            explicit = bool(tempo_mode) or bpm_scale is not None or manual_bpm is not None
            if explicit:
                override = normalize_tempo_override(
                    tempo_mode=tempo_mode or "auto",
                    bpm_scale=1.0 if bpm_scale is None else bpm_scale,
                    manual_bpm=manual_bpm,
                )
            else:
                override = load_export_prefs(job)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            # 缓存键带产物版本戳（G3）：重跑过就一定重新生成，不会把上一版发出去。
            target, _stats = await run_in_threadpool(
                ensure_svp, job, wanted,
                tempo_mode=override["tempo_mode"],
                bpm_scale=override["bpm_scale"],
                manual_bpm=override["manual_bpm"],
            )
        except SvpUnavailable as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if explicit:
            save_export_prefs(
                job,
                tempo_mode=override["tempo_mode"],
                bpm_scale=override["bpm_scale"],
                manual_bpm=override["manual_bpm"],
            )
        name = f"{safe_name(job.name or 'sheetsage2')}.svp"
        return FileResponse(target, filename=name,
                            media_type="application/octet-stream",
                            headers={"X-Artifact-Rev": str(job.artifacts_rev)})

    async def midi_download(
        job: Job,
        parts: str,
        *,
        tempo_mode: str = "",
        bpm_scale: float | None = None,
        manual_bpm: float | None = None,
    ) -> FileResponse:
        try:
            wanted = normalize_parts(parts)
            explicit = bool(tempo_mode) or bpm_scale is not None or manual_bpm is not None
            if explicit:
                override = normalize_tempo_override(
                    tempo_mode=tempo_mode or "auto",
                    bpm_scale=1.0 if bpm_scale is None else bpm_scale,
                    manual_bpm=manual_bpm,
                )
            else:
                override = load_export_prefs(job)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            target, _stats = await run_in_threadpool(
                ensure_midi, job, wanted,
                tempo_mode=override["tempo_mode"],
                bpm_scale=override["bpm_scale"],
                manual_bpm=override["manual_bpm"],
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if explicit:
            save_export_prefs(
                job,
                tempo_mode=override["tempo_mode"],
                bpm_scale=override["bpm_scale"],
                manual_bpm=override["manual_bpm"],
            )
        name = f"{safe_name(job.name or 'sheetsage2')}.mid"
        return FileResponse(target, filename=name,
                            media_type="audio/midi",
                            headers={"X-Artifact-Rev": str(job.artifacts_rev)})

    def _parse_job_ids(ids: str) -> list[str]:
        chosen: list[str] = []
        for item in ids.split(","):
            job_id = item.strip()
            if job_id and job_id not in chosen:
                chosen.append(job_id)
        if not chosen:
            raise HTTPException(status_code=400, detail="ids 不能为空（逗号分隔多个工程 id）")
        return chosen

    def _preview_batch_jobs(jobs: list[Job]) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        available_count = constant_count = variable_count = halftime_count = customized_count = 0
        for job in jobs:
            try:
                project = load_project(job.out_dir)
                info = tempo_info(project)
                prefs = load_export_prefs(job)
                info["prefs"] = prefs
                available_count += 1
                if info["constant"]:
                    constant_count += 1
                else:
                    variable_count += 1
                if info.get("halftime_hint") is not None:
                    halftime_count += 1
                if (
                    prefs["tempo_mode"] != "auto"
                    or abs(float(prefs["bpm_scale"]) - 1.0) > 1e-6
                    or prefs["manual_bpm"] is not None
                ):
                    customized_count += 1
                items.append({"id": job.id, "name": job.name, "available": True, "tempo": info})
            except (FileNotFoundError, ValueError):
                items.append({"id": job.id, "name": job.name, "available": False, "tempo": None})
        return {
            "items": items,
            "summary": {
                "total": len(jobs),
                "available": available_count,
                "constant": constant_count,
                "variable": variable_count,
                "halftime_suspects": halftime_count,
                "customized": customized_count,
            },
        }

    @router.get("/exports/batch/preview")
    async def batch_export_preview(ids: str = "") -> dict[str, Any]:
        """批量打包弹窗的数据源：汇总每首的速度概况、疑似半速项与已保存的单首偏好。"""
        chosen = _parse_job_ids(ids)
        jobs = [job for job_id in chosen if (job := manager.get(job_id)) is not None]
        if not jobs:
            raise HTTPException(status_code=404, detail="没有找到指定的工程")
        return await run_in_threadpool(_preview_batch_jobs, jobs)

    @router.get("/exports/batch")
    async def batch_download(
        ids: str = "",
        kind: str = "svp",
        parts: str = "",
        tempo_mode: str = "auto",
        scale_ids: str = "",
    ) -> FileResponse:
        """**批量下载**：一次把多个工程打成一个 zip。

        `ids` 是逗号分隔的工程 id（顺序即包内顺序）。`kind=svp`（默认）每首一个
        `<歌名>.svp`；`kind=files` 把每首的产物按 `<歌名>/<相对路径>` 摊开。
        `tempo_mode` 支持 `auto`（默认）或 `segmented`（按段落规整）；
        `scale_ids` 支持单首临时倍率覆盖（形如 `id1:2,id2:0.5`）。
        包里总有一份 `_manifest.json` 记着"导出了哪些、跳过了哪些（为什么）"。

        单个工程导不出来（还没扒谱 / 没音符）**不算整批失败**，只进清单的 skipped；
        只有一首都导不出来才回 409。id 不存在回 404——"少了三首"必须当场知道。
        """
        chosen = _parse_job_ids(ids)
        if kind not in KINDS:
            raise HTTPException(status_code=400,
                                detail=f"未知的下载内容 {kind!r}；可选 {list(KINDS)}")
        try:
            wanted = normalize_parts(parts)
            overrides = parse_scale_overrides(scale_ids) if scale_ids else {}
            batch_mode = normalize_tempo_override(tempo_mode=tempo_mode or "auto")["tempo_mode"]
            if batch_mode == "constant":
                raise ValueError("批量导出不支持统一锁定单一 BPM，请在单首工程里设置")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        missing = [job_id for job_id in chosen if manager.get(job_id) is None]
        if missing:
            raise HTTPException(
                status_code=404,
                detail="没有这些工程：" + "、".join(missing[:5])
                + (f" 等 {len(missing)} 个" if len(missing) > 5 else ""))
        jobs = [manager.get(job_id) for job_id in chosen]

        try:
            target, manifest = await run_in_threadpool(
                export_batch, jobs, kind=kind, parts=wanted,
                tempo_mode=batch_mode, scale_overrides=overrides)
        except BatchExportError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SvpUnavailable as exc:                 # 没装 libresvip
            raise HTTPException(status_code=501, detail=str(exc)) from exc

        label = {"svp": "SVP", "midi": "MIDI"}.get(kind, "产物")
        name = f"批量-{label}-{time.strftime('%Y%m%d-%H%M')}.zip"
        return FileResponse(
            target, filename=name, media_type="application/zip",
            headers={"X-Batch-Exported": str(len(manifest["exported"])),
                     "X-Batch-Skipped": str(len(manifest["skipped"]))},
            background=BackgroundTask(cleanup_dir, target))

    return router

# -*- coding: utf-8 -*-
"""Local file dialogs and original-format asset export for the infinite canvas."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from studio.core.context import OUTPUT_DIR, ROOT_DIR, UPLOAD_DIR

router = APIRouter(prefix="/canvas", tags=["canvas"])

_ALLOWED_ROOTS = tuple(
    Path(p).resolve()
    for p in (ROOT_DIR, OUTPUT_DIR, UPLOAD_DIR)
    if p
)


class CanvasLocationRequest(BaseModel):
    mode: str = Field(default="file", pattern="^(file|folder)$")
    default_name: str = Field(default="", max_length=256)
    extension: str = Field(default="", max_length=32)


class CanvasExportFile(BaseModel):
    path: str = Field(default="", max_length=4096)
    name: str = Field(default="", max_length=256)


class CanvasExportRequest(BaseModel):
    files: list[CanvasExportFile] = Field(default_factory=list, max_length=200)
    destination: str = Field(default="", max_length=4096)
    destination_type: str = Field(default="", max_length=16)


def _resolve_allowed_file(raw_path: str) -> Path:
    text = str(raw_path or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="缺少文件路径")
    try:
        target = Path(text).expanduser().resolve()
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="文件路径无效") from exc

    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    if not any(target.is_relative_to(root) for root in _ALLOWED_ROOTS):
        raise HTTPException(status_code=403, detail="只能操作 Tela 目录内的文件")
    return target


def _safe_display_name(name: str, fallback: str) -> str:
    base = Path(str(name or fallback).strip()).name
    base = base.replace("\x00", "")
    return base or fallback


@router.post("/choose-export-location")
def choose_export_location(req: CanvasLocationRequest) -> dict[str, Any]:
    if os.name != "nt":
        raise HTTPException(status_code=501, detail="当前系统暂不支持原生保存对话框")

    extension = req.extension.strip().lower().lstrip(".") or "mp4"
    default_name = _safe_display_name(
        req.default_name,
        f"Tela素材_{time.strftime('%Y%m%d_%H%M%S')}",
    )
    if req.mode == "file" and not Path(default_name).suffix:
        default_name = f"{default_name}.{extension}"

    filter_text = f"{extension.upper()} 文件 (*.{extension})|*.{extension}|所有文件 (*.*)|*.*"
    script = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.WindowState = [System.Windows.Forms.FormWindowState]::Minimized
$dialog = $null
try {
  if ($env:TC_DIALOG_MODE -eq 'folder') {
    $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
    $dialog.Description = '选择素材导出文件夹'
    $dialog.ShowNewFolderButton = $true
    if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {
      [Console]::Out.Write($dialog.SelectedPath)
    }
  } else {
    $dialog = New-Object System.Windows.Forms.SaveFileDialog
    $dialog.Title = '选择素材保存位置'
    $dialog.Filter = $env:TC_EXPORT_FILTER
    $dialog.DefaultExt = $env:TC_EXPORT_EXT
    $dialog.FileName = $env:TC_EXPORT_NAME
    if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {
      [Console]::Out.Write($dialog.FileName)
    }
  }
} finally {
  $owner.Dispose()
  if ($dialog) { $dialog.Dispose() }
}
"""
    env = os.environ.copy()
    env.update({
        "TC_DIALOG_MODE": req.mode,
        "TC_EXPORT_NAME": default_name,
        "TC_EXPORT_EXT": extension,
        "TC_EXPORT_FILTER": filter_text,
    })
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-STA",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(status_code=500, detail=f"无法打开保存对话框：{exc}") from exc

    path = (result.stdout or "").strip()
    if result.returncode != 0 and not path:
        detail = (result.stderr or "").strip() or "保存对话框打开失败"
        raise HTTPException(status_code=500, detail=detail)
    return {"ok": True, "path": path, "canceled": not path, "mode": req.mode}


@router.post("/export-assets")
def export_canvas_assets(req: CanvasExportRequest) -> dict[str, Any]:
    if not req.files:
        raise HTTPException(status_code=400, detail="没有选择要导出的素材")

    entries: list[tuple[Path, str]] = []
    used_names: set[str] = set()
    for item in req.files:
        source = _resolve_allowed_file(item.path)
        name = _safe_display_name(item.name, source.name)
        stem, suffix = Path(name).stem, Path(name).suffix
        final_name = name
        index = 1
        while final_name.lower() in used_names:
            final_name = f"{stem}_{index}{suffix}"
            index += 1
        used_names.add(final_name.lower())
        entries.append((source, final_name))

    destination_text = req.destination.strip()
    if not destination_text:
        raise HTTPException(status_code=400, detail="未选择保存位置")
    try:
        destination = Path(destination_text).expanduser().resolve()
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="保存位置无效") from exc

    destination_type = req.destination_type.strip().lower()
    is_folder = (
        destination_type == "folder"
        or destination.is_dir()
        or len(entries) > 1
    )

    copied: list[str] = []
    try:
        if is_folder:
            if not destination.is_dir():
                raise HTTPException(status_code=400, detail="导出文件夹不存在")
            used_destination_names: set[str] = set()
            for source, name in entries:
                target = destination / name
                stem, suffix = target.stem, target.suffix
                index = 1
                while target.name.lower() in used_destination_names or target.exists():
                    target = destination / f"{stem}_{index}{suffix}"
                    index += 1
                used_destination_names.add(target.name.lower())
                shutil.copy2(source, target)
                copied.append(str(target))
        else:
            if len(entries) != 1:
                raise HTTPException(status_code=400, detail="多个素材请选择导出文件夹")
            source, name = entries[0]
            if destination.parent and not destination.parent.is_dir():
                raise HTTPException(status_code=400, detail="保存目录不存在")
            if not destination.suffix:
                destination = destination.with_suffix(Path(name).suffix)
            shutil.copy2(source, destination)
            copied.append(str(destination))
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"复制素材失败：{exc}") from exc

    return {
        "ok": True,
        "path": copied[0] if len(copied) == 1 else str(destination),
        "folder": str(destination) if is_folder else "",
        "files": copied,
        "count": len(copied),
    }

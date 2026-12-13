from __future__ import annotations

import os
import shutil
import webbrowser
from pathlib import Path
from tkinter import messagebox
from typing import Any

from engine.cache_env import app_root, task_base_name


class OutputActionRunner:
    """Output discovery, path actions, and per-media cache cleanup."""

    def __init__(self, host: Any) -> None:
        self.host = host
        self._review_handles: list[Any] = []
        self.ass_notes: list[str] = []

    def set_last_outputs(self, artifacts: dict[str, object]) -> None:
        self.host.last_outputs = {key: str(value) for key, value in artifacts.items() if value}
        self.host.workspace.update_outputs(self.host.last_outputs)
        output_dir = self.host.last_outputs.get("output_dir")
        if output_dir:
            self.host.append_log(f"\n📦 [输出结果] 已更新输出目录: {output_dir}\n")

    def open_output_dir(self) -> None:
        output_dir = self.host.last_outputs.get("output_dir")
        if not output_dir:
            self.refresh_existing_outputs()
            output_dir = self.host.last_outputs.get("output_dir")

        if not output_dir or not os.path.isdir(output_dir):
            messagebox.showwarning("提示", "暂时没有可打开的输出目录，请先完成一次处理。", parent=self.host)
            return

        try:
            if hasattr(os, "startfile"):
                os.startfile(output_dir)  # type: ignore[attr-defined]
            else:
                webbrowser.open(Path(output_dir).as_uri())
        except Exception as exc:
            messagebox.showerror("打开失败", f"无法打开输出目录：{exc}", parent=self.host)

    def copy_output_path(self, artifact_key: str) -> None:
        target_path = self.host.last_outputs.get(artifact_key)
        if not target_path:
            self.refresh_existing_outputs()
            target_path = self.host.last_outputs.get(artifact_key)

        if not target_path or not os.path.exists(target_path):
            labels = {"ass": "ASS", "srt": "SRT", "log": "日志"}
            label = labels.get(artifact_key, "输出文件")
            messagebox.showwarning("提示", f"暂时没有可复制的 {label} 输出路径。", parent=self.host)
            return

        self.host.clipboard_clear()
        self.host.clipboard_append(target_path)
        self.host.update()
        self.host.append_log(f"\n📋 [路径已复制] {target_path}\n")

    def open_subtitle_reviewer(self) -> None:
        self.refresh_existing_outputs()
        media_path = self.host.last_outputs.get("media") or str(self.host.media_path or "")
        source_path = self.host.last_outputs.get("source_srt", "")
        translated_path = self.host.last_outputs.get("translated_srt", "")
        final_path = self.host.last_outputs.get("srt", "")

        if not media_path or not Path(media_path).is_file():
            messagebox.showwarning("提示", "没有找到用于校对的原媒体文件。", parent=self.host)
            return
        if not source_path and final_path:
            source_path = final_path
        if translated_path == source_path:
            translated_path = ""
        if not source_path and not translated_path:
            messagebox.showwarning("提示", "没有找到可校对的 SRT 字幕。", parent=self.host)
            return

        try:
            from tools.subtitle_reviewer import start_review_server

            handle = start_review_server(
                Path(media_path).resolve(),
                Path(source_path).resolve() if source_path and Path(source_path).is_file() else None,
                Path(translated_path).resolve() if translated_path and Path(translated_path).is_file() else None,
            )
            self._review_handles = [item for item in self._review_handles if item.is_alive]
            self._review_handles.append(handle)
            self.host.append_log("\n🎧 [听轴校对] 已打开原媒体与字幕，无需先压制视频。\n")
        except Exception as exc:
            messagebox.showerror("校对器启动失败", f"无法打开听轴校对：{exc}", parent=self.host)

    def open_subtitle_revalidation(self) -> None:
        self.revalidate_existing_outputs(open_report=True)

    def revalidate_existing_outputs(self, *, open_report: bool = True) -> Any:
        """Scan current subtitle artifacts without touching final outputs."""
        self.refresh_existing_outputs()
        translated_path = self.host.last_outputs.get("translated_srt", "")
        final_path = self.host.last_outputs.get("srt", "")
        ass_path = self.host.last_outputs.get("ass", "")
        source_path = self.host.last_outputs.get("source_srt", "")
        input_path = translated_path or final_path or ass_path
        if not input_path or not Path(input_path).is_file():
            messagebox.showwarning(
                "提示",
                "没有找到可校验的字幕文件，请先完成打轴或打开已有输出。",
                parent=self.host,
            )
            return None
        if source_path and Path(source_path).resolve() == Path(input_path).resolve():
            source_path = ""

        media_path = self.host.last_outputs.get("media") or str(self.host.media_path or "")
        if media_path:
            review_dir = app_root() / "output" / task_base_name(media_path) / "review"
        else:
            review_dir = Path(input_path).resolve().parent / "review"
        try:
            from core.subtitle_revalidation import scan_task

            result = scan_task(
                input_path,
                source_path=source_path or None,
                output_dir=review_dir,
            )
            self.host.last_outputs["review_tsv"] = str(result.review_tsv)
            self.host.last_outputs["review_findings"] = str(result.findings_html)
            counts = {
                level: sum(1 for item in result.findings if item.severity == level)
                for level in ("P0", "P1", "P2", "P3")
            }
            self.host.append_log(
                "\n🔎 [二次校验] 只读扫描完成："
                f"{len(result.findings)} 条发现 "
                f"(P0 {counts['P0']} / P1 {counts['P1']} / P2 {counts['P2']} / P3 {counts['P3']})。\n"
                f"   -> 风险报告: {result.findings_html}\n"
                f"   -> 校对表: {result.review_tsv}\n"
                "   -> 原字幕、ASS、缓存与压制流程均未修改。\n"
            )
            if open_report:
                if hasattr(os, "startfile"):
                    os.startfile(str(result.findings_html))  # type: ignore[attr-defined]
                else:
                    webbrowser.open(result.findings_html.as_uri())
            return result
        except Exception as exc:
            messagebox.showerror("二次校验失败", f"无法生成字幕风险报告：{exc}", parent=self.host)
            return None

    def close_reviewers(self) -> None:
        for handle in self._review_handles:
            try:
                handle.close()
            except Exception:
                pass
        self._review_handles.clear()

    def apply_review_edits(self) -> None:
        """Apply the edited 校对表 and publish a 校对版 ASS the burn step can use."""
        from core.subtitle_revalidation import apply_review_edits

        self.refresh_existing_outputs()
        edits = self.host.last_outputs.get("review_tsv", "")
        if not edits or not Path(edits).is_file():
            edits = self._latest_review_table()
        if not edits or not Path(edits).is_file():
            messagebox.showwarning(
                "提示",
                "没有找到校对表。请先点“二次校验”生成，并在表格里填好 new_text 再回来。",
                parent=self.host,
            )
            return

        translated = self.host.last_outputs.get("translated_srt") or self.host.last_outputs.get("srt")
        ass_path = self.host.last_outputs.get("ass")
        source = self.host.last_outputs.get("source_srt")
        media = self.host.last_outputs.get("media") or str(self.host.media_path or "")
        if not media:
            messagebox.showwarning("提示", "请先导入并处理一个媒体文件。", parent=self.host)
            return
        output_root = app_root() / "output" / task_base_name(media)
        review_dir = output_root / "review"
        subtitles_dir = output_root / "subtitles"

        applied: list[str] = []
        total = 0
        published: Path | None = None
        try:
            for target, publish in ((translated, False), (ass_path, True)):
                if not target or not Path(target).is_file():
                    continue
                fmt = "ass" if Path(target).suffix.lower() == ".ass" else "srt"
                result = apply_review_edits(
                    target,
                    edits,
                    output_dir=review_dir,
                    source_path=source or None,
                    format_hint=fmt,
                    publish_dir=subtitles_dir if publish else None,
                )
                total += len(result.changes)
                applied.append(f"{Path(target).name}: {len(result.changes)} 处")
                if result.published_file is not None:
                    published = result.published_file
        except Exception as exc:
            messagebox.showerror("应用修订失败", f"无法生成校对版：{exc}", parent=self.host)
            return
        if total == 0:
            messagebox.showinfo(
                "没有可应用的修改",
                "校对表里还没有填 new_text。先在表格里写好要改的译文，再点一次。",
                parent=self.host,
            )
            return

        self.refresh_existing_outputs()
        detail = "\n".join(f"   -> {item}" for item in applied)
        self.host.append_log(
            f"\n🛠️ [应用修订] 共 {total} 处修改\n{detail}\n"
            + (f"   -> 压制将使用: {published.name}\n" if published else "")
        )
        messagebox.showinfo(
            "校对版已生成",
            f"共应用 {total} 处修改。\n\n{detail}\n\n"
            + (f"压制会自动使用：\n{published.name}" if published else "未找到 ASS，没有生成可压制的校对版。"),
            parent=self.host,
        )

    def _latest_review_table(self) -> str:
        media = self.host.last_outputs.get("media") or str(self.host.media_path or "")
        if not media:
            return ""
        review_dir = app_root() / "output" / task_base_name(media) / "review"
        if not review_dir.is_dir():
            return ""
        tables = [
            path
            for path in review_dir.iterdir()
            if path.is_file() and path.suffix.lower() == ".tsv" and "校对表" in path.stem
        ]
        if not tables:
            return ""
        tables.sort(key=lambda path: ("已编辑" in path.stem, path.stat().st_mtime), reverse=True)
        return str(tables[0])

    def refresh_existing_outputs(self) -> None:
        artifacts = self._find_existing_outputs()
        if artifacts:
            self.set_last_outputs(artifacts)
        elif hasattr(self.host, "workspace"):
            self.host.last_outputs = {}
            self.host.workspace.update_outputs({})

    def clear_cache(self) -> None:
        controller = getattr(self.host, "controller", None)
        task_running = bool(controller and getattr(controller, "is_running", False))
        burn_thread = getattr(self.host, "burn_thread", None)
        burn_running = bool(burn_thread and burn_thread.is_alive())
        if task_running or burn_running:
            messagebox.showwarning(
                "任务处理中",
                "当前任务仍在使用中间文件，请先取消或等待任务结束，再清理空间。",
                parent=self.host,
            )
            return

        if not self.host.media_path:
            messagebox.showwarning("提示", "请先导入或处理一个媒体文件，再清理当前任务缓存。", parent=self.host)
            return

        base_name = task_base_name(self.host.media_path)
        output_root = app_root() / "output" / base_name
        if not output_root.exists():
            messagebox.showinfo("清理空间", "当前媒体还没有生成 Next 输出目录，无需清理。", parent=self.host)
            return

        targets = [
            output_root / "audio",
            output_root / "htdemucs_ft",
            output_root / "separated",
        ]
        existing_targets = [path for path in targets if path.exists()]
        total_bytes = sum(self._path_size(path) for path in existing_targets)
        if not existing_targets or total_bytes <= 0:
            messagebox.showinfo(
                "清理空间",
                "没有检测到可清理的音频/分离中间缓存。SRT/ASS/成品视频会被保留。",
                parent=self.host,
            )
            return

        if not messagebox.askyesno(
            "确认清理",
            f"将清理当前媒体的中间缓存，保留字幕与成品文件。\n\n目录：{output_root}\n预计释放：{self._format_bytes(total_bytes)}\n\n是否继续？",
            parent=self.host,
        ):
            return

        removed = 0
        for path in existing_targets:
            try:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
                removed += 1
            except Exception as exc:
                self.host.append_log(f"⚠️ [缓存清理] 无法删除 {path}: {exc}\n")

        self.host.append_log(f"\n🧹 [缓存清理] 已清理 {removed} 个中间缓存目录，预计释放 {self._format_bytes(total_bytes)}。\n")
        self.refresh_existing_outputs()

    def _find_existing_outputs(self) -> dict[str, str]:
        from core.subtitle_revalidation import pick_burn_ass

        if not self.host.media_path:
            return {}

        base_name = task_base_name(self.host.media_path)
        output_root = app_root() / "output" / base_name
        subtitles_dir = output_root / "subtitles"
        log_dir = output_root / "logs"
        if not subtitles_dir.exists() and not log_dir.exists():
            return {}

        # Do not build a glob from the media stem here.  Windows filenames can
        # legally contain ``[`` and ``]`` (for example a downloaded video may
        # end in ``[source-id]``), but ``Path.glob`` treats those characters as
        # character-class syntax.  That made valid ASS/SRT outputs invisible to
        # the UI even though the files existed on disk.
        srt_candidates = (
            sorted(
                (
                    path
                    for path in subtitles_dir.iterdir()
                    if path.is_file() and path.name.startswith(base_name) and path.suffix.lower() == ".srt"
                ),
                key=self._output_priority,
                reverse=True,
            )
            if subtitles_dir.exists()
            else []
        )
        source_srt = subtitles_dir / f"{base_name}_极致打轴.srt"
        translated_candidates = [path for path in srt_candidates if path.resolve() != source_srt.resolve()]
        ass_files = (
            [
                path
                for path in subtitles_dir.iterdir()
                if path.is_file() and path.name.startswith(base_name) and path.suffix.lower() == ".ass"
            ]
            if subtitles_dir.exists()
            else []
        )
        # A 校对版 is only usable while the base subtitle it was derived from is
        # unchanged; pick_burn_ass drops the ones left over from an older render.
        best_ass, self.ass_notes = pick_burn_ass(ass_files, self._output_priority)
        ass_candidates = [best_ass] if best_ass else []
        log_candidates = (
            sorted(log_dir.glob("utasyncnext_error_*.txt"), key=lambda path: path.stat().st_mtime, reverse=True)
            if log_dir.exists()
            else []
        )
        performance_candidates = (
            sorted(log_dir.glob("utasyncnext_performance_*.txt"), key=lambda path: path.stat().st_mtime, reverse=True)
            if log_dir.exists()
            else []
        )
        burn_log_candidates = (
            sorted(log_dir.glob("utasyncnext_burn_error_*.txt"), key=lambda path: path.stat().st_mtime, reverse=True)
            if log_dir.exists()
            else []
        )
        video_candidates = sorted(
            (
                path
                for path in output_root.iterdir()
                if path.is_file()
                and path.name.startswith(base_name)
                and "硬字幕成品" in path.stem
                and path.suffix.lower() in {".mp4", ".mkv"}
            ),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        ) if output_root.exists() else []
        output_dir = output_root if video_candidates else subtitles_dir if subtitles_dir.exists() else log_dir
        artifacts: dict[str, str] = {
            "output_dir": str(output_dir.resolve()),
            "media": str(Path(self.host.media_path).resolve()),
        }
        if srt_candidates:
            artifacts["srt"] = str(srt_candidates[0].resolve())
        if source_srt.is_file():
            artifacts["source_srt"] = str(source_srt.resolve())
        if translated_candidates:
            artifacts["translated_srt"] = str(translated_candidates[0].resolve())
        if ass_candidates:
            artifacts["ass"] = str(ass_candidates[0].resolve())
        if log_candidates:
            artifacts["log"] = str(log_candidates[0].resolve())
        elif burn_log_candidates:
            artifacts["log"] = str(burn_log_candidates[0].resolve())
        elif performance_candidates:
            artifacts["log"] = str(performance_candidates[0].resolve())
        if video_candidates:
            artifacts["video"] = str(video_candidates[0].resolve())
        return artifacts

    def _output_priority(self, path: Path) -> tuple[int, float]:
        name = path.name
        score = 0
        if "双语字幕" in name or "纯中文字幕" in name:
            score += 20
        if "顶级特效" in name:
            score += 5
        return score, path.stat().st_mtime

    def _path_size(self, path: Path) -> int:
        if not path.exists():
            return 0
        if path.is_file():
            try:
                return path.stat().st_size
            except OSError:
                return 0
        total = 0
        for child in path.rglob("*"):
            try:
                if child.is_file():
                    total += child.stat().st_size
            except OSError:
                continue
        return total

    def _format_bytes(self, value: int) -> str:
        units = ["B", "KB", "MB", "GB", "TB"]
        size = float(value)
        for unit in units:
            if size < 1024 or unit == units[-1]:
                return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
            size /= 1024
        return f"{size:.1f} TB"

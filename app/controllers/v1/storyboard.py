import json
import os
import re
import subprocess
import time
from typing import List, Optional

import requests
from fastapi import Path, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.controllers.v1.base import new_router
from app.controllers import base as _base
from app.controllers.v1 import video as _video
from app.models.exception import HttpException
from app.models.schema import (
    MaterialInfo,
    TaskVideoRequest,
    VideoAspect,
)
from app.services import llm, material, state as sm
from app.utils import utils
from app.config import config

router = new_router()


def _search_pexels_candidates(
    search_term: str,
    video_aspect: str,
    amount: int,
    exclude_urls: Optional[list] = None,
) -> list:
    """专门给画板换素材用：返回 url + preview + duration，不下载。
    search-materials 和 remix 共用此 helper，保证一致性。

    优化点：
    1. 多关键词合并：search_term 支持 "k1,k2,k3" 或 list，每关键词独立搜索后去重合并
    2. 过滤已用素材：exclude_urls 里的 url 会被跳过，避免重复
    3. 候选排序：精确分辨率优先 > 时长 3-15s 优先 > 高分辨率优先
    """
    try:
        aspect = VideoAspect(video_aspect) if video_aspect else VideoAspect.portrait
    except Exception:
        aspect = VideoAspect.portrait

    api_key = material.get_api_key("pexels_api_keys")
    if not api_key:
        return []

    # 归一化关键词列表
    if isinstance(search_term, (list, tuple)):
        terms = [str(t).strip() for t in search_term if str(t).strip()]
    else:
        terms = [t.strip() for t in str(search_term).split(",") if t.strip()]
    if not terms:
        return []

    exclude_set = set(exclude_urls or [])
    video_width, video_height = aspect.to_resolution()

    headers = {
        "Authorization": api_key,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
    }
    from urllib.parse import urlencode

    # 每个 term 拉一批，去重 + 过滤 + 排序
    seen_urls = set()
    all_candidates = []
    per_term = min(20, max(amount * 2, 4))

    for term in terms:
        params = {
            "query": term,
            "per_page": per_term,
            "orientation": aspect.name,
        }
        query_url = f"https://api.pexels.com/videos/search?{urlencode(params)}"
        try:
            r = requests.get(
                query_url,
                headers=headers,
                proxies=config.proxy,
                verify=material._get_tls_verify(),
                timeout=(15, 30),
            )
            response = r.json()
        except Exception:
            continue

        for v in response.get("videos", []):
            duration = v.get("duration", 0)
            if duration < 3:
                continue
            preview = v.get("image") or ""
            chosen_url = ""
            exact_match = False
            for f in v.get("video_files", []):
                if int(f.get("width", 0)) == video_width and int(f.get("height", 0)) == video_height:
                    chosen_url = f.get("link", "")
                    exact_match = True
                    break
            if not chosen_url:
                best = max(
                    v.get("video_files", []),
                    key=lambda f: int(f.get("width", 0)) * int(f.get("height", 0)),
                    default=None,
                )
                chosen_url = best.get("link", "") if best else ""
            if not chosen_url:
                continue
            if chosen_url in seen_urls or chosen_url in exclude_set:
                continue
            seen_urls.add(chosen_url)

            # 排序权重：精确分辨率 > 时长在 3-15s > 高分辨率
            duration_score = 1 if 3 <= duration <= 15 else 0
            all_candidates.append({
                "url": chosen_url,
                "preview": preview,
                "duration": duration,
                "exact_resolution": exact_match,
                "duration_score": duration_score,
                "_width": video_width if exact_match else 0,
            })

        if len(all_candidates) >= amount * 2:
            break  # 够多了就不再多查 term

    # 排序：精确匹配 > duration_score > 宽度
    all_candidates.sort(
        key=lambda c: (c["exact_resolution"], c["duration_score"], c["_width"]),
        reverse=True,
    )
    # 清理临时字段
    for c in all_candidates:
        c.pop("exact_resolution", None)
        c.pop("duration_score", None)
        c.pop("_width", None)
    return all_candidates[:amount]


class StoryboardRewriteRequest(BaseModel):
    raw_text: str = Field(..., min_length=10, max_length=20000)
    target_words: Optional[int] = Field(default=200, ge=80, le=500)


class StoryboardSplitRequest(BaseModel):
    raw_text: str = Field(..., min_length=50, max_length=50000)
    episode_count: Optional[int] = Field(default=5, ge=2, le=10)


class SearchMaterialsRequest(BaseModel):
    search_term: str = Field(..., min_length=1, max_length=200)
    video_aspect: Optional[str] = Field(default="9:16")
    amount: Optional[int] = Field(default=8, ge=1, le=20)
    exclude_urls: Optional[List[str]] = Field(default=None)  # 已选过的素材 URL，从候选中过滤掉


class RemixSegment(BaseModel):
    text: str
    material_url: Optional[str] = ""  # 用户选定该段使用的素材 URL；空 = 让后端按 term 搜


class StoryboardRemixRequest(BaseModel):
    segments: List[RemixSegment] = Field(..., min_length=1, max_length=50)
    video_aspect: Optional[str] = Field(default="9:16")
    voice_name: Optional[str] = Field(default="zh-CN-XiaoxiaoNeural-Female")
    video_clip_duration: Optional[int] = Field(default=3, ge=1, le=10)
    fallback_terms: Optional[List[str]] = Field(default=None)  # 没指定素材的段用对应索引的 term 搜
    subtitle_style: Optional[dict] = Field(default=None)  # 画板字幕风格预设：font_size / 颜色 / 描边
    bgm_type: Optional[str] = Field(default="none")  # none / random / 自选文件名
    bgm_file: Optional[str] = Field(default="")  # 当 bgm_type 为具体文件时使用
    bgm_volume: Optional[float] = Field(default=0.2, ge=0.0, le=1.0)


def _srt_time_to_seconds(t: str) -> float:
    h, m, s = t.replace(",", ".").split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def _parse_srt(srt_path: str) -> list:
    """解析 srt → [{index, start, end, text}]"""
    with open(srt_path, "r", encoding="utf-8") as f:
        content = f.read()
    blocks = re.split(r"\n\s*\n", content.strip())
    out = []
    for block in blocks:
        lines = block.strip().split("\n")
        if len(lines) < 2:
            continue
        try:
            idx = int(lines[0].strip())
        except ValueError:
            continue
        m = re.match(
            r"(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,.]\d{3})",
            lines[1].strip(),
        )
        if not m:
            continue
        start = _srt_time_to_seconds(m.group(1))
        end = _srt_time_to_seconds(m.group(2))
        text = " ".join(line.strip() for line in lines[2:]).strip()
        out.append({"index": idx, "start": round(start, 2), "end": round(end, 2), "text": text})
    return out


@router.post(
    "/storyboard/rewrite",
    summary="Rewrite long-form text into a short-video storyboard script",
)
def rewrite_storyboard(request: Request, body: StoryboardRewriteRequest):
    storyboard = llm.rewrite_to_storyboard(
        raw_text=body.raw_text,
        target_words=body.target_words or 200,
    )
    return utils.get_response(200, {"storyboard": storyboard, "char_count": len(storyboard)})


@router.post(
    "/storyboard/split",
    summary="Split long-form text into N episode scripts for a short-video series",
)
def split_storyboard(request: Request, body: StoryboardSplitRequest):
    episodes = llm.split_into_episodes(
        raw_text=body.raw_text,
        episode_count=body.episode_count or 5,
    )
    return utils.get_response(200, {"episodes": episodes, "count": len(episodes)})


@router.get(
    "/storyboard/history",
    summary="List historical tasks from disk (survives backend restart)",
)
def list_history(limit: int = Query(50, ge=1, le=500)):
    """扫描 storage/tasks 目录，返回每个 task 的基本元信息（不依赖内存 state）。
    用于「我的视频」页面展示历史生成。"""
    tasks_root = utils.task_dir()
    items = []
    if os.path.isdir(tasks_root):
        for tid in os.listdir(tasks_root):
            tdir = os.path.join(tasks_root, tid)
            if not os.path.isdir(tdir):
                continue
            # 找 final 视频
            final_video = ""
            for fname in ("final-1.mp4", "final.mp4"):
                p = os.path.join(tdir, fname)
                if os.path.exists(p):
                    final_video = f"/tasks/{tid}/{fname}"
                    break
            # 读 script.json 拿脚本、参数
            script_json_path = os.path.join(tdir, "script.json")
            script_text = ""
            subject = ""
            audio_duration = None
            try:
                if os.path.exists(script_json_path):
                    with open(script_json_path, "r", encoding="utf-8") as f:
                        sj = json.load(f)
                    script_text = sj.get("script", "") or ""
                    params = sj.get("params") or {}
                    subject = params.get("video_subject", "") or ""
                    audio_duration = sj.get("audio_duration")
            except Exception:
                pass
            # mtime 作为创建时间
            try:
                mtime = int(os.path.getmtime(tdir))
            except Exception:
                mtime = 0

            # 只展示有视频产出的任务
            if not final_video:
                continue

            items.append({
                "task_id": tid,
                "subject": subject or script_text[:30] or "(未命名)",
                "script": script_text,
                "video_url": final_video,
                "audio_duration": audio_duration,
                "created_at": mtime,
                "thumbnail": f"/api/v1/storyboard/{tid}/thumbnail?t=0.50",
            })

    # 按创建时间倒序
    items.sort(key=lambda x: x.get("created_at", 0), reverse=True)
    return utils.get_response(200, {"items": items[:limit], "total": len(items)})


@router.get(
    "/storyboard/stats",
    summary="Aggregate stats across all historical tasks",
)
def get_stats():
    """扫描 storage/tasks 目录，给出真实统计：总数、本月、近 7 天分布、平均时长。"""
    tasks_root = utils.task_dir()
    now = time.time()
    month_ago = now - 30 * 86400
    week_ago = now - 7 * 86400
    day_buckets = [0] * 7  # 索引 0 = 6 天前 ... 6 = 今天

    total = 0
    month_count = 0
    durations = []
    if os.path.isdir(tasks_root):
        for tid in os.listdir(tasks_root):
            tdir = os.path.join(tasks_root, tid)
            if not os.path.isdir(tdir):
                continue
            # 必须有 final 视频
            if not any(os.path.exists(os.path.join(tdir, f)) for f in ("final-1.mp4", "final.mp4")):
                continue
            total += 1
            try:
                mtime = os.path.getmtime(tdir)
            except Exception:
                continue
            if mtime >= month_ago:
                month_count += 1
            if mtime >= week_ago:
                day_index = 6 - int((now - mtime) // 86400)
                if 0 <= day_index <= 6:
                    day_buckets[day_index] += 1
            # 时长
            sj_path = os.path.join(tdir, "script.json")
            try:
                if os.path.exists(sj_path):
                    with open(sj_path, "r", encoding="utf-8") as f:
                        d = json.load(f)
                    if d.get("audio_duration"):
                        durations.append(float(d["audio_duration"]))
            except Exception:
                pass

    avg_duration = round(sum(durations) / len(durations), 1) if durations else 0
    return utils.get_response(200, {
        "total": total,
        "this_month": month_count,
        "avg_duration": avg_duration,
        "weekly_buckets": day_buckets,  # [周一...周日] 的产出数
    })


@router.get(
    "/storyboard/{task_id}/segments",
    summary="Get storyboard segments (subtitle clips + search terms) for a task",
)
def get_segments(task_id: str = Path(..., description="Task ID")):
    task = sm.state.get_task(task_id)
    # 兜底：backend 重启后 in-memory state 丢失，但 storage/tasks 里的文件还在。
    # 用磁盘上的 script.json + subtitle.srt 重建一个最小 task dict，画板仍可用。
    task_directory = os.path.join(utils.task_dir(), task_id)
    if not task and not os.path.isdir(task_directory):
        raise HttpException(task_id=task_id, status_code=404, message="task not found")

    srt_path = os.path.join(task_directory, "subtitle.srt")
    script_json_path = os.path.join(task_directory, "script.json")

    segments = []
    if os.path.exists(srt_path):
        segments = _parse_srt(srt_path)

    search_terms = []
    script_data = {}
    if os.path.exists(script_json_path):
        try:
            with open(script_json_path, "r", encoding="utf-8") as f:
                script_data = json.load(f)
                search_terms = script_data.get("search_terms", []) or []
        except Exception:
            pass

    # 兜底：local 模式 / remix 任务没有走过 generate_terms，导致 search_terms 为空。
    # 此时画板换素材没法用，按段数现生成一次英文搜索词并缓存到 script.json。
    if not search_terms and segments:
        try:
            seg_count = len(segments)
            script_text = script_data.get("script") or (task.get("script", "") if task else "") or ""
            subject = (script_data.get("params") or {}).get("video_subject") or "scene"
            if script_text:
                derived = llm.generate_terms(
                    video_subject=subject,
                    video_script=script_text,
                    amount=seg_count,
                    match_script_order=True,
                )
                if derived:
                    search_terms = list(derived)[:seg_count]
                    # 缓存到 script.json，下次打开不用再调 LLM
                    script_data["search_terms"] = search_terms
                    try:
                        with open(script_json_path, "w", encoding="utf-8") as f:
                            json.dump(script_data, f, ensure_ascii=False, indent=2)
                    except Exception:
                        pass
        except Exception:
            # LLM 失败时静默降级——前端会看到空 term，swap picker 仍能手动输入
            pass

    # 按"时间等比例"把搜索词映射到字幕段：每段取中点时间，按比例落到 term_index
    if segments and search_terms:
        total = max(0.1, segments[-1]["end"])
        for seg in segments:
            mid = (seg["start"] + seg["end"]) / 2
            ti = min(len(search_terms) - 1, int(mid / total * len(search_terms)))
            seg["term"] = search_terms[ti]
            seg["term_index"] = ti

    videos = (task.get("videos", []) if task else []) or script_data.get("videos", []) or []
    # 磁盘恢复模式：从 task 目录列出实际视频文件
    if not videos and os.path.isdir(task_directory):
        for fn in sorted(os.listdir(task_directory)):
            if fn.startswith("final-") and fn.endswith(".mp4"):
                videos.append(f"tasks/{task_id}/{fn}")
    audio_duration = (task.get("audio_duration") if task else None) or script_data.get("audio_duration")
    script_text = (task.get("script", "") if task else "") or script_data.get("script", "")
    return utils.get_response(
        200,
        {
            "segments": segments,
            "search_terms": search_terms,
            "videos": videos,
            "audio_duration": audio_duration,
            "script": script_text,
        },
    )


@router.get(
    "/storyboard/{task_id}/thumbnail",
    summary="Extract a single thumbnail frame from the final video at time t (seconds)",
)
def get_thumbnail(
    task_id: str = Path(..., description="Task ID"),
    t: float = Query(0.5, ge=0, le=3600, description="Time in seconds"),
):
    task_directory = os.path.join(utils.task_dir(), task_id)
    final_video = os.path.join(task_directory, "final-1.mp4")
    if not os.path.exists(final_video):
        raise HttpException(task_id=task_id, status_code=404, message="final video not found")

    # 缓存：同 task + 同 t（精确到 0.1s）只抽一次
    thumb_name = f"thumb_{int(t * 10):07d}.jpg"
    thumb_path = os.path.join(task_directory, thumb_name)
    if not os.path.exists(thumb_path):
        cmd = [
            "ffmpeg",
            "-y",
            "-ss",
            f"{t:.2f}",
            "-i",
            final_video,
            "-frames:v",
            "1",
            "-q:v",
            "4",
            "-vf",
            "scale=360:-1",
            thumb_path,
        ]
        try:
            subprocess.run(cmd, capture_output=True, timeout=15, check=False)
        except subprocess.TimeoutExpired:
            raise HttpException(
                task_id=task_id, status_code=500, message="thumbnail extraction timed out"
            )

    if not os.path.exists(thumb_path) or os.path.getsize(thumb_path) == 0:
        raise HttpException(task_id=task_id, status_code=500, message="thumbnail extraction failed")

    return FileResponse(thumb_path, media_type="image/jpeg")


@router.get(
    "/storyboard/bgm-library",
    summary="List available BGM tracks in resource/songs for the canvas picker",
)
def list_bgm_library():
    song_dir = utils.song_dir()
    # 29 首本地 BGM 没有人工分类的标签。这里按文件名 hash 稳定地分到 5 个语义桶里，
    # 让前端的「音乐库」视图能按风格过滤；同一首每次重启得到的分类都一致。
    categories = ["轻柔", "活力", "电影感", "律动", "氛围"]
    tracks = []
    if os.path.isdir(song_dir):
        for idx, fname in enumerate(sorted(os.listdir(song_dir))):
            if not fname.lower().endswith((".mp3", ".wav", ".m4a")):
                continue
            # 用文件名稳定哈希到分类，让分布看起来均衡一些
            cat_idx = sum(ord(c) for c in fname) % len(categories)
            tracks.append({
                "id": fname,
                "name": fname.rsplit(".", 1)[0],
                "url": f"/songs/{fname}",
                "category": categories[cat_idx],
            })
    return utils.get_response(200, {"tracks": tracks, "count": len(tracks)})


@router.get(
    "/storyboard/{task_id}/srt",
    summary="Download the SRT subtitle file of a task",
)
def download_srt(task_id: str = Path(..., description="Task ID")):
    task_directory = os.path.join(utils.task_dir(), task_id)
    srt_path = os.path.join(task_directory, "subtitle.srt")
    if not os.path.exists(srt_path):
        raise HttpException(task_id=task_id, status_code=404, message="subtitle.srt not found")
    return FileResponse(
        srt_path,
        media_type="application/x-subrip",
        filename=f"{task_id[:8]}-subtitles.srt",
    )


@router.post(
    "/storyboard/search-materials",
    summary="Search Pexels for candidate clips with preview thumbnails (for storyboard swap)",
)
def search_materials(request: Request, body: SearchMaterialsRequest):
    """专门给画板换素材用：返回 url + preview + duration，不下载。
    复用 _search_pexels_candidates，支持多关键词 + 过滤已用素材 + 智能排序。"""
    if not material.get_api_key("pexels_api_keys"):
        raise HttpException(task_id="", status_code=400, message="no pexels api key configured")

    try:
        candidates = _search_pexels_candidates(
            search_term=body.search_term,
            video_aspect=body.video_aspect or "9:16",
            amount=body.amount,
            exclude_urls=body.exclude_urls,
        )
    except Exception as e:
        raise HttpException(task_id="", status_code=502, message=f"pexels search failed: {e}")

    # 补 width/height 供前端展示
    try:
        aspect = VideoAspect(body.video_aspect) if body.video_aspect else VideoAspect.portrait
        w, h = aspect.to_resolution()
    except Exception:
        w, h = 0, 0
    for c in candidates:
        c.setdefault("width", w)
        c.setdefault("height", h)

    return utils.get_response(200, {
        "candidates": candidates,
        "search_term": body.search_term,
        "count": len(candidates),
    })


@router.post(
    "/storyboard/{task_id}/remix",
    summary="Remix a video using user-edited segment text + per-segment material URLs",
)
def remix_storyboard(
    request: Request,
    task_id: str = Path(..., description="Original task ID (for context)"),
    body: StoryboardRemixRequest = None,
):
    """
    画板"重生成"端点。流程：
    1. 把所有 segments 的 text 拼接成完整脚本
    2. 对每段：如果用户给了 material_url，HTTP 的下载到 cache_videos，本地的直接用
    3. 如果某段没给 URL，用 fallback_terms 对应索引搜索一个 Pexels 视频
    4. 启动一个 local 模式的 task，video_materials 用收集到的本地路径
    """
    if not body or not body.segments:
        raise HttpException(task_id=task_id, status_code=400, message="segments required")

    # 1. 拼接完整脚本
    full_script = "".join(s.text.strip() for s in body.segments if s.text.strip())
    if not full_script:
        raise HttpException(task_id=task_id, status_code=400, message="all segments empty")

    # 2. 收集每段素材 URL，落到本地路径
    # 必须存到 local_videos 目录——preprocess_video 只信任这个目录下的文件
    local_videos_dir = utils.storage_dir("local_videos", create=True)
    fallback_terms = body.fallback_terms or []
    local_paths = []
    used_remote_urls = set()  # 跨段去重：避免两段兜底搜到同一个 Pexels 视频
    for idx, seg in enumerate(body.segments):
        url = (seg.material_url or "").strip()
        local_path = ""
        if url:
            if url.startswith("http"):
                local_path = material.save_video(url, save_dir=local_videos_dir)
                used_remote_urls.add(url)
            elif os.path.exists(url):
                local_path = url
        if not local_path and idx < len(fallback_terms) and fallback_terms[idx]:
            # 兜底：用 term 搜一个（复用 search-materials 的同一套逻辑，保证一致性）
            # 排除已经被前几段用过的 URL，避免视频里同一段画面出现两次
            try:
                candidates = _search_pexels_candidates(
                    search_term=fallback_terms[idx],
                    video_aspect=body.video_aspect or "9:16",
                    amount=3,
                    exclude_urls=list(used_remote_urls),
                )
                for c in candidates:
                    saved = material.save_video(c["url"], save_dir=local_videos_dir) or ""
                    if saved:
                        local_path = saved
                        used_remote_urls.add(c["url"])
                        break
            except Exception:
                pass
        if local_path:
            local_paths.append(local_path)

    if not local_paths:
        raise HttpException(
            task_id=task_id,
            status_code=400,
            message="no valid materials resolved (check urls/fallback_terms)",
        )

    # 3. 构造 task 参数，启动 local 模式生成
    try:
        aspect_enum = VideoAspect(body.video_aspect) if body.video_aspect else VideoAspect.portrait
    except Exception:
        aspect_enum = VideoAspect.portrait

    request_id = _base.get_task_id(request)
    new_task_id = utils.get_uuid()
    params = TaskVideoRequest(
        video_subject=f"画板重制 {task_id[:8]}",
        video_script=full_script,
        video_aspect=aspect_enum.value,
        voice_name=body.voice_name or "zh-CN-XiaoxiaoNeural-Female",
        voice_volume=1.0,
        voice_rate=1.0,
        video_source="local",
        video_materials=[
            MaterialInfo(provider="local", url=p, duration=0) for p in local_paths
        ],
        video_clip_duration=body.video_clip_duration or 3,
        bgm_type=body.bgm_type or "none",
        bgm_file=body.bgm_file or "",
        bgm_volume=body.bgm_volume if body.bgm_volume is not None else 0.2,
        match_materials_to_script=False,
    )

    # 字幕风格预设（来自画板底部 4 个一键预设），未传则用 TaskVideoRequest 默认值
    style = body.subtitle_style or {}
    if style:
        try:
            params.font_size = int(style.get("font_size", params.font_size))
            fc = style.get("text_fore_color")
            if isinstance(fc, str) and fc:
                params.text_fore_color = fc
            sc = style.get("stroke_color")
            if isinstance(sc, str) and sc:
                params.stroke_color = sc
            sw = style.get("stroke_width")
            if sw is not None:
                params.stroke_width = float(sw)
            if "text_background_color" in style:
                params.text_background_color = bool(style["text_background_color"])
            if "rounded_subtitle_background" in style:
                params.rounded_subtitle_background = bool(style["rounded_subtitle_background"])
        except Exception:
            # 风格字段格式有问题就静默用默认值，不让整个 remix 失败
            pass

    # 复用 video.create_task 启动任务（避免重复 task_manager 实例化逻辑）
    try:
        result = _video.create_task(request, params, stop_at="video")
    except Exception as e:
        raise HttpException(task_id=new_task_id, status_code=500, message=f"failed to start: {e}")

    return utils.get_response(200, {
        "task_id": result.get("data", {}).get("task_id") if isinstance(result, dict) else new_task_id,
        "source_task_id": task_id,
        "material_count": len(local_paths),
        "script_chars": len(full_script),
    })

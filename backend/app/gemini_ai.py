import json
import os
import time
import subprocess
import tempfile
from pathlib import Path
from fastapi import HTTPException

def analyze_video_with_gemini(source, transcript, clip_length, limit):
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise HTTPException(503, "Add GEMINI_API_KEY in Render Environment and redeploy.")
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=key)
        # Create a lightweight analysis proxy: preserve full duration/audio and timestamps,
        # but reduce video resolution and frame rate to cut upload + Gemini processing time.
        proxy_path = Path(tempfile.gettempdir()) / ("clipai-analysis-" + str(os.getpid()) + "-" + str(time.time_ns()) + ".mp4")
        proxy_result = subprocess.run(
            ["ffmpeg", "-nostdin", "-y", "-i", str(source), "-vf", "scale='min(480,iw)':-2,fps=1",
             "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-threads", "2",
             "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-movflags", "+faststart", str(proxy_path)],
            capture_output=True, text=True, timeout=900
        )
        if proxy_result.returncode:
            proxy_path.unlink(missing_ok=True)
            raise RuntimeError("Could not prepare a smaller video for fast AI analysis.")
        video = client.files.upload(file=str(proxy_path))
        try:
            deadline = time.time() + 600
            while video.state and video.state.name == "PROCESSING":
                if time.time() > deadline:
                    raise RuntimeError("Gemini video processing timed out.")
                time.sleep(2)
                video = client.files.get(name=video.name)
            if video.state and video.state.name == "FAILED":
                raise RuntimeError("Gemini could not process this video.")
            transcript_text = " ".join("[%.1f-%.1f] %s" % (x["start"], x["end"], x["text"]) for x in transcript["segments"])
            prompt = (
                "Act as an expert short-form video editor. Analyze the actual video visuals and its original audio directly. "
                "Use the timestamped transcript below when it is provided; it may be empty. Find up to %s distinct self-contained "
                "moments, each exactly %s seconds when the source video is long enough (if the source is shorter, use its full duration). Do not choose by keywords alone. Prefer "
                "visually clear actions or reactions, expressive faces and gestures, useful insights, surprising reveals, "
                "demonstrations, story turns and satisfying payoffs. Perform explicit temporal motion analysis across the full candidate window: "
                "track whether people, hands, objects, vehicles, backgrounds or the camera visibly move; identify the strongest movement/action and when it happens. "
                "Give each clip a motion_score from 0 to 100 based on visible movement and action (not speech energy). Prefer clips with meaningful, clear movement; "
                "avoid static talking-head footage unless the expression, gesture or camera/action change is compelling. Do not invent motion. "
                "Describe the observed movement in visual_notes and explain its value in reason. Reject static filler, greetings, introductions, repetition, dead air and contextless fragments. "
                "Use original-video timestamps in seconds. Start and end on natural boundaries. Return only JSON: "
                '{"clips":[{"start":12.3,"end":42.1,"hook":"short title","reason":"why engaging","quality_score":85,"motion_score":90,"visual_notes":"person stands, turns and gestures toward the object"}]}. '
                "Score editorial quality, not guaranteed virality. Transcript: %s"
            ) % (limit, clip_length, transcript_text[:24000])
            model_name = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
            generation_config = types.GenerateContentConfig(
                response_mime_type="application/json", temperature=0.2, max_output_tokens=5000
            )
            response = None
            last_error = None
            for attempt in range(4):
                try:
                    response = client.models.generate_content(
                        model=model_name,
                        contents=[video, prompt],
                        config=generation_config
                    )
                    break
                except Exception as retry_error:
                    last_error = retry_error
                    error_text = str(retry_error).upper()
                    is_temporary = any(code in error_text for code in ("503", "UNAVAILABLE", "502", "500", "504", "RESOURCE_EXHAUSTED", "429"))
                    if not is_temporary or attempt == 3:
                        raise
                    time.sleep(2 ** (attempt + 1))
            if response is None:
                raise last_error or RuntimeError("Gemini did not return a response.")
            data = json.loads(response.text or "{}")
            duration = float(transcript["duration"])
            clips = []
            for item in data.get("clips", []):
                try:
                    start = max(0.0, float(item["start"]))
                    end = min(duration, float(item["end"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if end <= start or end - start < 3:
                    continue
                # Enforce the user's selected output length. Gemini may suggest a short
                # moment, but the editor should return a full-length window whenever
                # the uploaded source contains enough footage.
                target_length = min(float(clip_length), duration)
                center = (start + end) / 2.0
                start = max(0.0, min(start, duration - target_length))
                if end - start < target_length:
                    start = max(0.0, min(center - target_length / 2.0, duration - target_length))
                end = min(duration, start + target_length)
                if end - start < min(3.0, target_length):
                    continue
                spoken = " ".join(x["text"] for x in transcript["segments"] if x["start"] < end and x["end"] > start)
                clips.append({
                    "start": round(start, 2), "end": round(end, 2), "duration": round(end-start, 2),
                    "score": max(1, min(99, round(0.65 * float(item.get("quality_score", 50)) + 0.35 * float(item.get("motion_score", 50)), 1))),
                    "motion_score": max(0, min(100, float(item.get("motion_score", 50)))),
                    "hook": str(item.get("hook", "AI highlight"))[:160],
                    "reason": str(item.get("reason", ""))[:300],
                    "visual_notes": str(item.get("visual_notes", ""))[:240], "text": spoken[:600]
                })
            clips.sort(key=lambda x: x["score"], reverse=True)
            selected = []
            for clip in clips:
                if all(clip["end"] <= old["start"] or clip["start"] >= old["end"] for old in selected):
                    selected.append(clip)
                if len(selected) >= limit:
                    break
            if not selected:
                raise RuntimeError("Gemini found no usable moments in this video.")
            return selected
        finally:
            try:
                client.files.delete(name=video.name)
            except Exception:
                pass
            proxy_path.unlink(missing_ok=True)
    except HTTPException:
        raise
    except Exception as exc:
        # Gemini may reject Render's outbound IP by geolocation. Fall back to
        # transcript-based highlights so generation does not fail completely.
        if "USER LOCATION IS NOT SUPPORTED" in str(exc).upper():
            duration = float(transcript.get("duration", 0) or 0)
            segments = transcript.get("segments", [])
            target = min(float(clip_length), duration)
            if target >= 3 and segments:
                candidates = []
                step = max(3.0, target / 4.0)
                start = 0.0
                while start + target <= duration + 0.01:
                    end = min(duration, start + target)
                    matched = [s for s in segments if s.get("start", 0) < end and s.get("end", 0) > start]
                    words = sum(len(str(s.get("text", "")).split()) for s in matched)
                    if words:
                        candidates.append({"start": round(start, 2), "end": round(end, 2),
                            "duration": round(end-start, 2), "score": min(99, 30 + words),
                            "motion_score": 0, "hook": "Transcript highlight",
                            "reason": "Selected from speech density; Gemini visual analysis unavailable.",
                            "visual_notes": "Not analyzed",
                            "text": " ".join(str(s.get("text", "")) for s in matched)[:600]})
                    start += step
                candidates.sort(key=lambda x: x["score"], reverse=True)
                selected = []
                for clip in candidates:
                    if all(clip["end"] <= old["start"] or clip["start"] >= old["end"] for old in selected):
                        selected.append(clip)
                    if len(selected) >= limit:
                        break
                if selected:
                    return selected
        raise HTTPException(502, "Gemini video analysis failed: " + str(exc)[:350])

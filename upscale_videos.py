import os, sys, json, time, math, shutil, subprocess, requests
from gradio_client import Client, handle_file
from gradio_client.exceptions import AppError

# ---------- ENV ----------
RUN_ID = os.environ.get("RUN_ID", "run_unknown")
YOUTUBE_URL = os.environ.get("YOUTUBE_URL", "").strip()
RETRY_ROUND = int(os.environ.get("RETRY_ROUND", "0"))
JOBS_FILE = os.environ.get("JOBS_FILE", "").strip()  # retry round me failed jobs ka local path

# ---------- CONFIG ----------
SPACE_ID = "Upsampler/relayvsr"
SAVE_DIR = "upscaled_videos"
INPUT_DIR = "input_videos"
CLIPS_DIR = "clips"
FAILED_FILE = "failed_jobs.json"

CLIP_SECONDS = 5
MAX_RETRIES = 5
WAIT_SECONDS = 15
SCALE = "4x"

for d in [SAVE_DIR, INPUT_DIR, CLIPS_DIR]:
    os.makedirs(d, exist_ok=True)


def download_youtube(url, out_path):
    print(f"⬇️ YouTube download: {url}")
    cmd = [
        "yt-dlp",
        "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--merge-output-format", "mp4",
        "-o", out_path,
        url,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not os.path.exists(out_path):
        raise RuntimeError(f"yt-dlp fail: {r.stderr[-300:]}")
    print(f"✅ Downloaded: {out_path} ({os.path.getsize(out_path)/1024/1024:.1f} MB)")
    return out_path


def split_into_clips(video_path):
    for f in os.listdir(CLIPS_DIR):
        os.remove(os.path.join(CLIPS_DIR, f))
    pattern = os.path.join(CLIPS_DIR, "clip_%04d.mp4")
    cmd = [
        "ffmpeg", "-y", "-i", video_path,
        "-c", "copy", "-map", "0",
        "-f", "segment", "-segment_time", str(CLIP_SECONDS),
        "-reset_timestamps", "1",
        pattern,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print("⚠️ copy split fail, re-encode...")
        cmd = [
            "ffmpeg", "-y", "-i", video_path,
            "-c:v", "libx264", "-preset", "fast", "-crf", "18",
            "-c:a", "aac", "-b:a", "128k",
            "-f", "segment", "-segment_time", str(CLIP_SECONDS),
            "-reset_timestamps", "1",
            pattern,
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"Split fail: {r.stderr[-300:]}")
    clips = sorted(os.path.join(CLIPS_DIR, f) for f in os.listdir(CLIPS_DIR) if f.endswith(".mp4"))
    print(f"✂️ {len(clips)} clips bane ({CLIP_SECONDS}s each)")
    return clips


def make_client():
    for attempt in range(1, 4):
        try:
            return Client(SPACE_ID)
        except Exception as e:
            print(f"❌ Client error try {attempt}/3: {str(e)[:120]}")
            time.sleep(10)
    raise RuntimeError("RelayVSR client fail")


def get_video_dims(path):
    try:
        r = subprocess.run(
            f'ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=p=0 "{path}"',
            shell=True, capture_output=True, text=True
        )
        out = r.stdout.strip().split(",")
        if len(out) >= 2:
            return int(out[0]), int(out[1])
    except Exception:
        pass
    return None, None


def prep_input_for_4k_cap(local_in, clip_id):
    w, h = get_video_dims(local_in)
    if not w or not h:
        return local_in
    out_w, out_h = w * 4, h * 4
    MAX_W, MAX_H = 3840, 2160
    if out_w <= MAX_W and out_h <= MAX_H and (out_w * out_h) <= MAX_W * MAX_H:
        return local_in
    scale_factor = min(MAX_W / out_w, MAX_H / out_h)
    new_w = max(2, int(w * scale_factor) // 2 * 2)
    new_h = max(2, int(h * scale_factor) // 2 * 2)
    adjusted = os.path.join(INPUT_DIR, f"{clip_id}_4k_fit.mp4")
    print(f"   📐 4x output {out_w}x{out_h} > 4K — input {new_w}x{new_h}")
    cmd = [
        "ffmpeg", "-y", "-i", local_in,
        "-vf", f"scale={new_w}:{new_h}",
        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
        "-c:a", "aac", "-b:a", "128k",
        adjusted
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode == 0 and os.path.exists(adjusted):
        return adjusted
    print(f"   ⚠️ Downscale fail — original use: {r.stderr[-200:]}")
    return local_in


def extract_video_path(result):
    if isinstance(result, (list, tuple)) and result:
        first = result[0]
        if isinstance(first, dict):
            return first.get("video") or first.get("path") or first.get("name")
        return first
    if isinstance(result, dict):
        return result.get("video") or result.get("path") or result.get("name")
    return result


def load_clips_for_machine(machine_id, total_machines):
    """
    Round 0: YouTube download + split, phir machine_id ke hisaab se clips assign.
    Retry round: JOBS_FILE se failed clips load, phir wahi assign logic.
    """
    if RETRY_ROUND == 0:
        video_path = os.path.join(INPUT_DIR, "source.mp4")
        download_youtube(YOUTUBE_URL, video_path)
        clips = split_into_clips(video_path)
        # clip name se list banao
        all_clips = [{"block_id": os.path.basename(c).replace(".mp4", ""), "local_path": c} for c in clips]
    else:
        if not JOBS_FILE or not os.path.exists(JOBS_FILE):
            raise RuntimeError(f"Retry round {RETRY_ROUND} me JOBS_FILE nahi mila: {JOBS_FILE}")
        data = json.load(open(JOBS_FILE, "r", encoding="utf-8"))
        all_clips = []
        for item in data:
            # failed jobs me block_id + local_path (clips/ se) hoga
            # retry me clip file maujood nahi hogi — phir se download+split karna padega
            all_clips.append(item)
        # retry me bhi source video download + split karo taaki clip files mile
        video_path = os.path.join(INPUT_DIR, "source.mp4")
        if not os.path.exists(video_path):
            download_youtube(YOUTUBE_URL, video_path)
        clips = split_into_clips(video_path)
        clip_map = {os.path.basename(c).replace(".mp4", ""): c for c in clips}
        for item in all_clips:
            bid = item.get("block_id")
            item["local_path"] = clip_map.get(bid)
        all_clips = [c for c in all_clips if c.get("local_path")]

    total = len(all_clips)
    print(f"📦 Total clips: {total} | Machine: {machine_id}/{total_machines}")
    my_clips = [c for i, c in enumerate(all_clips) if (i % total_machines) == (machine_id - 1)]
    print(f"🔁 Is machine ke clips: {len(my_clips)}")
    return my_clips


def main():
    machine_id = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    total_machines = int(sys.argv[2]) if len(sys.argv) > 2 else 1

    my_clips = load_clips_for_machine(machine_id, total_machines)
    client = make_client()
    failed_list = []
    upscaled_count = 0

    for idx, clip in enumerate(my_clips, 1):
        clip_name = clip["block_id"]
        clip_path = clip["local_path"]
        print(f"\n🎬 Clip {idx}/{len(my_clips)} — {clip_name}")

        prepped = prep_input_for_4k_cap(clip_path, clip_name)
        success = False

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                print(f"⏳ Try {attempt}/{MAX_RETRIES} — RelayVSR 4x...")
                result = client.predict(
                    video_path={"video": handle_file(prepped)},
                    scale=SCALE,
                    api_name="/upscale_video",
                )
                video_path_out = extract_video_path(result)
                if not video_path_out or not os.path.exists(str(video_path_out)):
                    raise RuntimeError(f"Video path missing: {video_path_out}")

                out_file = os.path.join(SAVE_DIR, f"{clip_name}_upscaled.mp4")
                shutil.copy(video_path_out, out_file)
                upscaled_count += 1
                print(f"🎉 Save: {out_file}")
                success = True
                break

            except AppError as e:
                err = str(e).lower()
                print(f"⚠️ AppError: {str(e)[:150]}")
                if "quota" in err or "zerogpu" in err or "capacity" in err:
                    print("⏸️ ZeroGPU issue — wait...")
                if attempt < MAX_RETRIES:
                    time.sleep(WAIT_SECONDS)

            except Exception as e:
                print(f"❌ Error: {str(e)[:150]}")
                if attempt < MAX_RETRIES:
                    time.sleep(WAIT_SECONDS)

        if not success:
            print(f"⏭️ {clip_name} fail — failed list me")
            failed_list.append({"block_id": clip_name})

        time.sleep(2)

    if failed_list:
        with open(FAILED_FILE, "w", encoding="utf-8") as f:
            json.dump(failed_list, f, ensure_ascii=False, indent=2)
        print(f"\n📝 {len(failed_list)} failed saved")

    print(f"\n✅ Machine {machine_id} done: {upscaled_count}/{len(my_clips)} clips")


if __name__ == "__main__":
    main()

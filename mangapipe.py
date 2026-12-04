#!/usr/bin/env python3
"""MangaPipeline command line.

  mangapipe new  <shot_dir> --character NAME [--series SERIES]   scaffold a shot folder
  mangapipe grab <shot_dir> [--pose FILE] [--ref FILE]           copy newest F11 renders into the shot
  mangapipe lora NAME [--series SERIES] [--refresh]              test the Civitai lookup only
  mangapipe render <shot_dir> [--seed N] [--dry-run]             ComfyUI render only
  mangapipe compose <shot_dir> [--image FILE]                    dialogue overlay only
  mangapipe expression <shot_dir> --image FILE --tags TAGS [--character N]   new face expression on a render
  mangapipe matte <shot_dir> [--image FILE] [--prompt person]    cut the characters out of a render (SAM 3 on the pod)
  mangapipe run <shot_dir> [--seed N] [--no-compose] [--dry-run] everything, end to end
  mangapipe page <script.yaml> [--page N] [--pdf]                lay renders into manga pages with dialogue
  mangapipe layouts                                              contact sheet of the 100 page templates
  mangapipe export <project> webtoon|cbz|epub|print [--colour]   book formats from an editor project's exported pages
  mangapipe pod create|setup|restart|status|url|start|stop|remove|ssh   RunPod pod lifecycle (target: runpod)
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mp.chapter import ChapterError  # noqa: E402
from mp.civitai import Civitai, CivitaiError  # noqa: E402
from mp.comfy_client import Comfy, ComfyError  # noqa: E402
from mp.compose import compose  # noqa: E402
from mp.config import Config  # noqa: E402
from mp.page import PageError, build_script, layout_sheet  # noqa: E402
from mp.remote import RemoteError  # noqa: E402
from mp.sidecar import ShotError, load_shot, write_example  # noqa: E402
from mp.studio import grab, prepare_pose, prepare_reference  # noqa: E402
from mp.multichar import expression_variant, pose_columns, refine_heads  # noqa: E402
from mp.workflow import build_graph, build_prompt, character_parts, decide_identity, new_seed  # noqa: E402


def log(msg: str):
    print(msg, flush=True)


# ----------------------------------------------------------------------------- steps
def resolve_loras(shot: dict, cfg: Config, refresh: bool = False) -> list[dict]:
    civ = Civitai(cfg, log, cfg.pod())
    out = []
    for c in shot["characters"]:
        r = civ.resolve(c, refresh=refresh)
        tag = f"{c['name']}" + (f" ({c['series']})" if c.get("series") else "")
        if r["lora"]:
            log(f"[lora] {tag}: {r['lora']}  triggers={r['triggers']}  face weight {r['face_weight']}  via {r['source']}")
        else:
            log(f"[lora] {tag}: none ({r['source']})" + (f"  prompt {r['triggers'][0]}" if r["triggers"] else ""))
        out.append(r)
    return out


def expression(shot: dict, cfg: Config, image: Path, tags: str, who: int, seed: int | None) -> Path:
    if not shot["characters"]:
        raise ShotError("the shot names no characters")
    loras = resolve_loras(shot, cfg)
    comfy = Comfy(cfg.comfy_url, log)
    if not comfy.alive():
        raise ComfyError(f"ComfyUI is not reachable at {cfg.comfy_url}; run `mangapipe pod start` and retry.")
    src = image if image.is_absolute() else Path.cwd() / image
    if not src.is_file():
        raise FileNotFoundError(image)
    out = expression_variant(comfy, shot, cfg, loras, character_parts(shot, loras), src, who, tags, new_seed(-1 if seed is None else seed), log)
    log(f"wrote {out}")
    return out


def render(shot: dict, cfg: Config, seed: int | None, dry_run: bool, refresh: bool) -> list[Path]:
    loras = resolve_loras(shot, cfg, refresh) if shot["characters"] else []
    identity = decide_identity(shot, loras)
    log(f"[identity] {identity}")

    size = None
    if shot.get("width") and shot.get("height"):
        size = (int(shot["width"]), int(shot["height"]))
    pose_cn = shot["_out"] / "pose_cn.png"
    w, h = prepare_pose(shot["_pose_path"], pose_cn, size)
    log(f"[pose] {shot['_pose_path'].name} -> {w}x{h}")

    ref_cn = None
    if shot["_reference_path"] is not None and identity in ("ipadapter", "reactor"):
        ref_cn = shot["_out"] / "reference_cn.png"
        prepare_reference(shot["_reference_path"], ref_cn, shot.get("reference_crop"))

    the_seed = new_seed(seed if seed is not None else shot.get("seed", -1))
    comfy = Comfy(cfg.comfy_url, log)
    if not comfy.alive():
        hint = "run `mangapipe pod start` (then wait for `mangapipe pod status` to say ready)" if cfg.is_remote else "start it (comfy launch --background)"
        raise ComfyError(f"ComfyUI is not reachable at {cfg.comfy_url}; {hint} and retry.")

    pose_name = comfy.upload(pose_cn, "manga", f"{shot['shot']}_pose.png")
    ref_name = comfy.upload(ref_cn, "manga", f"{shot['shot']}_ref.png") if ref_cn else None
    depth_name = None
    if shot.get("_depth_path") is not None:
        depth_cn = shot["_out"] / "depth_cn.png"
        prepare_pose(shot["_depth_path"], depth_cn, (w, h))  # same fit and black padding as the pose
        depth_name = comfy.upload(depth_cn, "manga", f"{shot['shot']}_depth.png")
        log(f"[depth] {shot['_depth_path'].name} -> {w}x{h}")
    lines_name = None
    if shot.get("_lines_path") is not None:
        lines_cn = shot["_out"] / "lines_cn.png"
        prepare_pose(shot["_lines_path"], lines_cn, (w, h))
        lines_name = comfy.upload(lines_cn, "manga", f"{shot['shot']}_lines.png")
        log(f"[lines] {shot['_lines_path'].name} -> {w}x{h}")

    multi = len(shot["characters"]) > 1 and shot.get("head_inpaint", True) and any(l["lora"] for l in loras)
    base_loras = loras
    if multi:  # first pass without LoRAs (their trigger words mean nothing then); the head pass adds each one
        base_loras = [{**l, "lora": None, "triggers": [] if l["lora"] else l["triggers"]} for l in loras]
        log("[lora] base render without LoRAs; each is applied on its own head afterwards")
    regions = None
    if multi:
        cols = pose_columns(pose_cn, len(shot["characters"]))
        if cols:
            regions = [(x0, x1, part) for (x0, x1), part in zip(cols, character_parts(shot, base_loras))]
            log("[regions] " + ", ".join(f"{c['name']} x={x0}-{x1}" for c, (x0, x1, _) in zip(shot["characters"], regions)))
        else:
            log("[regions] could not split the pose into one column per character; prompting globally")
    graph = build_graph(shot, cfg, base_loras, identity, pose_name, ref_name, (w, h), the_seed, regions, depth_name, lines_name)
    style = cfg.style(shot.get("style", "flat_anime"))
    pos, neg = build_prompt(shot, style, base_loras)
    (shot["_out"] / "workflow_api.json").write_text(json.dumps(graph, indent=2))
    (shot["_out"] / "prompt.txt").write_text(f"seed: {the_seed}\nidentity: {identity}\nsize: {w}x{h}\n\nPOSITIVE:\n{pos}\n\nNEGATIVE:\n{neg}\n")
    log(f"[prompt] {pos[:160]}{'...' if len(pos) > 160 else ''}")

    problems = comfy.validate(graph)
    if problems:
        log("[validate] the workflow cannot run on this ComfyUI:")
        for p in problems:
            log("   - " + p)
        raise ComfyError("fix the items above (missing model or node) and retry")
    log("[validate] ok")
    if dry_run:
        log(f"[dry-run] graph written to {shot['_out'] / 'workflow_api.json'}")
        return []

    t0 = time.time()
    pid = comfy.queue(graph)
    log(f"[comfy] queued {pid} (seed {the_seed})")
    hist = comfy.wait(pid)
    stem = f"render_{the_seed}"
    files = comfy.download_outputs(hist, shot["_out"], stem)
    log(f"[comfy] done in {time.time() - t0:.0f}s -> " + ", ".join(f.name for f in files))
    if multi:
        refined = []
        for f in files:
            try:
                r = refine_heads(comfy, shot, cfg, loras, character_parts(shot, loras), f, the_seed, log)
            except Exception as e:  # noqa: BLE001  (a missing SAM model must not cost the finished render)
                log(f"[heads] skipped: {str(e).splitlines()[0][:160]}  (run `mangapipe pod setup` to install SAM 3.1)")
                r = None
            if r:  # the refined image takes the render's name; the base is kept as *_base.png
                f.rename(f.with_name(f.stem + "_base.png"))
                r.rename(f)
            refined.append(f)
        files = refined
    return files


def do_compose(shot: dict, cfg: Config, images: list[Path]) -> list[Path]:
    if not shot["dialogue"]:
        log("[compose] no dialogue in the sidecar; skipping")
        return []
    outs = []
    for img in images:
        stem = img.stem[len("render_"):] if img.stem.startswith("render_") else img.stem
        dest = shot["_out"] / f"final_{stem}.png"
        compose(img, shot["dialogue"], cfg.compose, cfg.bubbles_dir, dest, log)
        log(f"[compose] -> {dest}")
        outs.append(dest)
    return outs


def pod_cmd(cfg: Config, action: str, cmdline: str = "") -> int:
    if not cfg.is_remote:
        raise RemoteError("config.yaml has target: local; set target: runpod to manage a pod")
    pod = cfg.pod()
    if action == "create":
        if pod.info():
            log(f"pod '{pod.name}' already exists ({pod.id}, {pod.status()})")
        else:
            info = pod.create(log)
            log(f"created {info.get('id')} ({info.get('gpu', '')})")
            log(f"FileBrowser (port 8080): user admin, password in {pod.cfg.cache_dir / 'pod_filebrowser_password.txt'}")
        log("next: mangapipe pod setup   (installs nodes + models, ~12 GB, first time only)")
        return 0
    if action == "status":
        st = pod.status()
        line = f"pod {pod.name}: {st}"
        if st == "RUNNING":
            comfy = Comfy(pod.url, log)
            line += "  ComfyUI " + ("ready" if comfy.alive() else "not answering yet (booting; first boot on the volume takes minutes)")
            line += f"  {pod.url}"
        log(line)
        return 0
    if action == "url":
        log(pod.url)
        return 0
    if action in ("setup", "restart"):
        comfy = Comfy(pod.url, log)
        here = Path(__file__).resolve().parent / "remote"
        try:
            ip, port = pod.ssh_target()
        except RemoteError:
            ip = None
        if ip:
            if action == "setup":
                log("[pod] ssh: installing the custom nodes, the render models and the pose detectors (skips what is already there)")
                log(pod.ssh_script((here / "setup_pod.sh").read_text(), env={"COMFY_DIR": pod.comfy_dir}, timeout=3600))
            log("[pod] ssh: restarting ComfyUI")
            log(pod.ssh_script((here / "restart_comfy.sh").read_text(), env={"COMFY_DIR": pod.comfy_dir}, timeout=120))
        elif action == "setup":
            from mp.podsetup import PodSetup, PodSetupError
            if not comfy.alive():
                raise RemoteError(f"ComfyUI on the pod is not answering yet at {pod.url}; wait for `mangapipe pod status` to say ready")
            log("[pod] no ssh yet; using the pod's HTTP routes (RunpodDirect + Manager)")
            try:
                PodSetup(pod.url, log).run()
            except PodSetupError as e:
                raise RemoteError(str(e))
        else:
            raise RemoteError("restart needs ssh; the pod has not published its ssh port yet")
        import time as _t
        for _ in range(60):
            if comfy.alive():
                break
            _t.sleep(5)
        else:
            raise RemoteError("ComfyUI did not come back; see /workspace/runpod-slim/comfyui_restart.log on the pod")
        info = comfy.object_info()
        missing = [k for k in ("checkpoint", "controlnet", "ipadapter", "clip_vision") if not _model_listed(info, k, cfg)]
        if "IPAdapterAdvanced" not in info:
            missing.append("ComfyUI_IPAdapter_plus nodes")
        log("[pod] ComfyUI ready; " + ("all nodes and models present" if not missing else "MISSING: " + ", ".join(missing)))
        return 0 if not missing else 1
    if action == "start":
        try:
            pod.start(); log(f"starting {pod.id}; poll with: mangapipe pod status"); return 0
        except RemoteError as e:
            # A stopped pod is tied to its host; when that host's GPUs are taken it can never start again.
            # Without a network volume nothing on it is worth keeping (renders are already on this Mac), so
            # replace it: a new pod on any free GPU, then `pod setup` reinstalls nodes and models.
            if "not enough free GPUs" not in str(e) or cfg["runpod"].get("network_volume_id"):
                raise
            log(f"[pod] {pod.id} cannot start (its host has no free GPU); replacing it with a new pod")
            pod.remove()
            r = pod.create(log)
            log(f"[pod] created {r.get('id', '')}; next: mangapipe pod setup (reinstalls nodes and models)")
            return 0
    if action == "stop":
        pod.stop()
        if cfg["runpod"].get("network_volume_id"):
            log(f"stopped {pod.id} (the volume keeps the models; you still pay for the volume, not the GPU)")
        else:
            log(f"stopped {pod.id}. With no network volume, a stopped pod often cannot restart once its host is busy; "
                "`pod start` then replaces it and `pod setup` reinstalls the models")
        return 0
    if action == "remove":
        pod.remove(); log(f"removed pod {pod.id}; the network volume {cfg['runpod'].get('network_volume_id')} still exists"); return 0
    if action == "ssh":
        if not cmdline:
            ip, port = pod.ssh_target()
            log(f"ssh -i {pod.ssh_key} -p {port} root@{ip}")
            return 0
        log(pod.ssh(cmdline, timeout=3600))
        return 0
    return 1


def _model_listed(info: dict, key: str, cfg: Config) -> bool:
    node, field = {"checkpoint": ("CheckpointLoaderSimple", "ckpt_name"), "controlnet": ("ControlNetLoader", "control_net_name"),
                   "ipadapter": ("IPAdapterModelLoader", "ipadapter_file"), "clip_vision": ("CLIPVisionLoader", "clip_name")}[key]
    try:
        return cfg[key] in info[node]["input"]["required"][field][0]
    except (KeyError, TypeError):
        return False


# ------------------------------------------------------------------------------- cli
def chapter_cmd(cfg: Config, a) -> int:
    """Re-render a chapter from its JSON: `sync` pulls shot folders in (and upgrades a version 1 file),
    `status` lists stale panels, `render` writes and renders them on the pod."""
    from mp import chapter as ch
    root = Path(__file__).resolve().parent
    path = Path(a.project)
    if not path.suffix:
        path = root / "pages" / a.project / "project.json"
    doc = ch.load(path)
    cast_file = root / "cast.json"
    cast = json.loads(cast_file.read_text(encoding="utf-8")) if cast_file.exists() else []
    pulled = ch.sync(doc, root / "shots", cast, newer_than=path.stat().st_mtime)
    if pulled:
        log(f"[chapter] scenes from shot folders: {', '.join(pulled)}")
    if a.action == "status":
        stale = {id(l) for _, _, l in ch.stale(doc)}
        for pi, k, l in ch.panels(doc):
            state = "no scene" if not l.get("scene") else ("needs render" if id(l) in stale else "up to date")
            log(f"page {pi} panel {k}: {l.get('shot') or '-':24} {state}")
    if a.action == "render":
        sys.path.insert(0, str(root / "ui"))
        from server import pose_library  # noqa: E402  (the editor's library: basics, studio, H, custom)
        poses = {p["id"]: p for p in pose_library()["poses"]}

        def render_shot(d: Path, seed: int) -> list[Path]:
            return render(load_shot(d, cfg), cfg, seed, False, False)

        name = path.parent.name
        try:
            ch.render_chapter(doc, name, root, poses, render_shot, a.page, a.dry_run, log)
        finally:
            if not a.dry_run:
                ch.save(doc, path)       # keep every panel that did render, even if a later one failed
    if pulled and a.action != "render":
        ch.save(doc, path)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="mangapipe", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("new");     p.add_argument("shot_dir", type=Path); p.add_argument("--character", required=True); p.add_argument("--series", default="")
    p = sub.add_parser("grab");    p.add_argument("shot_dir", type=Path); p.add_argument("--pose", type=Path); p.add_argument("--ref", type=Path)
    p = sub.add_parser("lora");    p.add_argument("name"); p.add_argument("--series", default=""); p.add_argument("--refresh", action="store_true")
    p = sub.add_parser("render");  p.add_argument("shot_dir", type=Path); p.add_argument("--seed", type=int); p.add_argument("--dry-run", action="store_true"); p.add_argument("--refresh-lora", action="store_true")
    p = sub.add_parser("matte");   p.add_argument("shot_dir", type=Path); p.add_argument("--image", type=Path); p.add_argument("--prompt", default="person")
    p = sub.add_parser("compose"); p.add_argument("shot_dir", type=Path); p.add_argument("--image", type=Path, action="append")
    p = sub.add_parser("page");    p.add_argument("script", type=Path); p.add_argument("--page", type=int, action="append"); p.add_argument("--pdf", action="store_true"); p.add_argument("--out", type=Path)
    p = sub.add_parser("export");  p.add_argument("project"); p.add_argument("formats", nargs="+", choices=["webtoon", "cbz", "epub", "print"])
    p.add_argument("--colour", choices=["colour", "grey", "mono"]); p.add_argument("--width", type=int, default=800); p.add_argument("--slice", type=int, default=1280)
    p = sub.add_parser("layouts"); p.add_argument("--ltr", action="store_true"); p.add_argument("--out", type=Path)
    p = sub.add_parser("pod");     p.add_argument("action", choices=["create", "setup", "restart", "status", "url", "start", "stop", "remove", "ssh"]); p.add_argument("cmdline", nargs="?", default="")
    p = sub.add_parser("poses");   p.add_argument("action", choices=["build", "build-h", "build-h-mods"]); p.add_argument("--src", type=Path); p.add_argument("--out", type=Path)
    p = sub.add_parser("expression"); p.add_argument("shot_dir", type=Path); p.add_argument("--image", type=Path, required=True); p.add_argument("--tags", required=True)
    p.add_argument("--character", type=int, default=1, help="which character, counted from the left (1 = leftmost)"); p.add_argument("--seed", type=int)
    p = sub.add_parser("chapter"); p.add_argument("action", choices=["sync", "status", "render"]); p.add_argument("project"); p.add_argument("--page", type=int, action="append"); p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("live");    p.add_argument("shot_dir", type=Path); p.add_argument("--char", action="append", help="pose char id, or bg; default: all"); p.add_argument("--bg-prompt", default=""); p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("run");     p.add_argument("shot_dir", type=Path); p.add_argument("--seed", type=int); p.add_argument("--dry-run", action="store_true"); p.add_argument("--no-compose", action="store_true"); p.add_argument("--refresh-lora", action="store_true")
    a = ap.parse_args(argv)
    cfg = Config(a.config)

    try:
        if a.cmd == "new":
            p = write_example(a.shot_dir, a.character, a.series)
            log(f"wrote {p}\nnext: pose in Studio, F11 reference, swap to the OpenPose card, F11 pose, then: mangapipe grab {a.shot_dir}")
            return 0
        if a.cmd == "grab":
            grab(cfg.cap_dir, a.shot_dir, a.pose, a.ref, log)
            return 0
        if a.cmd == "lora":
            civ = Civitai(cfg, log, cfg.pod())
            r = civ.resolve({"name": a.name, "series": a.series, "lora": "auto"}, refresh=a.refresh)
            log(json.dumps(r, indent=2))
            return 0
        if a.cmd == "page":
            build_script(a.script, cfg, a.out, a.page, a.pdf, log)
            return 0
        if a.cmd == "export":
            from mp.export import ExportError, export_book
            d = Path(__file__).resolve().parent / "pages" / a.project
            opts = {"webtoon": {"width": a.width, "slice_h": a.slice}, "print": {"colour": a.colour} if a.colour else {}}
            try:
                r = export_book(d, a.formats, opts)
            except ExportError as e:
                raise ValueError(str(e)) from e
            for f in r["files"]:
                log(f"wrote {f}")
            for w in r["warnings"]:
                log(f"warning: {w}")
            return 0
        if a.cmd == "layouts":
            dest = layout_sheet(cfg, a.out or Path(__file__).resolve().parent / "pages" / "layouts.png", rtl=not a.ltr)
            log(f"wrote {dest}  (red numbers = panel fill order)")
            return 0
        if a.cmd == "pod":
            return pod_cmd(cfg, a.action, a.cmdline)
        if a.cmd == "chapter":
            return chapter_cmd(cfg, a)
        if a.cmd == "poses" and a.action == "build-h-mods":
            from mp.khanim import build_mod_library   # needs: pip install UnityPy
            r = build_mod_library(a.src or cfg.h_mods_dir, a.out or Path(__file__).resolve().parent / "poses" / "h_mods_library.json", log)
            log(f"{r['count']} positions from AnimationLoader mods -> {r['path']}  {r['by_kind']}")
            return 0
        if a.cmd == "poses" and a.action == "build-h":
            from mp.khanim import build_h_library   # needs: pip install UnityPy
            r = build_h_library(a.src or cfg.h_anim_dir, a.out or Path(__file__).resolve().parent / "poses" / "h_library.json", log)
            log(f"{r['count']} H-scene group poses -> {r['path']}  {r['by_kind']}")
            return 0
        if a.cmd == "poses":
            from mp.kkpose import build_library
            src = a.src or cfg.studio_pose_dir
            r = build_library(src, a.out or Path(__file__).resolve().parent / "poses" / "library.json")
            log(f"{r['count']} poses -> {r['path']}" + (f"  ({len(r['failed'])} skipped)" if r["failed"] else ""))
            for f in r["failed"]:
                log("  skipped " + f)
            return 0
        shot = load_shot(a.shot_dir, cfg)
        if a.cmd == "live":
            from mp.live import render_layers
            if a.bg_prompt:
                shot["live_bg_prompt"] = a.bg_prompt
            r = render_layers(shot, cfg, lambda sh, seed: render(sh, cfg, seed, a.dry_run, False),
                              None if a.dry_run else Comfy(cfg.comfy_url, log), a.char, a.dry_run, log)
            log(f"[live] background: {r['bg'].name if r['bg'] else '-'}; cutouts: {len(r['actors'])}")
            return 0
        if a.cmd == "render":
            render(shot, cfg, a.seed, a.dry_run, a.refresh_lora)
            return 0
        if a.cmd == "expression":
            expression(shot, cfg, a.image, a.tags, a.character - 1, a.seed)
            return 0
        if a.cmd == "matte":
            from mp.subject import make_matte
            img = Path(a.image) if a.image else (sorted(shot["_out"].glob("render_*.png"), key=lambda p: p.stat().st_mtime) or [None])[-1]
            if img is None or not img.exists():
                raise ShotError("no render to cut out; render first or pass --image")
            comfy = Comfy(cfg.comfy_url, log)
            if not comfy.alive():
                raise ComfyError(f"ComfyUI is not reachable at {cfg.comfy_url}; run `mangapipe pod start` and retry.")
            make_matte(comfy, img, cfg, a.prompt, log=log)
            return 0
        if a.cmd == "compose":
            imgs = a.image or sorted(shot["_out"].glob("render_*.png"))
            if not imgs:
                raise ShotError("no render_*.png in out/; run render first or pass --image")
            do_compose(shot, cfg, [Path(i) for i in imgs])
            return 0
        if a.cmd == "run":
            files = render(shot, cfg, a.seed, a.dry_run, a.refresh_lora)
            if files and not a.no_compose:
                do_compose(shot, cfg, files)
            return 0
    except (ChapterError, ShotError, CivitaiError, ComfyError, RemoteError, PageError, FileNotFoundError, ValueError, KeyError) as e:
        log(f"error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

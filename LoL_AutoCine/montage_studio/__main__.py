"""Montage Studio CLI; existing recording preview retained as default."""
import argparse
import json
import sys

from .project import create, prepare, load_json


def main():
    parser=argparse.ArgumentParser(description="AutoCine Montage Studio")
    parser.add_argument("--project")
    parser.add_argument("--output")
    parser.add_argument("--plan-only",action="store_true")
    parser.add_argument("--produce",action="store_true",help="new immutable production bundle")
    parser.add_argument("--revise",metavar="MANIFEST")
    parser.add_argument("--begin",type=float)
    parser.add_argument("--end",type=float)
    parser.add_argument("--instruction",default="")
    parser.add_argument("--preset",choices=("auto","clean","cinematic","impact"),default="auto")
    parser.add_argument("--model",choices=("qwen3-janetto-text-v2:latest","qwen3:1.7b","qwen3:4b"))
    parser.add_argument("--capture-options",help="explicit local capture options JSON")
    parser.add_argument("--confirm-live-capture",action="store_true",help="explicit fresh owner confirmation for this invocation")
    parser.add_argument("--camera-factor",type=float)
    parser.add_argument("--ffmpeg")
    parser.add_argument("--ffprobe")
    parser.add_argument("--gui",action="store_true")
    a=parser.parse_args()
    if a.gui:
        from .desktop import main as gui
        gui();return 0
    if a.revise:
        if a.project or a.produce or a.plan_only or a.model or not a.output or ((a.begin is None)!=(a.end is None)):
            parser.error("--revise requires --output and explicit --begin/--end or a supported time instruction; no project/model")
    elif not a.project or (not a.plan_only and not a.output):
        parser.error("project and output required (or --plan-only / --gui)")
    if a.produce and a.plan_only:parser.error("choose --produce or --plan-only")
    if a.capture_options and (not (a.produce or a.revise) or not a.confirm_live_capture):
        parser.error("capture requires explicit --confirm-live-capture and --produce/--revise")
    if a.confirm_live_capture and not a.capture_options:parser.error("capture options required")
    if a.model and not a.produce:parser.error("model only with --produce")
    if a.camera_factor is not None and not a.revise:parser.error("camera factor only with --revise")
    def progress(s):print(s,file=sys.stderr,flush=True)
    try:
        if a.revise or a.produce:
            from .production import produce,revise
            options=load_json(a.capture_options) if a.capture_options else None
            kw=dict(instruction=a.instruction,preset=a.preset,capture=options,progress=progress)
            if a.revise:
                result=revise(a.revise,a.output,a.begin,a.end,a.ffmpeg,a.ffprobe,camera_factor=a.camera_factor,**kw)
            else:
                result=produce(load_json(a.project),a.output,a.ffmpeg,a.ffprobe,model=a.model,**kw)
        else:
            project=load_json(a.project)
            if a.plan_only:
                result=prepare(project,a.ffmpeg,a.ffprobe,progress)[2]
            else:
                result=create(project,a.output,a.ffmpeg,a.ffprobe,progress)
        print(json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2))
        return 0
    except Exception as e:
        print(json.dumps({"status":"HOLD","reason":str(e)},ensure_ascii=False),file=sys.stderr)
        return 2


if __name__=="__main__":
    raise SystemExit(main())

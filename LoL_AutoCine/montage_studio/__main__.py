"""python -m montage_studio --project ... --output ... or --gui."""
import argparse
import json
import sys

from .project import create, prepare, load_json


def main():
    parser=argparse.ArgumentParser(description="AutoCine recording-only montage preview")
    parser.add_argument("--project")
    parser.add_argument("--output")
    parser.add_argument("--plan-only",action="store_true")
    parser.add_argument("--ffmpeg")
    parser.add_argument("--ffprobe")
    parser.add_argument("--gui",action="store_true")
    a=parser.parse_args()
    if a.gui:
        from .desktop import main as gui
        gui();return 0
    if not a.project or (not a.plan_only and not a.output):parser.error("project and output required (or --plan-only / --gui)")
    def progress(s):print(s,file=sys.stderr,flush=True)
    try:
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
